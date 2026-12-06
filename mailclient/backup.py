"""Полные резервные копии SQLite и папок ящиков с проверяемым восстановлением."""
from __future__ import annotations

import json
import hashlib
import logging
import os
import shutil
import sqlite3
import stat
import tempfile
import uuid
import zipfile
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path, PurePosixPath

from .dot_queue import clear_all as clear_dot_access
from .errors import MailValueError
from .i18n import tr

log = logging.getLogger(__name__)
MAX_ARCHIVE_ENTRIES = 200_000
MAX_EXTRACTED_BYTES = 100 * 1024**3
DISK_RESERVE_BYTES = 256 * 1024**2
WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL"} | {f"{prefix}{i}" for prefix in ("COM", "LPT") for i in range(1, 10)}


def create_backup(db, destination, progress=lambda text: None):
    from .oauth import cache_root
    oauth_cache = cache_root().resolve()
    destination = Path(destination).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination == Path(db.path).resolve():
        raise MailValueError(tr("Резервная копия не может заменить рабочую базу."))
    accounts = db.accounts()
    with tempfile.TemporaryDirectory() as temp:
        snapshot = Path(temp) / "mail.db"
        # Ящики блокируются только на снимок базы (секунды), а не на всю архивацию файлов:
        # проверка почты и отправка во время резервного копирования продолжают работать.
        with ExitStack() as locks:
            for account in sorted(accounts, key=lambda item: item.id):
                locks.enter_context(db.account_lock(account.id))
            with closing(sqlite3.connect(snapshot)) as target:
                db.conn().backup(target)
                # Пароли, сохранённые без хранилища Windows, в резервную копию не попадают.
                target.execute("PRAGMA secure_delete = ON")  # стереть и сами байты, не только запись
                with target:
                    target.execute("DELETE FROM settings WHERE key LIKE 'pw:%' OR key LIKE 'pw_source:%'")
                    clear_dot_access(target)
        manifest = {"format": 1, "accounts": [account.id for account in accounts], "raw_paths": {}}
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".simplemail-backup-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
        try:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
                stored = {}
                excluded = {destination, temporary.resolve(), Path(db.path).resolve(),
                            Path(db.path + "-wal").resolve(), Path(db.path + "-shm").resolve()}
                for account in accounts:
                    root = Path(account.storage_dir).resolve() if account.storage_dir else None
                    if not root or not root.is_dir():
                        continue
                    progress(tr("Резервное копирование: {0}", account.email))
                    for file in root.rglob("*"):
                        if file.is_file() and file.resolve() not in excluded and not file.resolve().is_relative_to(oauth_cache):
                            name = f"accounts/{account.id}/" + file.relative_to(root).as_posix()
                            try:
                                archive.write(file, name)
                            except FileNotFoundError:
                                continue  # удалён во время копирования
                            stored[file.resolve()] = name
                with closing(sqlite3.connect(snapshot)) as copied:
                    copied.row_factory = sqlite3.Row
                    copied.execute("PRAGMA foreign_keys = ON")
                    for row in copied.execute("SELECT id,raw,raw_path FROM messages WHERE raw_path IS NOT NULL").fetchall():
                        path = Path(row["raw_path"]).resolve()
                        name = stored.get(path)
                        if name is None and not path.is_file():
                            if row["raw"]:
                                continue
                            # Файл исчез после снимка: письмо удалили или перенесли в другую папку.
                            current = db.conn().execute("SELECT raw_path FROM messages WHERE id=?", (row["id"],)).fetchone()
                            moved = Path(current["raw_path"]).resolve() if current and current["raw_path"] else None
                            if moved and moved.is_file():
                                path = moved
                            elif current is None:
                                with copied:
                                    copied.execute("DELETE FROM messages WHERE id=?", (row["id"],))
                                continue
                            else:
                                raise FileNotFoundError(tr("Нет исходного файла письма: {0}", str(path)))
                            name = stored.get(path)
                        if name is None:
                            name = f"messages/{row['id']}.eml"
                            archive.write(path, name)
                            stored[path] = name
                        manifest["raw_paths"][str(row["id"])] = name
                archive.write(snapshot, "mail.db")
                archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    return str(destination)


