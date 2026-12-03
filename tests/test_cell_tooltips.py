"""Подсказка над ячейкой списка писем: полный текст, если он не поместился в колонку."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.ui_tasks import run_local

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent
from PySide6.QtGui import QHelpEvent
from PySide6.QtWidgets import QApplication

from mailclient.db import MARK_ANSWERED, Account, Database
from mailclient.mailparse import parse_message
from mailclient.ui import message_table
from test_core import make_raw

LONG = "Pristupni podaci za aviora projektni centar i još mnogo teksta koji se ne uklapa u kolonu"


class TestCellTooltipText(unittest.TestCase):
    def test_elided_text_comes_first_then_own_tooltip(self):
        self.assertEqual(message_table.cell_tooltip(LONG, "", True), f"<p>{LONG}</p>")
        self.assertEqual(message_table.cell_tooltip("Тема", "Вы ответили на это письмо", True),
                         "<p>Тема<br>Вы ответили на это письмо</p>")

    def test_fitting_text_shows_only_own_tooltip(self):
        self.assertEqual(message_table.cell_tooltip(LONG, "", False), "")
        self.assertEqual(message_table.cell_tooltip("Тема", "Письмо переслано", False), "<p>Письмо переслано</p>")

    def test_full_address_is_not_repeated(self):
        tip = "Branislav Rakić <branislav.r@aviora.rs>"
        self.assertEqual(message_table.cell_tooltip("Branislav Rakić", tip, True),
                         "<p>Branislav Rakić &lt;branislav.r@aviora.rs&gt;</p>")

    def test_subject_markup_is_escaped(self):
        self.assertEqual(message_table.cell_tooltip("<b>Акция</b>", "", True), "<p>&lt;b&gt;Акция&lt;/b&gt;</p>")


class TestListTooltips(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from mailclient.ui import main_window, viewer
        self.mw = main_window
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "mail.db")
        self.addCleanup(self.db.close)
        aid = self.db.save_account(Account(name="A", email="a@example.com", storage_dir=self.tmp.name))
        self.ids = []
        for i, (subject, marks) in enumerate(((LONG, 0), ("Re:", 0), (LONG, MARK_ANSWERED))):
            m = parse_message(make_raw("s@example.com", subject, f"text {i}"))
            m.account_id, m.date_ts, m.seen, m.marks = aid, 1700000000 + i, True, marks
            m.spam_reason = "фильтр ещё не обучен"
            self.ids.append(self.db.add_message(m))
        for patch in (mock.patch.object(main_window, "run_task", side_effect=run_local),
                      mock.patch("mailclient.ui.mail_watch.MailWatcher"),
                      mock.patch.object(viewer, "HAS_WEBENGINE", False)):
            patch.start()
            self.addCleanup(patch.stop)
        self.window = main_window.MainWindow(self.db)
        self.window.resize(1200, 700)
        self.window.show()
        self.app.processEvents()
        self.addCleanup(lambda: (self.window.close(), self.app.processEvents()))
        self.table = self.window.table
        self.table.setColumnWidth(self.mw.COL["subject"], 120)
        self.app.processEvents()

    def item(self, mid, key):
        row = next(r for r in range(self.table.rowCount()) if self.table.item(r, 0).data(self.mw.ROLE_ID) == mid)
        return self.table.item(row, self.mw.COL[key])

    def hover(self, mid, key):
        """Подсказка, которую таблица покажет при наведении на ячейку."""
        index = self.table.indexFromItem(self.item(mid, key))
        rect = self.table.visualRect(index)
        self.assertFalse(rect.isEmpty())
        event = QHelpEvent(QEvent.ToolTip, rect.center(), self.table.viewport().mapToGlobal(rect.center()))
        shown = []
        with mock.patch.object(message_table.QToolTip, "showText", side_effect=lambda *a: shown.append(a[1])), \
                mock.patch.object(message_table.QToolTip, "hideText"):
            QApplication.sendEvent(self.table.viewport(), event)
        return shown[0] if shown else ""

    def test_no_spam_filter_tooltip_on_list_cells(self):
        for mid in self.ids:
            for key in ("subject", "date", "size", "to"):
                self.assertNotIn("Спам-фильтр", self.item(mid, key).toolTip())

    def test_truncated_subject_shows_full_text(self):
        self.assertEqual(self.hover(self.ids[0], "subject"), f"<p>{LONG}</p>")

    def test_fitting_subject_shows_nothing(self):
        self.assertEqual(self.hover(self.ids[1], "subject"), "")

    def test_truncated_subject_with_mark_keeps_mark_text(self):
        self.assertEqual(self.hover(self.ids[2], "subject"), f"<p>{LONG}<br>Вы ответили на это письмо</p>")


if __name__ == "__main__":
    unittest.main()
