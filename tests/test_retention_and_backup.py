import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

import storage
from app import Handler, Problem
from full_backup import create, restore


class RetentionTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        data = self.root / "data"
        paths = patch.multiple(storage, DATA=data, DB=data/"balance.sqlite3",
                               MEDIA=data/"media", ARCHIVES=data/"archives", BACKUPS=data/"backups")
        paths.start()
        self.addCleanup(paths.stop)
        environment = patch.dict("os.environ", BALANCE_BACKUP_DIR=str(data/"backups"))
        environment.start()
        self.addCleanup(environment.stop)
        storage.initialize()
        self.handler = Handler.__new__(Handler)
        self.rid = "a" * 32
        self.video = storage.MEDIA / self.rid / "source.video"
        self.video.parent.mkdir()
        self.video.write_bytes(b"sample video")
        self.frame = self.video.with_name("0-1000.jpg")
        self.frame.write_bytes(b"sample frame")
        date = "2020-06-01T08:00:00+08:00"
        with storage.connection(True) as db:
            db.execute("INSERT INTO users(id,name,role,password) VALUES ('test','测试','inspector','placeholder')")
            db.execute("INSERT INTO jobs VALUES (?,'test','test.mp4','hash',?,'ready',100,NULL,?)",
                       (self.rid,date,date))
            device = storage.device_by_id(db,"F001")
            body = {"device": device, "readings": [
                {"value":"200","unit":"g","range":"220","frame":self.frame.name,"seconds":1}]}
            db.execute("INSERT INTO records VALUES (?,'test','F001',?,?,'reviewed',0)",
                       (self.rid,storage.dump(body),date))
        self.approval = {"id":self.rid,"approver":"测试审批","approval_no":"T-001","reason":"到期验证"}

    def cleanup_record(self):
        with storage.connection(True) as db:
            self.handler.retention_cleanup(db,"admin",self.approval)

    def test_calendar_year_and_leap_day(self):
        def expired(start, now):
            return Handler._is_expired_3y(start,datetime.fromisoformat(now).replace(tzinfo=timezone.utc))
        self.assertFalse(expired("2024-01-01T08:00","2026-12-31T08:00"))
        self.assertTrue(expired("2024-01-01T08:00","2027-01-01T08:00"))
        self.assertFalse(expired("2024-02-29T08:00","2027-02-28T23:59"))
        self.assertTrue(expired("2024-02-29T08:00","2027-03-01T08:00"))

    def test_range_validation_rejects_incompatible_capacity(self):
        body = {"device":{"ranges":[{"max":"40"},{"max":"120"}],"weights":[{"g":"100"}]},
                "readings":[{"range":"40","value":"100000","unit":"mg"}]}
        with self.assertRaises(Problem):
            Handler.validate_reading_ranges(body)
        body["readings"][0]["range"] = "120"
        Handler.validate_reading_ranges(body)

    def test_approval_failure_and_cleanup_retry(self):
        with patch.object(storage,"audit",side_effect=sqlite3.OperationalError("approval failure")):
            with self.assertRaises(sqlite3.OperationalError):
                self.cleanup_record()
        self.assertTrue(self.video.is_file())
        audit = storage.audit

        def fail_after_file_removal(db, actor, action, *args, **kwargs):
            if action == "到期归档清理":
                raise sqlite3.OperationalError("completion failure")
            return audit(db,actor,action,*args,**kwargs)

        with patch.object(storage,"audit",side_effect=fail_after_file_removal):
            with self.assertRaises(sqlite3.OperationalError):
                self.cleanup_record()
        with storage.connection() as db:
            self.assertEqual(self.handler._retention_log(db)[0]["state"],"pending")
            self.assertEqual(db.execute("SELECT count(*) FROM audit").fetchone()[0],1)
        self.cleanup_record()
        self.assertFalse(self.video.exists())
        with storage.connection() as db:
            self.assertEqual(self.handler._retention_log(db)[0]["state"],"complete")
        restored = self.root / "restored"
        restore(create(),restored)
        self.assertTrue((restored/"archives"/f"{self.rid}-archive.json").is_file())
        self.assertEqual((restored/"media"/self.rid/self.frame.name).read_bytes(),self.frame.read_bytes())

    def test_restore_rejects_missing_evidence(self):
        source = create()
        incomplete = self.root / "incomplete.zip"
        with ZipFile(source) as original, ZipFile(incomplete,"w") as filtered:
            for name in original.namelist():
                if not name.endswith(".jpg"):
                    filtered.writestr(name,original.read(name))
        target = self.root / "restored"
        with self.assertRaisesRegex(ValueError,"清单不符"):
            restore(incomplete,target)
        self.assertFalse(target.exists())
