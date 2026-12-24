"""Поле «Текущая папка / Текущий ящик / Все ящики» действует только во время поиска."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from tests.ui_tasks import run_local

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from mailclient.db import Account, Database, Message
from mailclient.ui import main_window, viewer


class TestSearchScope(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "mail.db")
        self.addCleanup(self.db.close)
        self.accounts = [self.db.save_account(Account(
            name=f"Account {i}", email=f"a{i}@example.com", storage_dir=self.tmp.name)) for i in range(2)]
        for account_id in self.accounts:
            for folder in ("inbox", "spam"):
                self.db.add_message(Message(account_id=account_id, folder=folder, subject=f"{folder} {account_id}",
                                            sender="s@example.com", date_ts=1700000000, seen=True))
        for patch in (mock.patch.object(main_window, "run_task", side_effect=run_local),
                      mock.patch("mailclient.ui.mail_watch.MailWatcher"),
                      mock.patch.object(viewer, "HAS_WEBENGINE", False)):
            patch.start()
            self.addCleanup(patch.stop)
        self.window = main_window.MainWindow(self.db)
        self.addCleanup(self.close_window)
        self.window.show()
        self.open_folder(0, "inbox")

    def close_window(self):
        self.window.close()
        self.app.processEvents()

    def open_folder(self, account, view):
        self.window.tree.setCurrentItem(self.window._folder_item(self.accounts[account], view))
        self.app.processEvents()

    def set_scope(self, value):
        self.window.search_scope.setCurrentIndex(self.window.search_scope.findData(value))

    def subjects(self):
        self.window._run_search()
        self.app.processEvents()
        table = self.window.table
        return sorted(table.item(row, main_window.COL["subject"]).text() for row in range(table.rowCount()))

    def assert_folder_only(self, visible=False):
        self.assertEqual(self.window.search_scope.currentData(), "folder")
        self.assertEqual(self.window.search_scope.isVisible(), visible)

    def test_hidden_without_search_and_shown_while_searching(self):
        self.assert_folder_only()
        self.window.search.setText("inbox")
        self.assert_folder_only(visible=True)
        self.set_scope("all")
        self.assertEqual(self.subjects(), [f"inbox {a}" for a in self.accounts])

    def test_clearing_search_returns_to_current_folder(self):
        self.window.search.setText("a")
        self.set_scope("all")
        self.window.search.clear()
        self.assert_folder_only()
        self.assertEqual(self.subjects(), [f"inbox {self.accounts[0]}"])
        self.assertTrue(self.window.table.isColumnHidden(main_window.COL["account"]))

    def test_date_filter_counts_as_search(self):
        self.window.date_from_on.setChecked(True)
        self.assertTrue(self.window.search_scope.isVisible())
        self.set_scope("all")
        self.window.date_from_on.setChecked(False)
        self.assert_folder_only()

    def test_switching_folder_or_account_resets_scope_and_keeps_text(self):
        for account, view in ((0, "spam"), (1, "inbox")):
            for scope in ("account", "all"):
                with self.subTest(account=account, view=view, scope=scope):
                    self.open_folder(0, "inbox")
                    self.window.search.setText("example")
                    self.set_scope(scope)
                    self.open_folder(account, view)
                    self.assertEqual(self.window.search.text(), "example")
                    self.assert_folder_only(visible=True)
                    self.assertEqual(self.subjects(), [f"{view} {self.accounts[account]}"])

    def test_refresh_of_same_folder_keeps_search_scope(self):
        self.window.search.setText("inbox")
        self.set_scope("all")
        self.window.reload_tree()
        self.app.processEvents()
        self.assertEqual(self.window.search_scope.currentData(), "all")

    def test_global_search_waits_for_text_without_listing_everything(self):
        self.window._global_search()
        self.app.processEvents()
        self.assertTrue(self.window.search_scope.isVisible())
        self.assertEqual(self.window.search_scope.currentData(), "all")
        self.assertEqual(self.subjects(), [f"inbox {self.accounts[0]}"])
        self.window.search.setText("spam")
        self.assertEqual(self.subjects(), [f"spam {a}" for a in self.accounts])

    def test_abandoned_global_search_resets(self):
        self.window._global_search()
        self.window.search_scope.setFocus()  # выбор области до ввода текста — ещё не уход из поиска
        self.app.processEvents()
        self.assertTrue(self.window.search_scope.isVisible())
        self.window.table.setFocus()
        self.app.processEvents()
        self.assert_folder_only()


if __name__ == "__main__":
    unittest.main()
