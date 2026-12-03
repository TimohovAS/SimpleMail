"""Список писем с колонкой флажков выбора.

Флажок в строке показывает, выделено ли письмо, а щелчок по нему добавляет письмо к выделению
или убирает его (как Ctrl+щелчок). Флажок в заголовке колонки выделяет все письма или снимает
выделение. Отдельного состояния «отмечено» нет: все действия по-прежнему работают с выделением.
"""
from __future__ import annotations

import html

from PySide6.QtCore import QEvent, QItemSelectionModel, QPointF, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPalette
from PySide6.QtWidgets import (QApplication, QHeaderView, QStyle, QStyledItemDelegate, QStyleOptionButton,
                               QStyleOptionViewItem, QTableWidget, QToolTip)

from .theme import is_dark

ROLE_UNREAD = Qt.UserRole + 2
UNREAD_TEXT_DARK = QColor("#ffd180")

# Отступ от края колонки, в котором щелчок по заголовку остаётся изменением ширины соседней колонки.
_EDGE = 4


def _indicator_size(style, widget) -> QSize:
    return QSize(style.pixelMetric(QStyle.PM_IndicatorWidth, None, widget),
                 style.pixelMetric(QStyle.PM_IndicatorHeight, None, widget))


def is_elided(option: QStyleOptionViewItem) -> bool:
    """Не помещается ли текст ячейки целиком (Qt рисует его с «…» в конце)."""
    if not option.text:
        return False
    widget = option.widget
    style = widget.style() if widget else QApplication.style()
    rect = style.subElementRect(QStyle.SE_ItemViewItemText, option, widget)
    margin = style.pixelMetric(QStyle.PM_FocusFrameHMargin, None, widget) + 1  # как у QCommonStyle
    return option.fontMetrics.horizontalAdvance(option.text) > rect.width() - 2 * margin


def cell_tooltip(text: str, tip: str, elided: bool) -> str:
    """Подсказка ячейки: полный текст, если он обрезан, и собственная подсказка ячейки.

    Если собственная подсказка уже содержит весь текст (полный адрес в «От»/«Кому»), она одна.
    Текст письма экранируется: тема вида «<b>…» не должна стать разметкой подсказки.
    """
    lines = []
    if elided and text and text not in tip:
        lines.append(text)
    if tip:
        lines.append(tip)
    if not lines:
        return ""
    return "<p>" + "<br>".join(html.escape(line).replace("\n", "<br>") for line in lines) + "</p>"


class MessageDelegate(QStyledItemDelegate):
    """Выделяет непрочитанные письма в тёмной теме, в том числе при выборе строки.

    Подсказка над ячейкой показывает её полный текст, если он не поместился в колонку.
    """

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if index.data(ROLE_UNREAD) and is_dark():
            option.palette.setColor(QPalette.Text, UNREAD_TEXT_DARK)
            option.palette.setColor(QPalette.HighlightedText, UNREAD_TEXT_DARK)

    def helpEvent(self, event, view, option, index):
        if event is None or view is None or event.type() != QEvent.ToolTip or not index.isValid():
            return super().helpEvent(event, view, option, index)
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        tip = cell_tooltip(opt.text or "", str(index.data(Qt.ToolTipRole) or ""), is_elided(opt))
        if tip:
            QToolTip.showText(event.globalPos(), tip, view, option.rect)
        else:
            QToolTip.hideText()
        return True


class SelectionCheckDelegate(QStyledItemDelegate):
    """Рисует в ячейке флажок по центру: включён, если строка выделена."""

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        widget = opt.widget
        style = widget.style() if widget else QApplication.style()
        style.drawPrimitive(QStyle.PE_PanelItemViewItem, opt, painter, widget)
        check = QStyleOptionViewItem(opt)
        check.rect = QStyle.alignedRect(opt.direction, Qt.AlignCenter, _indicator_size(style, widget), opt.rect)
        selected = bool(opt.state & QStyle.State_Selected)
        check.state = (opt.state & ~QStyle.State_HasFocus & ~QStyle.State_Selected) | (
            QStyle.State_On if selected else QStyle.State_Off)
        style.drawPrimitive(QStyle.PE_IndicatorItemViewItemCheck, check, painter, widget)


