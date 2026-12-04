"""«Переслать» при нескольких выбранных письмах: адресат один раз, каждое письмо уходит отдельно в фоне."""
import json
import os
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QItemSelectionModel
from PySide6.QtWidgets import QApplication, QMessageBox

from mailclient.db import MARK_FORWARDED, Account, Database, Message
from mailclient.errors import MailOperationError
from mailclient.mailparse import attachments, parse_message
from mailclient.ui import forward_many, main_window, viewer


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

    def forward(self, values=None, accepted=True):
        values = values or dict(account_id=self.account, to="boss@example.com", cc="", intro="FYI",
                                signature_html="", signature_id=None)
        dialog = mock.Mock()
        dialog.exec.return_value = main_window.QDialog.Accepted if accepted else main_window.QDialog.Rejected
        dialog.values.return_value = dict(values)
        delivered = []
        results = iter(getattr(self, "results", []))

        def deliver(mid, finished=None):
            delivered.append(mid)
            if finished:
                finished(next(results, "sent"))

        with mock.patch.object(main_window, "ForwardManyDialog", return_value=dialog) as make, \
                mock.patch.object(self.window, "_deliver_in_background", side_effect=deliver), \
                mock.patch.object(self.window, "_open_compose") as compose:
            self.window._forward()
        compose.assert_not_called()  # окна писем не открываются
        return make, delivered

    def outbox(self):
        rows = self.db.conn().execute("SELECT id FROM messages WHERE folder='outbox' ORDER BY id").fetchall()
        return [self.db.message(r["id"]) for r in rows]

    def test_forward_enabled_for_several_and_sends_each_in_background(self):
        self.select_rows([0, 1, 2])
        self.assertEqual(len(self.window._selected_ids()), 3)
        self.assertTrue(self.window.acts["forward"].isEnabled())
        self.assertFalse(self.window.acts["reply"].isEnabled())
        self.assertFalse(self.window.acts["reply_all"].isEnabled())
        make, delivered = self.forward()
        self.assertEqual(make.call_args.args[1], 3)
        out = self.outbox()
        self.assertEqual(delivered, [m.id for m in out])
        order = self.row_ids()
        self.assertEqual([m.subject for m in out], ["Fwd: " + self.db.message(mid).subject for mid in order])
        for m, mid in zip(out, order):
            state = json.loads(m.compose_state)
            self.assertEqual(state["mark_source"], [mid, MARK_FORWARDED])
            self.assertEqual(m.recipients, "boss@example.com")
            self.assertEqual(m.delivery_state, "pending")
            self.assertIn("FYI", m.body_text)
            self.assertIn(self.db.message(mid).body_text, m.body_text)
            self.assertIn("Пересылаемое сообщение", m.body_text)

    def test_cancelled_dialog_sends_nothing(self):
        self.select_rows([0, 1])
        _, delivered = self.forward(accepted=False)
        self.assertEqual(delivered, [])
        self.assertEqual(self.outbox(), [])

    def test_no_connection_stops_queue_rest_stays_in_outbox(self):
        self.results = ["queued"]
        self.select_rows([0, 1, 2])
        _, delivered = self.forward()
        self.assertEqual(len(delivered), 1)
        self.assertEqual(len(self.outbox()), 3)  # остальные уйдут при следующей проверке почты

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
                mock.patch.object(self.window, "_delivery_notice") as notice:
            self.forward()
        sources = [json.loads(m.compose_state)["mark_source"][0] for m in self.outbox()]
        self.assertEqual(sorted(sources), sorted([self.ids[0], self.ids[2]]))
        notice.assert_called_once()
        self.assertIn("Message 1", notice.call_args.args[2])
        self.assertIn(self.ids[0], self.window._sync_refresh_ids)

    def test_drafts_are_skipped(self):
        with mock.patch.object(self.window, "_selected_ids", return_value=list(self.ids)), \
                mock.patch.object(self.window, "_selected_folders",
                                  return_value={self.ids[0]: "drafts", self.ids[1]: "inbox", self.ids[2]: "inbox"}):
            make, _ = self.forward()
        self.assertEqual(make.call_args.args[1], 2)
        sources = [json.loads(m.compose_state)["mark_source"][0] for m in self.outbox()]
        self.assertEqual(sources, self.ids[1:])

    def test_single_message_forward_still_opens_window(self):
        self.select_rows([0])
        self.assertTrue(self.window.acts["forward"].isEnabled())
        with mock.patch.object(self.window, "_open_compose") as compose:
            self.window._forward()
        self.assertEqual(compose.call_count, 1)
        self.assertTrue(compose.call_args.kwargs["subject"].startswith("Fwd: "))


