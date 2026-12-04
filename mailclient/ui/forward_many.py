"""Пересылка нескольких писем сразу: адресат вводится один раз, каждое письмо уходит
отдельным письмом в фоне — так же, как если бы «Переслать» нажали на каждом."""
from __future__ import annotations

from ..i18n import tr

import base64
import html as html_lib

from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel, QMessageBox, QPlainTextEdit, QVBoxLayout,
)

from ..db import MARK_FORWARDED, Database
from ..mailparse import html_to_text
from ..protocols import build_message
from .address_book import AddressEdit
from .compose_dialog import SIG_SEPARATOR, body_inner, quote_html, read_attachments, signature_block
from .editor import CID_RE
from .image_resources import extract_inline_images


def forward_subject(subject: str) -> str:
    subject = subject or ""
    return subject if subject.lower().startswith("fwd:") else "Fwd: " + subject


def forward_header(m) -> str:
    return tr("-------- Пересылаемое сообщение --------\nОт: {0}\nКому: {1}\nТема: {2}",
              m.sender, m.recipients, m.subject or "")


def build_forward(db: Database, m, account, to: str, cc: str = "", intro: str = "", signature_html: str = "",
                  signature_id=None):
    """Письмо-пересылка m (с загруженным телом) — как его собрало бы окно «Переслать»:
    текст пользователя, подпись, шапка «Пересылаемое сообщение», исходный текст с картинками
    и все вложения. Возвращает (байты письма, compose_state) для db.save_composition.
    Работает в фоновом потоке: виджетов не создаёт."""
    from .viewer import inline_parts
    header = forward_header(m)
    signature, sig_images = extract_inline_images(signature_html or "")
    lines = "".join(f"<p>{html_lib.escape(line) or '<br>'}</p>" for line in intro.splitlines())
    body_html = ((lines + "<p><br></p>" if intro.strip() else "") + signature_block(signature)
                 + quote_html(header, m.body_text, m.body_html))
    document = f"<html><head><meta charset='utf-8'></head><body>{body_html}</body></html>"
    used = set(CID_RE.findall(document))
    images = [(cid, mime, data) for cid, (mime, data) in inline_parts(m.raw).items() if cid in used]
    images += [image for image in sig_images if image[0] in used]
    sig_text = html_to_text(body_inner(signature)).strip()
    parts = []
    if intro.strip():
        parts += [intro.rstrip(), ""]
    if sig_text:
        parts += [SIG_SEPARATOR, sig_text, ""]
    parts += [header, "", m.body_text or html_to_text(m.body_html or "")]
    plain = "\n".join(parts)
    files = read_attachments(m.raw, m.raw_path)
    if files is None:
        files = db.message_attachments(m.id)
    subject = forward_subject(m.subject)
    em = build_message(account, to, subject, plain, cc=cc, attachments=list(files or []),
                       html=document, inline_images=images)
    state = dict(to=to, cc=cc, bcc="", html=document, mode="html", in_reply_to="", references="",
                 quote_header=header, mark_source=[m.id, MARK_FORWARDED], signature_id=signature_id,
                 inline_images=[(cid, mime, base64.b64encode(data).decode()) for cid, mime, data in images])
    return em.as_bytes(), state


class ForwardManyDialog(QDialog):
    """Кому переслать выбранные письма. Каждое уйдёт отдельным письмом."""

    def __init__(self, db: Database, count: int, account_id: int | None, parent=None):
        super().__init__(parent)
        self.db = db
        self.setWindowTitle(tr("Переслать письма: {0}", count))
        self.resize(560, 300)
        self.account = QComboBox()
        for a in db.accounts():
            self.account.addItem(a.email if a.name in ("", a.email) else f"{a.name} <{a.email}>", a.id)
            if a.id == account_id:
                self.account.setCurrentIndex(self.account.count() - 1)
        self.sig = QComboBox()
        self.sig.addItem(tr("Без подписи"), None)
        for s in db.signatures():
            self.sig.addItem(s.name, s.id)
        self.sig.setToolTip(tr("Подпись в конце письма. По умолчанию — та, что выбрана в настройках ящика"))
        self._select_account_signature()
        self.account.currentIndexChanged.connect(self._select_account_signature)
        self.to = AddressEdit(db)
        self.cc = AddressEdit(db)
        self.text = QPlainTextEdit()
        self.text.setPlaceholderText(tr("Необязательно: этот текст будет в начале каждого письма"))
        form = QFormLayout()
        form.addRow(tr("От:"), self.account)
        form.addRow(tr("Кому:"), self.to)
        form.addRow(tr("Копия:"), self.cc)
        form.addRow(tr("Подпись:"), self.sig)
        form.addRow(tr("Текст:"), self.text)
        note = QLabel(tr("Каждое письмо уйдёт отдельным письмом со своими вложениями. "
                         "Отправка идёт в фоне — можно продолжать работу."))
        note.setWordWrap(True)
        note.setProperty("tone", "muted")
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(tr("Отправить"))
        buttons.button(QDialogButtonBox.Cancel).setText(tr("Отмена"))
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(note)
        lay.addWidget(buttons)
        self.to.setFocus()

    def _select_account_signature(self, *_):
        aid = self.account.currentData()
        acc = self.db.account(aid) if aid else None
        i = self.sig.findData(acc.signature_id) if acc and acc.signature_id else 0
        self.sig.setCurrentIndex(max(i, 0))

    def _accept(self):
        if self.account.currentData() is None:
            QMessageBox.warning(self, tr("Отправка"), tr("Сначала добавьте почтовый ящик."))
            return
        if not (self.to.addresses_text() or self.cc.addresses_text()):
            QMessageBox.warning(self, tr("Отправка"), tr("Укажите получателя."))
            self.to.setFocus()
            return
        self.accept()

    def values(self) -> dict:
        sig = self.db.signature(self.sig.currentData()) if self.sig.currentData() is not None else None
        return dict(account_id=self.account.currentData(), to=self.to.addresses_text(), cc=self.cc.addresses_text(),
                    intro=self.text.toPlainText(), signature_html=sig.html if sig else "",
                    signature_id=self.sig.currentData())