def _extract_archive(archive_path, stage):
    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()
        expected_size = sum(item.file_size for item in entries)
        if len(entries) > MAX_ARCHIVE_ENTRIES or expected_size > MAX_EXTRACTED_BYTES:
            raise MailValueError(tr("Резервная копия превышает лимит распаковки"))
        if expected_size + DISK_RESERVE_BYTES > shutil.disk_usage(stage).free:
            raise MailValueError(tr("Недостаточно свободного места для восстановления"))
        names = set()
        targets = []
        for item in entries:
            path = PurePosixPath(item.filename)
            normalized = str(path).casefold()
            if (path.is_absolute() or ".." in path.parts or "\\" in item.filename or
                    any(":" in part or part != part.rstrip(" .") or
                        part.split(".")[0].upper() in WINDOWS_DEVICES
                        for part in path.parts) or normalized in names or item.flag_bits & 1 or
                    stat.S_ISLNK(item.external_attr >> 16)):
                raise MailValueError(tr("Небезопасный путь в резервной копии: {0}", item.filename))
            names.add(normalized)
            target = stage.joinpath(*path.parts)
            if not target.resolve().is_relative_to(stage.resolve()):
                raise MailValueError(tr("Некорректная резервная копия"))
            targets.append((item, target))
        extracted = 0
        for item, target in targets:
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as source, target.open("wb") as output:
                    file_bytes = 0
                    while chunk := source.read(1024 * 1024):
                        file_bytes += len(chunk)
                        extracted += len(chunk)
                        if extracted > MAX_EXTRACTED_BYTES or file_bytes > item.file_size:
                            raise MailValueError(tr("Резервная копия превышает лимит распаковки"))
                        output.write(chunk)
    if not (stage / "manifest.json").is_file():
        raise MailValueError(tr("Некорректная резервная копия"))
    manifest = json.loads((stage / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format") != 1 or not isinstance(manifest.get("raw_paths"), dict):
        raise MailValueError(tr("Некорректная резервная копия"))
    return manifest


def prepare_restore(db, archive_path, progress=lambda text: None):
    """Подготовить восстановление, не заменяя открытую базу приложения."""
    data_dir = Path(db.path).resolve().parent
    stage = data_dir / "restored" / uuid.uuid4().hex
    stage.mkdir(parents=True)
    try:
        manifest = _extract_archive(archive_path, stage)
        database = stage / "mail.db"
        if not database.is_file():
            raise MailValueError(tr("Некорректная резервная копия"))
        with closing(sqlite3.connect(database)) as restored:
            if restored.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise MailValueError(tr("Резервная база не прошла проверку целостности"))
            accounts = [row[0] for row in restored.execute("SELECT id FROM accounts")]
            if set(accounts) != set(manifest["accounts"]):
                raise MailValueError(tr("Некорректная резервная копия"))
            original_dirs = {str(aid): folder for aid, folder in
                             restored.execute("SELECT id, storage_dir FROM accounts").fetchall() if folder}
            with restored:
                clear_dot_access(restored)
                for aid in accounts:
                    root = stage / "accounts" / str(aid)
                    root.mkdir(parents=True, exist_ok=True)
                    restored.execute("UPDATE accounts SET storage_dir=? WHERE id=?", (str(root), aid))
                for mid, name in manifest["raw_paths"].items():
                    target = (stage / name).resolve()
                    if not target.is_relative_to(stage) or not target.is_file():
                        raise MailValueError(tr("Некорректная резервная копия"))
                    restored.execute("UPDATE messages SET raw_path=? WHERE id=?", (str(target), int(mid)))
                for mid, raw, raw_path in restored.execute("SELECT id,raw,raw_path FROM messages WHERE raw_path IS NOT NULL").fetchall():
                    if str(mid) not in manifest["raw_paths"]:
                        if not raw:
                            raise MailValueError(tr("Некорректная резервная копия"))
                        restored.execute("UPDATE messages SET raw_path=NULL WHERE id=?", (mid,))
                # Пароли не входят в копию: переносим текущие для тех же ящиков.
                for aid in accounts:
                    current = db.get_setting(f"pw:{aid}", "") or ""
                    local = db.account(aid)
                    identity = restored.execute("SELECT email,username,imap_host,smtp_host FROM accounts WHERE id=?", (aid,)).fetchone()
                    source = db.get_setting(f"pw_source:{aid}")
                    if (current or source == "database") and local and tuple(identity) == (local.email, local.username, local.imap_host, local.smtp_host):
                        restored.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (f"pw:{aid}", current))
                        if source:
                            restored.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (f"pw_source:{aid}", source))
                restored.execute("UPDATE messages SET delivery_state='uncertain',delivery_error=? WHERE folder='outbox'",
                                 (tr("Письмо восстановлено из резервной копии. Проверьте доставку перед повторной отправкой."),))
        safety = data_dir / f"before-restore-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}.smbak"
        create_backup(db, safety, progress)
        (stage / "ready.json").write_text(json.dumps({"safety_backup": str(safety), "storage_dirs": original_dirs},
                                                     ensure_ascii=False), encoding="utf-8")
        return str(stage)
    except Exception:
        # Удаляется только новая временная папка, созданная этим вызовом.
        if stage.resolve().is_relative_to((data_dir / "restored").resolve()):
            shutil.rmtree(stage)
        raise


