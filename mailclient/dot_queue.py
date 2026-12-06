"""Opt-in, local-only inbox queue. Stores references, never a second copy of mail."""
from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path
import json
import re
import sqlite3
import time

OPT_IN = "dot_access:"
PENDING = "dot_pending:"

# Fail closed for common sign-in, reset and verification messages. Mail bodies
# are never exported by this tool, regardless of the result of this filter.
_AUTH_MAIL = re.compile(
    r"\b(?:otp|2fa|mfa|passcode)\b|one[ -]time|verification|verify your|"
    r"security code|(?:login|log[ -]?in|sign[ -]?in|access|confirmation) code|"
    r"password reset|reset (?:your )?password|magic link|"
    r"код\s+(?:входа|подтверждения|доступа|проверки|безопасности|авторизации)|"
    r"(?:одноразов|верификацион|проверочн)\w*\s+(?:код|пароль)|"
    r"kod\s+za\s+(?:prijavu|potvrdu|verifikaciju)|verifikacioni kod|jednokratn\w*\s+kod|"
    r"код\s+за\s+(?:пријаву|потврду|верификацију)|верификациони код",
    re.IGNORECASE,
)
_CODE_IN_SUBJECT = re.compile(r"(?<!\w)\d(?:[ -]?\d){3,7}(?!\w)")


def enabled(db, account_id: int) -> bool:
    value = db.get_setting(f"{OPT_IN}{account_id}", "")
    return bool(value and value.isdecimal())


def clear_account(c: sqlite3.Connection, account_id: int) -> None:
    c.execute("DELETE FROM settings WHERE key=? OR key GLOB ?",
              (f"{OPT_IN}{account_id}", f"{PENDING}{account_id}:*"))


def clear_all(c: sqlite3.Connection) -> None:
    c.execute("DELETE FROM settings WHERE key GLOB ? OR key GLOB ?", (OPT_IN + "*", PENDING + "*"))


def set_enabled(db, account_id: int, allow: bool, *, now: int | None = None) -> None:
    with db.account_lock(account_id), db.conn() as c:
        save_access(c, account_id, allow, now=now)


def save_access(c: sqlite3.Connection, account_id: int, allow: bool, *, now: int | None = None) -> None:
    if not allow:
        clear_account(c, account_id)
        return
    # An unchanged checkbox must not reset the date or drop pending mail.
    c.execute("INSERT OR IGNORE INTO settings(key,value) "
              "SELECT ?,? FROM accounts WHERE id=? AND enabled=1",
              (f"{OPT_IN}{account_id}", str(int(time.time()) if now is None else now), account_id))


def note_arrival(c: sqlite3.Connection, account_id: int, message_id: int, received_at: int) -> None:
    """In the same transaction as insertion of a newly synced INBOX message."""
    c.execute("INSERT OR IGNORE INTO settings(key,value) SELECT ?,? "
              "FROM settings JOIN accounts ON accounts.id=? "
              "WHERE settings.key=? AND accounts.enabled=1 "
              "AND value!='' AND value NOT GLOB '*[^0-9]*' AND CAST(value AS INTEGER)<?",
              (f"{PENDING}{account_id}:{message_id}", str(received_at),
               account_id, f"{OPT_IN}{account_id}", received_at))


def list_pending(database: Path, *, after_id: int = 0, limit: int = 100) -> list[dict]:
    """Read-only projection. after_id is for paging within a scan, not across scans."""
    if after_id < 0 or not 1 <= limit <= 500:
        raise ValueError("invalid page bounds")
    uri = database.resolve(strict=True).as_uri() + "?mode=ro"
    result = []
    with closing(sqlite3.connect(uri, uri=True)) as c:
        c.row_factory = sqlite3.Row
        # SQL never selects credentials, recipient lists, MIME data or attachment paths.
        # The body is consulted locally only to suppress authentication messages.
        rows = c.execute(
            "SELECT m.id, m.account_id, a.email, m.sender, m.subject, "
            "CAST(q.value AS INTEGER) AS received_at, m.body_text "
            "FROM messages m JOIN accounts a ON a.id=m.account_id "
            "JOIN settings q ON q.key=?||m.account_id||':'||m.id "
            "JOIN settings opt ON opt.key=?||m.account_id "
            "WHERE m.id>? AND a.enabled=1 AND m.folder='inbox' AND m.is_spam=0 "
            "AND m.body_downloaded=1 AND upper(m.server_folder)='INBOX' "
            "AND CAST(q.value AS INTEGER)>CAST(opt.value AS INTEGER) ORDER BY m.id",
            (PENDING, OPT_IN, after_id))
        for row in rows:
            subject = row["subject"] or ""
            if _AUTH_MAIL.search("\n".join((row["sender"] or "", subject, row["body_text"] or ""))):
                continue
            result.append({**{key: row[key] for key in ("id", "account_id", "email", "sender", "received_at")},
                           "subject": _CODE_IN_SUBJECT.sub("[…]", subject)[:300]})
            if len(result) == limit:
                break
    return result


def main(argv=None) -> int:
    import sys
    parser = argparse.ArgumentParser(description="List opted-in SimpleMail inbox notices as JSON (read-only).")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args(argv)
    try:
        rows = list_pending(args.database, after_id=args.after_id, limit=args.limit)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(2, f"SimpleMail Dot queue unavailable: {error}\n")
    # ASCII JSON keeps PowerShell/Windows redirection independent of the code page.
    sys.stdout.write(json.dumps({"schema_version": 1, "messages": rows}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
