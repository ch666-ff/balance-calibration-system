"""Portable, consistent database and evidence backups."""
import json
import os
import re
import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import storage as st


def required_files(db):
    """Return files referenced by the database and sources already approved for removal."""
    row = db.execute("SELECT value FROM settings WHERE id='retention_cleanups'").fetchone()
    cleanups = json.loads(row[0]) if row else []
    files = {"balance.sqlite3"}
    approved_sources = {f"media/{entry['id']}/source.video" for entry in cleanups}
    files.update(f"archives/{entry['archive_file']}" for entry in cleanups)
    files.update(f"media/{rid}/source.video" for rid, in db.execute("SELECT id FROM jobs"))
    for rid, body in db.execute("SELECT id,body FROM records"):
        files.update(f"media/{rid}/{reading['frame']}" for reading in json.loads(body)["readings"]
                     if reading.get("frame"))
    if not all(valid_name(name) for name in files):
        raise ValueError("数据库中的证据路径无效")
    return files, approved_sources


def valid_name(name):
    return name == "balance.sqlite3" or bool(re.fullmatch(
        r"media/[a-f0-9]{32}/(?:source\.video|[0-8]-[0-9]+\.jpg)|archives/[a-f0-9]{32}-archive\.json", name))


def verify_database(db):
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("备份数据库完整性检查失败")


def create(daily=False):
    target_dir = Path(os.environ.get("BALANCE_BACKUP_DIR", st.BACKUPS)).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    stamp = now.strftime("%Y-%m-%d" if daily else "%Y-%m-%d-%H%M%S-%f")
    target = target_dir / f"balance-full-{stamp}.zip"
    if daily and target.is_file():
        return target
    with (TemporaryDirectory(prefix=".balance-snapshot-", dir=st.DATA) as workspace,
          TemporaryDirectory(prefix=".balance-backup-", dir=target_dir) as output):
        snapshot_dir = Path(workspace)
        snapshot = snapshot_dir / "balance.sqlite3"
        package = Path(output) / "snapshot.zip"
        captured = ["balance.sqlite3"]
        # Media is write-once. A hard link preserves its bytes across later cleanup.
        with st.connection(True) as guard:
            files, approved_sources = required_files(guard)
            with st.connection() as origin:
                database = sqlite3.connect(snapshot)
                try:
                    origin.backup(database)
                    verify_database(database)
                finally:
                    database.close()
            for name in sorted(files - {"balance.sqlite3"}):
                source = st.DATA / name
                if name in approved_sources and not source.is_file():
                    continue
                if not source.is_file():
                    raise FileNotFoundError(f"备份缺少关联文件 {name}")
                copy = snapshot_dir / name
                copy.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(source,copy)
                except OSError:
                    shutil.copyfile(source,copy)
                captured.append(name)
        with ZipFile(package, "w", ZIP_DEFLATED, compresslevel=3) as archive:
            for name in captured:
                stored = ZIP_STORED if name.endswith((".video", ".jpg")) else ZIP_DEFLATED
                archive.write(snapshot_dir/name, name, compress_type=stored)
        package.replace(target)
    cutoff = (now - timedelta(days=29)).date().isoformat()
    for prior in target_dir.glob("balance-full-????-??-??.zip"):
        if prior.stem.removeprefix("balance-full-") < cutoff:
            prior.unlink(missing_ok=True)
    return target


def restore(package, target):
    target = target.resolve()
    if target.exists():
        raise FileExistsError("恢复目标须是尚不存在的目录")
    with TemporaryDirectory(prefix=".balance-restore-", dir=target.parent) as workspace:
        stage = Path(workspace) / "data"
        with ZipFile(package) as archive:
            names = archive.namelist()
            if "balance.sqlite3" not in names or len(set(names)) != len(names) or not all(map(valid_name, names)):
                raise ValueError("备份文件清单无效")
            for name in names:
                destination = stage / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(name) as source, destination.open("xb") as output:
                    shutil.copyfileobj(source, output)
        db = sqlite3.connect(stage / "balance.sqlite3")
        try:
            verify_database(db)
            files, approved_sources = required_files(db)
        finally:
            db.close()
        if (files - approved_sources) - set(names) or set(names) - files:
            raise ValueError("备份中的录像或证据与数据库清单不符")
        stage.rename(target)