class CheckHeader(QHeaderView):
    """Заголовок списка: в колонке флажков — флажок «выделить все / снять выделение»."""

    toggle_all = Signal()

    def __init__(self, check_column: int, parent=None):
        super().__init__(Qt.Horizontal, parent)
        self.check_column = check_column
        self.check_state = lambda: Qt.Unchecked
        self._pressed_check = False
        self._press = None  # где нажали на флажок: если мышь потянут, колонку перетаскивают, а не щёлкают

    def _on_check(self, pos) -> bool:
        section = self.logicalIndexAt(pos)
        if section != self.check_column:
            return False
        start = self.sectionViewportPosition(section)
        return start + _EDGE <= pos.x() <= start + self.sectionSize(section) - _EDGE

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._on_check(event.position().toPoint()):
            self._pressed_check = True
            self._press = (QPointF(event.position()), QPointF(event.globalPosition()), event.modifiers())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._pressed_check and event.buttons() & Qt.LeftButton and self.sectionsMovable():
            pos, global_pos, modifiers = self._press
            if (event.position() - pos).manhattanLength() >= QApplication.startDragDistance():
                # Мышь потянули с флажка: это перетаскивание колонки. Отдаём заголовку отложенное
                # нажатие, дальше он перемещает колонку сам, как любую другую.
                self._pressed_check = False
                super().mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, pos, global_pos,
                                                    Qt.LeftButton, Qt.LeftButton, modifiers))
            else:
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._pressed_check and event.button() == Qt.LeftButton:
            self._pressed_check = False
            event.accept()
            if self._on_check(event.position().toPoint()):
                self.toggle_all.emit()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self._on_check(event.position().toPoint()):
            event.accept()  # второй щелчок двойного — тоже переключение, а не сортировка
            self.toggle_all.emit()
            return
        super().mouseDoubleClickEvent(event)

    def paintSection(self, painter, rect: QRect, logical_index: int):
        painter.save()
        super().paintSection(painter, rect, logical_index)
        painter.restore()
        if logical_index != self.check_column or not rect.isValid():
            return
        opt = QStyleOptionButton()
        opt.rect = QStyle.alignedRect(Qt.LeftToRight, Qt.AlignCenter, _indicator_size(self.style(), self), rect)
        state = self.check_state()
        opt.state = QStyle.State_Enabled | {Qt.Checked: QStyle.State_On,
                                            Qt.PartiallyChecked: QStyle.State_NoChange}.get(state, QStyle.State_Off)
        self.style().drawPrimitive(QStyle.PE_IndicatorCheckBox, opt, painter, self)


class MessageTable(QTableWidget):
    """Таблица писем: щелчок по флажку строки переключает её выделение, не трогая остальные."""

    def __init__(self, rows: int, columns: int, check_column: int, parent=None):
        super().__init__(rows, columns, parent)
        self.check_column = check_column
        self.check_header = CheckHeader(check_column, self)
        self.setHorizontalHeader(self.check_header)
        self.check_header.check_state = self.selection_state
        self.check_header.toggle_all.connect(self.toggle_all)
        self.setItemDelegate(MessageDelegate(self))
        self.setItemDelegateForColumn(check_column, SelectionCheckDelegate(self))
        self._selected_rows = 0
        self.selectionModel().selectionChanged.connect(self._count_selected)
        for signal in (self.model().rowsInserted, self.model().rowsRemoved, self.model().modelReset):
            signal.connect(self._count_selected)

    def _count_selected(self, *_):
        model = self.selectionModel()
        self._selected_rows = len({index.row() for index in model.selectedIndexes()}) if model is not None else 0
        self.check_header.updateSection(self.check_column)

    def selectionCommand(self, index, event=None):
        if index.isValid() and index.column() == self.check_column and event is not None:
            if event.type() == QEvent.MouseButtonPress:
                return QItemSelectionModel.Toggle | QItemSelectionModel.Rows
            if event.type() in (QEvent.MouseMove, QEvent.MouseButtonRelease):
                return QItemSelectionModel.NoUpdate  # протаскивание по флажкам не выделяет диапазон
        return super().selectionCommand(index, event)

    def selection_state(self):
        rows, selected = self.rowCount(), self._selected_rows
        if not rows or not selected:
            return Qt.Unchecked
        return Qt.Checked if selected >= rows else Qt.PartiallyChecked

    def toggle_all(self):
        """Флажок в заголовке: выделить все письма, а если выделены все — снять выделение."""
        self.setFocus()
        if self.rowCount() and self.selection_state() == Qt.Checked:
            self.clearSelection()
        else:
            self.selectAll()
