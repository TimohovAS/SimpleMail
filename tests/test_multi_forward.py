"""«Переслать» при нескольких выбранных письмах: каждое письмо — в своём окне пересылки."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QItemSelectionModel
from PySide6.QtWidgets import QApplication, QMessageBox

from mailclient.db import MARK_FORWARDED, Account, Database, Message
from mailclient.errors import MailOperationError
from mailclient.ui import main_window, viewer


def run_all(fn, *args, local=False, on_done=None, on_error=None, on_progress=None, **kwargs):
    """Сетевые задачи тоже выполняются сразу: загрузку тела письма подменяет тест."""
    try:
        result = fn(*args, **kwargs)
    except Exception as error:  # noqa: BLE001 — как Task.run
        if on_error:
            on_error(main_window.explain(error))
        return
    if on_done:
        on_done(result)


class TestMultiForward(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "mail.db")
        self.addCleanup(self.db.close)
        self.account = self.db.save_account(Account(name="A", email="a@example.com", storage_dir=self.tmp.name))
        self.ids = [self.db.add_message(Message(
            account_id=self.account, subject=f"Message {i}", sender="sender@example.com",
            recipients="a@example.com", body_text=f"Body {i}", date_ts=1700000000 + i, seen=True,
        )) for i in range(3)]
        for patch in (mock.patch.object(main_window, "run_task", side_effect=run_all),
                      mock.patch("mailclient.ui.mail_watch.MailWatcher"),
                      mock.patch.object(viewer, "HAS_WEBENGINE", False)):
            patch.start()
            self.addCleanup(patch.stop)
        self.window = main_window.MainWindow(self.db)
        self.addCleanup(self.close_window)
        self.window.show()
        self.app.processEvents()

    def close_window(self):
        self.window.close()
        self.app.processEvents()

    def select_rows(self, rows):
        table = self.window.table
        table.clearSelection()
        for row in rows:
            table.selectionModel().select(table.model().index(row, 0),
                                          QItemSelectionModel.Select | QItemSelectionModel.Rows)
        self.app.processEvents()

    def row_ids(self):
        return [self.window.table.item(r, 0).data(main_window.ROLE_ID) for r in range(self.window.table.rowCount())]

    def test_forward_enabled_for_several_and_opens_window_per_message(self):
        self.select_rows([0, 1, 2])
        self.assertEqual(len(self.window._selected_ids()), 3)
        self.assertTrue(self.window.acts["forward"].isEnabled())
        self.assertFalse(self.window.acts["reply"].isEnabled())
        self.assertFalse(self.window.acts["reply_all"].isEnabled())
        with mock.patch.object(self.window, "_open_compose") as compose:
            self.window.acts["forward"].trigger()
        self.assertEqual(compose.call_count, 3)
        order = self.row_ids()
        subjects = [c.kwargs["subject"] for c in compose.call_args_list]
        self.assertEqual(subjects, ["Fwd: " + self.db.message(mid).subject for mid in order])
        for call, mid in zip(compose.call_args_list, order):
            self.assertEqual(call.kwargs["mark_source"], [mid, MARK_FORWARDED])
            # Вложения письма, уже открытого в просмотре, берутся готовыми, остальные дочитываются в окне.
            self.assertTrue(call.kwargs.get("attachments_from") == mid or "attachments" in call.kwargs)
            self.assertEqual(call.kwargs["quote_text"], self.db.message(mid).body_text)

    def test_not_downloaded_message_is_fetched_and_failures_reported(self):
        self.db.update_message(self.ids[0], body_downloaded=False)
        self.db.update_message(self.ids[1], body_downloaded=False)
        real = main_window.fetch_message_body

        def fetch(db, mid, cancel=None):
            if mid == self.ids[1]:
                raise MailOperationError("нет связи")
            db.update_message(mid, body_downloaded=True)
            return real(db, mid)

        self.select_rows([0, 1, 2])
        with mock.patch.object(main_window, "fetch_message_body", side_effect=fetch), \
                mock.patch.object(self.window, "_open_compose") as compose, \
                mock.patch.object(main_window.QMessageBox, "warning") as warning:
            self.window._forward()
        forwarded = [c.kwargs["mark_source"][0] for c in compose.call_args_list]
        self.assertEqual(sorted(forwarded), sorted([self.ids[0], self.ids[2]]))
        warning.assert_called_once()
        self.assertIn("Message 1", warning.call_args.args[2])
        self.assertIn(self.ids[0], self.window._sync_refresh_ids)

    def test_drafts_are_skipped_and_many_messages_need_confirmation(self):
        self.db.update_message(self.ids[0], folder="drafts")
        with mock.patch.object(self.window, "_selected_ids", return_value=list(self.ids)), \
                mock.patch.object(self.window, "_selected_folders",
                                  return_value={self.ids[0]: "drafts", self.ids[1]: "inbox", self.ids[2]: "inbox"}), \
                mock.patch.object(self.window, "_open_compose") as compose:
            self.window._forward()
            self.assertEqual([c.kwargs["mark_source"][0] for c in compose.call_args_list], self.ids[1:])
            compose.reset_mock()
            with mock.patch.object(main_window, "FORWARD_CONFIRM_COUNT", 1), \
                    mock.patch.object(main_window.QMessageBox, "question", return_value=QMessageBox.No) as ask:
                self.window._forward()
            ask.assert_called_once()
            compose.assert_not_called()

    def test_single_message_forward_unchanged(self):
        self.select_rows([0])
        self.assertTrue(self.window.acts["forward"].isEnabled())
        with mock.patch.object(self.window, "_open_compose") as compose:
            self.window._forward()
        self.assertEqual(compose.call_count, 1)


if __name__ == "__main__":
    unittest.main()
