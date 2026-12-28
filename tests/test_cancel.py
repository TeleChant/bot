import tempfile
import unittest
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

import bot
import telegram_api

API = "https://telegram.test/api"
GROUP, OTHER, TOPIC = -101, -102, 33
ALICE, BOB, ADMIN = 7, 8, 9


class CancelTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        workflow = Path(bot.__file__).with_name("examples") / "text-to-image-hires.json"
        stack.enter_context(patch.object(bot, "ROOMS_FILE", root / "rooms.json"))
        stack.enter_context(patch.object(bot, "WORKFLOW", workflow))
        stack.enter_context(patch.object(bot, "TAG_WORKFLOW", None))
        self.admins, self.calls = {(GROUP, ADMIN), (OTHER, BOB)}, []
        self.next_id = 100
        requests = stack.enter_context(
            patch.object(bot, "request_json", side_effect=self.request)
        )
        stack.enter_context(patch.object(telegram_api, "_request_json", requests))
        self.groups, self.futures = {}, []
        for chat in (GROUP, OTHER):
            renderer = Mock()
            renderer.submit.side_effect = lambda *_: self.futures.append(Future()) or (
                self.futures[-1]
            )
            group = bot.Bot(API, chat, bot.IdleTimer(5), renderer, SimpleQueue())
            group.initialized = True
            group.rooms = {bot.SETTINGS: {"thread": 17}}
            self.groups[chat] = group

    def request(self, url, fields=None, **kwargs):
        method = url.rpartition("/")[2]
        if method == "getChatMember":
            admin = (fields["chat_id"], fields["user_id"]) in self.admins
            return {"result": {"status": "administrator" if admin else "member"}}
        self.calls.append((method, fields))
        self.next_id += 1
        return {"result": {"message_id": self.next_id}}

    def submit(self, *, chat=GROUP, **sender):
        """Send a prompt and return its future and progress."""
        bot.handle_update(
            {
                "message": {
                    "message_id": 5,
                    "message_thread_id": TOPIC,
                    "chat": {"id": chat, "type": "supergroup", "is_forum": True},
                    "text": "a cat",
                    **sender,
                }
            },
            self.groups,
            None,
            API,
            "TestBot",
            42,
        )
        return self.groups[chat].running[max(self.groups[chat].running)]

    def press(self, progress, user, *, chat=GROUP):
        """Press Cancel and return the text shown to that person."""
        self.calls.clear()
        bot.handle_update(
            {
                "callback_query": {
                    "id": "tap",
                    "from": {"id": user},
                    "data": "cancel:",
                    "message": {
                        "message_id": progress.message_id,
                        "message_thread_id": TOPIC,
                        "chat": {"id": chat, "type": "supergroup", "is_forum": True},
                        "reply_markup": progress.keyboard(),
                    },
                }
            },
            self.groups,
            None,
            API,
            "TestBot",
            42,
        )
        answers = [fields for name, fields in self.calls if name.startswith("answer")]
        self.assertEqual(len(answers), 1)
        return answers[0].get("text")

    def test_only_the_submitter_and_current_group_admins_can_cancel(self):
        denied = self.groups[GROUP].tr("cancel_denied")
        for user, allowed in ((ALICE, True), (ADMIN, True), (BOB, False)):
            for running in (False, True):
                with self.subTest(user=user, running=running):
                    future, progress = self.submit(**{"from": {"id": ALICE}})
                    if running:
                        future.set_running_or_notify_cancel()
                    self.assertEqual(
                        self.press(progress, user), None if allowed else denied
                    )
                    self.assertEqual(
                        progress.cancelled if running else future.cancelled(), allowed
                    )
                    edits = [name for name, _ in self.calls if name.startswith("edit")]
                    self.assertEqual(bool(edits), allowed and not running)
        future, progress = self.submit(**{"from": {"id": ALICE}})
        self.admins.remove((GROUP, ADMIN))
        self.assertEqual(self.press(progress, ADMIN), denied)
        self.admins.add((GROUP, ADMIN))
        self.assertIsNone(self.press(progress, ADMIN))
        self.assertTrue(future.cancelled())

    def test_unknown_submitters_leave_cancelling_to_admins(self):
        for sender in (
            {},
            {"from": {"id": ALICE, "is_bot": True}, "sender_chat": {"id": GROUP}},
            {"from": {"id": ALICE}, "sender_chat": {"id": -500}},
        ):
            with self.subTest(sender=sender):
                future, progress = self.submit(**sender)
                self.assertIsNotNone(self.press(progress, ALICE))
                self.assertFalse(future.cancelled())
                self.assertIsNone(self.press(progress, ADMIN))
                self.assertTrue(future.cancelled())

    def test_groups_keep_their_own_permissions_and_jobs(self):
        first, progress = self.submit(**{"from": {"id": ALICE}})
        second, other = self.submit(chat=OTHER, **{"from": {"id": ADMIN}})
        self.assertIsNotNone(self.press(progress, BOB))
        self.assertIsNone(self.press(other, BOB, chat=OTHER))
        self.assertFalse(first.cancelled())
        self.assertTrue(second.cancelled())

    def test_finished_jobs_and_repeated_presses_only_close_the_message(self):
        future, progress = self.submit(**{"from": {"id": ALICE}})
        self.press(progress, ALICE)
        for user in (ALICE, BOB):
            self.assertIsNone(self.press(progress, user))
            self.assertEqual(
                self.calls[-1][1]["text"], self.groups[GROUP].tr("finished")
            )
        self.groups[GROUP].running.clear()
        self.assertIsNone(self.press(progress, BOB))
        self.assertTrue(future.cancelled())


if __name__ == "__main__":
    unittest.main()