class TestBuildForward(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "mail.db")
        self.addCleanup(self.db.close)
        self.acc_id = self.db.save_account(Account(name="Me", email="me@example.com", storage_dir=self.tmp.name))

    def test_attachments_inline_images_signature_and_text(self):
        em = EmailMessage()
        em["From"] = "Ann <ann@example.com>"
        em["To"] = "me@example.com"
        em["Subject"] = "Отчёт"
        em.set_content("Plain report")
        em.add_alternative("<p>Rich <b>report</b> <img src='cid:pic1'></p>", subtype="html")
        em.get_payload()[1].add_related(b"\x89PNGdata", maintype="image", subtype="png", cid="<pic1>")
        em.add_attachment(b"%PDF-1", maintype="application", subtype="pdf", filename="report.pdf")
        m = parse_message(em.as_bytes())
        m.account_id = self.acc_id
        mid = self.db.add_message(m)
        source = self.db.message(mid)
        account = self.db.account(self.acc_id)
        raw, state = forward_many.build_forward(self.db, source, account, "boss@example.com", cc="cc@example.com",
                                                intro="Смотри\nниже", signature_html="<p>Андрей</p>", signature_id=None)
        out = parse_message(raw)
        self.assertEqual(out.subject, "Fwd: Отчёт")
        self.assertIn("boss@example.com", out.recipients)
        self.assertEqual(attachments(raw), [("report.pdf", b"%PDF-1")])
        self.assertIn("Смотри", out.body_text)
        self.assertIn("Андрей", out.body_text)
        self.assertIn("Plain report", out.body_text)
        self.assertIn("Ann", out.body_text)
        self.assertIn("report", out.body_html)
        self.assertIn("cid:pic1", out.body_html)
        self.assertIn("pic1", viewer.inline_parts(raw))
        self.assertEqual(state["mark_source"], [mid, MARK_FORWARDED])
        self.assertEqual(state["cc"], "cc@example.com")
        # Письмо можно открыть из «Исходящих» для правки — как обычную пересылку.
        saved = self.db.save_composition(self.acc_id, raw, state, None, queued=True)
        self.assertEqual(self.db.message(saved).folder, "outbox")
        self.assertEqual(self.db.attachment_names(saved, self.db.message(saved).raw), ["report.pdf"])


class TestForwardManyDialog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_recipient_required_and_values(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Database(Path(tmp.name) / "mail.db")
        self.addCleanup(db.close)
        acc = db.save_account(Account(name="Me", email="me@example.com", storage_dir=tmp.name))
        dlg = forward_many.ForwardManyDialog(db, 4, acc)
        self.assertIn("4", dlg.windowTitle())
        with mock.patch.object(forward_many.QMessageBox, "warning") as warning:
            dlg._accept()
        warning.assert_called_once()
        self.assertNotEqual(dlg.result(), forward_many.QDialog.Accepted)
        dlg.to.setText("boss@example.com, ")
        dlg.text.setPlainText("Привет")
        dlg._accept()
        self.assertEqual(dlg.result(), forward_many.QDialog.Accepted)
        self.assertEqual(dlg.values()["to"], "boss@example.com")
        self.assertEqual(dlg.values()["account_id"], acc)
        self.assertEqual(dlg.values()["intro"], "Привет")


if __name__ == "__main__":
    unittest.main()
