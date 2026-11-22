import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("BALANCE_DATA_DIR", ROOT / "data")).resolve()
DB = DATA / "balance.sqlite3"
MEDIA = DATA / "media"
BACKUPS = DATA / "backups"
ROLES = ("admin", "inspector", "reviewer")
CHECKS = ("clean", "level", "internal")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL,
 card TEXT UNIQUE, password TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS devices (id TEXT PRIMARY KEY, config TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (id TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(id),
 filename TEXT NOT NULL, sha256 TEXT NOT NULL, started TEXT NOT NULL, state TEXT NOT NULL,
 progress INTEGER NOT NULL DEFAULT 0, error TEXT, created TEXT NOT NULL, UNIQUE(owner,sha256));
CREATE TABLE IF NOT EXISTS records (id TEXT PRIMARY KEY REFERENCES jobs(id),
 owner TEXT NOT NULL REFERENCES users(id), device_id TEXT NOT NULL, body TEXT NOT NULL,
 started TEXT NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS record_lookup ON records(device_id, started);
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, time TEXT NOT NULL, actor TEXT NOT NULL,
 action TEXT NOT NULL, subject TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS locked_update BEFORE UPDATE ON records WHEN OLD.status='reviewed'
 BEGIN SELECT RAISE(ABORT,'reviewed record is locked'); END;
CREATE TRIGGER IF NOT EXISTS locked_delete BEFORE DELETE ON records WHEN OLD.status='reviewed'
 BEGIN SELECT RAISE(ABORT,'reviewed record is locked'); END;
CREATE TRIGGER IF NOT EXISTS audit_update BEFORE UPDATE ON audit
 BEGIN SELECT RAISE(ABORT,'audit is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_delete BEFORE DELETE ON audit
 BEGIN SELECT RAISE(ABORT,'audit is append-only'); END;
"""

DEVICES = [
    {"id":"F001","name":"化学室单量程天平","serial":"DZTP170911C","location":"化学室",
     "weight_box":"FM2512920","ranges":[{"max":"220","resolution_mg":"0.1"}],
     "weights":[{"g":v,"range":"220"} for v in ("200","50","10")]},
    {"id":"F002","name":"化学室双量程天平","serial":"SJS2605002","location":"化学室",
     "weight_box":"FM2512921","ranges":[{"max":"120","resolution_mg":"0.1"},
                                          {"max":"40","resolution_mg":"0.01"}],
     "weights":[{"g":v,"range":r} for v,r in [("100","120"),("20","40"),("2","40")]]}
]

PORTRAIT_ROIS = {
    "DZTP170911C": [0.18, 0.675, 0.64, 0.095],
    "SJS2605002": [0.10, 0.668, 0.80, 0.127],
}


def device_config(raw):
    device = json.loads(raw)
    device.setdefault("active", True)
    device.setdefault("stable_seconds", 2)
    device.setdefault("portrait_roi", PORTRAIT_ROIS.get(device["serial"]))
    return device


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@contextmanager
def connection(write=False):
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db
        if write:
            db.commit()
    finally:
        db.close()


def initialize():
    for directory in (DATA, MEDIA, BACKUPS):
        directory.mkdir(parents=True, exist_ok=True)
    with connection() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
    with connection(True) as db:
        db.execute("UPDATE jobs SET state='interrupted',error='上次运行中断，可重新分析' WHERE state IN ('queued','running')")
        for initial in DEVICES:
            device = {**initial, "roi":[0.16,0.30,0.70,0.30], "unit":"g", "tolerance":"0.05",
                      "internal_mode":"手动触发"}
            db.execute("INSERT OR IGNORE INTO devices VALUES (?,?)", (device["id"],dump(device)))
        db.execute("INSERT OR IGNORE INTO settings VALUES ('template',?)",
                   (dump({"title":"电子天平日常校验记录表","footer":""}),))


def audit(db, actor, action, subject="", detail=None):
    db.execute("INSERT INTO audit(time,actor,action,subject,detail) VALUES (?,?,?,?,?)",
               (now(),actor,action,subject,dump(detail or {})))


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
    return salt + ":" + digest


def password_matches(password, stored):
    return hmac.compare_digest(password_hash(password,stored.split(":")[0]),stored)


def device_by_id(db, device_id):
    row = db.execute("SELECT config FROM devices WHERE id=?", (device_id,)).fetchone()
    return device_config(row["config"]) if row else None


def devices(db):
    return [device_config(row["config"]) for row in db.execute("SELECT config FROM devices ORDER BY id")]


def template(db):
    return json.loads(db.execute("SELECT value FROM settings WHERE id='template'").fetchone()[0])


def dec(value, low=Decimal("0"), high=Decimal("1000000000")):
    if not re.fullmatch(r"[+-]?\d{1,9}(?:\.\d{1,8})?",str(value)):
        raise ValueError("请输入有效数字，最多8位小数")
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("请输入有效数字") from error
    if not low <= number <= high:
        raise ValueError("数值超出允许输入范围")
    return number


def bounds(nominal, tolerance):
    mass = Decimal(nominal)
    fraction = Decimal(tolerance) / 100
    return mass * (1 - fraction), mass * (1 + fraction)


def display_decimal(number):
    return format(number.normalize(),"f")


def judgment(record):
    result = []
    for i, reading in enumerate(record["readings"]):
        weight = record["device"]["weights"][i // 3]
        low, high = bounds(weight["g"], record["device"]["tolerance"])
        value = reading["value"]
        unit = reading["unit"]
        grams = Decimal(value) / (1000 if unit == "mg" else 1) if value and unit in ("g", "mg") else None
        result.append({"lo":display_decimal(low),"hi":display_decimal(high),
                       "grams":display_decimal(grams) if grams is not None else "",
                       "ok":low <= grams <= high if grams is not None else None})
    outcomes = [r["ok"] for r in result]
    return result, ("incomplete" if None in outcomes else "pass" if all(outcomes) else "fail")


def snapshot_row(row):
    body = json.loads(row["body"])
    result, decision = judgment(body)
    return {**body, "id":row["id"], "owner":row["owner"], "started":row["started"],
            "status":row["status"], "revision":row["revision"],"results":result,"decision":decision}


def backup(destination=None):
    target = Path(destination) if destination else BACKUPS / (datetime.now().strftime("%Y-%m-%d") + ".sqlite3")
    temporary = target.with_suffix(".tmp")
    try:
        with connection() as origin:
            dest = sqlite3.connect(temporary)
            try:
                origin.backup(dest)
                if dest.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("备份完整性检查失败")
            finally:
                dest.close()
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    cutoff = (datetime.now() - timedelta(days=29)).date().isoformat()
    for prior in BACKUPS.glob("????-??-??.sqlite3"):
        if prior.stem < cutoff:
            prior.unlink()
    return target
