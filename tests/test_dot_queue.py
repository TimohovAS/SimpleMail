"""A fake IMAP account and synthetic messages only; never use a working profile."""
from __future__ import annotations
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import zipfile

from PySide6.QtWidgets import QApplication
from mailclient import backup, dot_queue, protocols
from mailclient.db import Account, Database
from mailclient.ui.account_dialog import AccountEditDialog
from test_complete_features import FolderIMAP


class DatedIMAP(FolderIMAP):
    def __init__(self):
        super().__init__({"INBOX": {}, "Sent Items": {}})
        self.received = {}

    def uid(self, cmd, *args):
        typ, data = super().uid(cmd, *args)
        if cmd != "FETCH":
            return typ, data
        from mailclient.sync import _uid
        return typ, [(meta + (" INTERNALDATE "+self.received.get(_uid(meta), self.default_date)).encode(), body)
                     if isinstance(item, tuple) and (meta := item[0]) and (body := item[1]) else item
                     for item in data]

    @property
    def default_date(self):
        return protocols.imaplib.Time2Internaldate(self.timestamp)


class DotQueueTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "mail.db"
        self.db = Database(self.path)
        self.addCleanup(self.db.close)
        self.acc = Account(email="fixture@example.com")
        self.db.save_account(self.acc)
        self.now = int(time.time())
        self.im = DatedIMAP()
        self.im.timestamp = self.now + 10

    def add(self, uid, subject, *, folder="INBOX", flags="", body="Synthetic letter for review", arrival=None):
        self.im.boxes[folder][uid] = (protocols.build_message(self.acc, "b@example.com", subject, body).as_bytes(), flags)
        if arrival is not None:
            self.im.received[uid] = protocols.imaplib.Time2Internaldate(arrival)

    def sync(self):
        with mock.patch.object(protocols, "imap_connect", return_value=self.im), \
                mock.patch.object(protocols, "get_password", return_value="fake"):
            protocols.sync_account(self.db, self.acc)

    def pending(self):
        return dot_queue.list_pending(self.path)

    def test_opt_in_new_inbox_only_and_read_only_cli(self):
        self.add(1, "Already here", arrival=self.now-10)
        self.sync()
        self.assertEqual(self.pending(), [])
        dot_queue.set_enabled(self.db, self.acc.id, True, now=self.now)
        self.add(2, "Old message fetched later", arrival=self.now-5)
        self.add(3, "New notice", flags=r"\Seen")
        self.add(4, "Sent mail", folder="Sent Items")
        self.add(5, "Verification code 921546", body="Never export this test token")
        self.add(6, "Personal notice", body="Your one-time password is 921546")
        self.add(7, "Job 482210: done")
        self.sync()
        self.sync()
        output = self.pending()
        self.assertEqual([m["subject"] for m in output], ["Job […]: done", "New notice"])
        sql = "SELECT id,seen,marks FROM messages ORDER BY id"
        before = [tuple(x) for x in self.db.conn().execute(sql)]
        data = subprocess.check_output([sys.executable, "-m", "mailclient.dot_queue", "--database", str(self.path)])
        self.assertNotIn(b"921546", data)
        self.assertNotIn(b"body_text", data)
        self.assertEqual(json.loads(data)["messages"], output)
        self.assertEqual([tuple(x) for x in self.db.conn().execute(sql)], before)
        self.assertEqual(dot_queue.list_pending(self.path, after_id=output[0]["id"]), output[1:])

    def test_disable_revokes_even_pending_items_and_reenable_does_not_backfill(self):
        self.sync()
        dot_queue.set_enabled(self.db, self.acc.id, True, now=self.now)
        self.add(1, "Before disable")
        self.sync()
        self.assertEqual(len(self.pending()), 1)
        dot_queue.set_enabled(self.db, self.acc.id, False)
        self.assertEqual(self.pending(), [])
        dot_queue.set_enabled(self.db, self.acc.id, True, now=self.now+20)
        self.sync()
        self.assertEqual(self.pending(), [])
        self.im.timestamp = self.now + 30
        self.add(2, "After reenable")
        self.sync()
        self.assertEqual([x["subject"] for x in self.pending()], ["After reenable"])

    def test_initial_sync_new_account_and_uidvalidity_reset_never_backfill(self):
        dot_queue.set_enabled(self.db, self.acc.id, True, now=self.now)
        self.add(1, "Already present in uninitialized inbox")
        self.sync()
        self.assertEqual(self.pending(), [])
        self.im.validity["INBOX"] += 10
        self.add(2, "New UID generation")
        self.sync()
        self.assertEqual(self.pending(), [])
        self.add(3, "Next genuine arrival")
        self.sync()
        self.assertEqual([x["subject"] for x in self.pending()], ["Next genuine arrival"])

    def test_no_export_until_body_and_spam_checks(self):
        self.sync()
        dot_queue.set_enabled(self.db, self.acc.id, True, now=self.now)
        self.add(1, "Denied spam")
        self.sync()
        mid = self.pending()[0]["id"]
        self.db.update_message(mid, body_downloaded=False)
        self.assertEqual(self.pending(), [])
        self.db.update_message(mid, body_downloaded=True, is_spam=True)
        self.assertEqual(self.pending(), [])

    def test_identity_change_and_backups_do_not_reuse_consent(self):
        self.sync()
        dot_queue.set_enabled(self.db, self.acc.id, True, now=self.now)
        self.add(1, "After enable")
        self.sync()
        archive = self.path.with_suffix(".smbak")
        backup.create_backup(self.db, archive)
        backup_db = self.path.with_name("backup.db")
        with zipfile.ZipFile(archive) as z:
            backup_db.write_bytes(z.read("mail.db"))
        self.assertEqual(dot_queue.list_pending(backup_db), [])
        with closing(sqlite3.connect(backup_db)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM settings WHERE key GLOB 'dot_*'").fetchone()[0], 0)
        self.acc.email = "different@example.com"
        self.db.save_account(self.acc, dot_access=True)
        self.assertFalse(dot_queue.enabled(self.db, self.acc.id))
        self.assertEqual(self.pending(), [])

    def test_first_mail_in_other_account_stays_out_without_own_opt_in(self):
        self.sync()
        dot_queue.set_enabled(self.db, self.acc.id, True, now=self.now)
        other = Account(email="second@example.com")
        self.db.save_account(other)
        with mock.patch.object(protocols, "imap_connect", return_value=self.im), \
                mock.patch.object(protocols, "get_password", return_value="fake"):
            protocols.sync_account(self.db, other)
            self.add(1, "One mail visible only for the enabled account")
            protocols.sync_account(self.db, other)
            protocols.sync_account(self.db, self.acc)
        self.assertEqual([item["account_id"] for item in self.pending()], [self.acc.id])

    def test_checkbox_is_opt_in_and_saved_in_account_dialog(self):
        self.app = QApplication.instance() or QApplication([])
        with mock.patch("mailclient.ui.account_dialog.set_password", return_value=True):
            dialog = AccountEditDialog(self.db, self.acc)
            self.assertFalse(dialog.dot_access.isChecked())
            self.assertEqual(dialog.dot_access.text(), "Доступен для Дота")
            dialog.dot_access.setChecked(True)
            dialog._persist(self.acc)
            self.assertTrue(dot_queue.enabled(self.db, self.acc.id))
            dialog = AccountEditDialog(self.db, self.acc)
            self.assertTrue(dialog.dot_access.isChecked())
            dialog.dot_access.setChecked(False)
            dialog._persist(self.acc)
            self.assertFalse(dot_queue.enabled(self.db, self.acc.id))


if __name__ == "__main__":
    unittest.main()
