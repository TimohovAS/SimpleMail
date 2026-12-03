"""Gmail: письмо во «Входящих» и в метках — в поиске по ящику и по всем ящикам показывается один раз."""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from mailclient.db import Account, Message
from test_gmail_seen_copies import GmailSeenCopiesCase


class TestGmailCopiesInSearch(GmailSeenCopiesCase):
    def ids(self, **kwargs):
        return [row["id"] for row in self.db.search_messages(**kwargs)]

    def found(self, **kwargs):
        """Найденные копии письма «Заказ» (без другого письма ящика)."""
        return [mid for mid in self.ids(**kwargs) if mid != self.other]

    def test_all_accounts_list_shows_inbox_copy_once(self):
        second_label = self.add("label:IT", "IT", 3)
        ids = self.ids()
        self.assertIn(self.inbox, ids)
        self.assertNotIn(self.label, ids)
        self.assertNotIn(second_label, ids)
        self.assertIn(self.other, ids)
        self.assertEqual(sorted(self.ids(account_id=self.acc.id)), sorted([self.inbox, self.other]))

    def test_search_text_shows_one_copy(self):
        self.assertEqual(self.found(query="Заказ"), [self.inbox])

    def test_label_copy_shown_when_only_it_matches_filters(self):
        self.db.conn().execute("UPDATE messages SET seen=1 WHERE id=?", (self.inbox,))
        self.db.conn().commit()
        self.assertEqual(self.found(query="Заказ", unread=True), [self.label])

    def test_label_copy_shown_without_inbox_copy(self):
        self.db.conn().execute("DELETE FROM messages WHERE id=?", (self.inbox,))
        self.db.conn().commit()
        self.assertEqual(self.found(query="Заказ"), [self.label])

    def test_trash_copy_is_last_choice(self):
        trash = self.add("trash", "[Gmail]/Trash", 9)
        self.db.conn().execute("DELETE FROM messages WHERE id=?", (self.inbox,))
        self.db.conn().commit()
        self.assertEqual(self.found(query="Заказ"), [self.label])
        self.assertNotIn(trash, self.ids())

    def test_folder_list_is_not_grouped(self):
        self.assertEqual(self.ids(account_id=self.acc.id, view="label:Покупки"), [self.label])
        self.assertEqual(sorted(self.ids(account_id=self.acc.id, view="inbox")), sorted([self.inbox, self.other]))

    def test_different_size_is_a_different_message(self):
        changed = self.raw + b"\r\nP.S."
        edited = self.add("label:IT", "IT", 4, raw=changed)
        self.assertIn(edited, self.found(query="Заказ"))

    def test_same_message_in_two_accounts_is_shown_twice(self):
        other = self.db.account(self.db.save_account(Account(
            name="G2", email="me2@gmail.com", username="me2@gmail.com", imap_host="imap.gmail.com", smtp_host="s")))
        copy = self.db.add_message(Message(
            account_id=other.id, folder="inbox", server_folder="INBOX", uid=1, uidvalidity=1,
            message_id=self.message(self.inbox).message_id, subject="Заказ", sender="shop@example.com",
            raw=self.raw, size=len(self.raw)))
        self.assertEqual(sorted(self.found(query="Заказ")), sorted([self.inbox, copy]))

    def test_drafts_are_never_grouped(self):
        draft = self.add("drafts", None, None)
        self.assertIn(draft, self.found(query="Заказ"))


class TestOtherServersNotGrouped(GmailSeenCopiesCase):
    host = "mail.example.com"

    def test_copies_on_other_servers_stay_separate(self):
        ids = [row["id"] for row in self.db.search_messages()]
        self.assertEqual(sorted(ids), sorted([self.inbox, self.label, self.other]))


if __name__ == "__main__":
    unittest.main()