def install_restore(stage, data_dir):
    """Установить подготовленную базу после завершения прежнего процесса."""
    stage, data_dir = Path(stage).resolve(), Path(data_dir).resolve()
    if not stage.is_relative_to(data_dir / "restored"):
        raise MailValueError(tr("Некорректная папка восстановления"))
    marker = json.loads((stage / "ready.json").read_text(encoding="utf-8"))
    if not Path(marker["safety_backup"]).is_file():
        raise MailValueError(tr("Нет страховочной резервной копии"))
    with closing(sqlite3.connect((stage / "mail.db").as_uri() + "?mode=ro", uri=True)) as prepared:
        if prepared.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise MailValueError(tr("Резервная база не прошла проверку целостности"))
    database = data_dir / "mail.db"
    if database.exists():
        with closing(sqlite3.connect(database, timeout=3)) as current:
            busy, _, _ = current.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy:
                raise RuntimeError(tr("Рабочая база ещё используется приложением"))
    _return_files_to_storage(stage, marker.get("storage_dirs") or {})
    for suffix in ("-wal", "-shm"):
        Path(str(database) + suffix).unlink(missing_ok=True)
    os.replace(stage / "mail.db", database)
    (stage / "ready.json").unlink()


def _return_files_to_storage(stage: Path, storage_dirs: dict) -> None:
    """Вернуть письма ящиков в их прежние папки (например, Документы\\SimpleMail\\<адрес>),
    а не оставлять в служебной папке восстановления. Если папка недоступна — письма
    остаются в папке восстановления, база указывает туда."""
    with closing(sqlite3.connect(stage / "mail.db")) as restored:
        for aid, folder in storage_dirs.items():
            source = stage / "accounts" / str(aid)
            if not folder or not source.is_dir():
                continue
            target = Path(folder)
            try:
                for file in source.rglob("*"):
                    if not file.is_file():
                        continue
                    destination = target / file.relative_to(source)
                    if destination.is_file() and destination.stat().st_size == file.stat().st_size:
                        with destination.open("rb") as old, file.open("rb") as saved:
                            if hashlib.file_digest(old, "sha256").digest() == hashlib.file_digest(saved, "sha256").digest():
                                continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(file, destination)
            except OSError:
                log.warning("Не удалось вернуть письма ящика %s в %s", aid, folder, exc_info=True)
                continue
            with restored:
                restored.execute("UPDATE accounts SET storage_dir=? WHERE id=?", (str(target), int(aid)))
                for mid, raw_path in restored.execute(
                        "SELECT id, raw_path FROM messages WHERE account_id=? AND raw_path IS NOT NULL", (int(aid),)).fetchall():
                    path = Path(raw_path)
                    if path.is_relative_to(source):
                        restored.execute("UPDATE messages SET raw_path=? WHERE id=?",
                                         (str(target / path.relative_to(source)), mid))
            shutil.rmtree(source, ignore_errors=True)
