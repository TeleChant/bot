"""Exercise the owner Channel picker and private menu with fake Telegram."""

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app.chat import updates
from app.chat.channel_access import CHANNEL_RIGHTS, ChannelAccess
from app.chat.channel_selector import ChannelSelector, notification_button
from app.comfy import state
from app.messaging.private_menu import PrivateMenu
from app.translations import CATALOGS, translate
from tests.test_channel_access import BOT, CHANNEL, OTHER, OWNER, FakeTelegram, user
from tests.test_jobs_topic import A, ForumSession
from tests.test_private_menu import FakeTelegram as PrivateTelegram
from tests.test_saved_jobs import wait_for
from tests.workflows import filled_example

PEER = OWNER + 1
API = "https://telegram.test"


class ChannelSelectorTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.private = PrivateTelegram()
        self.authority = FakeTelegram()
        self.menu = PrivateMenu(API, self.private)
        owner = lambda actor: actor == OWNER
        self.access = ChannelAccess(self.root, BOT, self.authority.request, owner)
        self.executor = ThreadPoolExecutor(1)
        self.addCleanup(self.executor.shutdown)
        self.selector = ChannelSelector(
            self.menu, self.access, owner, self.executor.submit
        )

    def show_entry(self, language="en"):
        entry = self.selector.entry_button(OWNER, language)
        self.menu.show(OWNER, "owner settings", {"inline_keyboard": [[entry]]})
        return entry["callback_data"]

    def chat(self, *, actor=OWNER, chat=OWNER, kind="private"):
        return {"from": user(actor), "chat": {"id": chat, "type": kind}}

    def query(self, data, *, actor=OWNER, chat=OWNER, kind="private", number=None):
        return {
            "id": "synthetic-callback",
            "data": data,
            "from": user(actor),
            "message": {
                "chat": {"id": chat, "type": kind},
                "message_id": self.menu.current[OWNER] if number is None else number,
            },
        }

    def press(self, data, language="en"):
        return self.selector.handle_callback(self.query(data), language)

    def current(self):
        return self.private.messages[OWNER][self.menu.current[OWNER]]

    def buttons(self):
        return [
            row[0]["callback_data"]
            for row in self.current()["reply_markup"]["inline_keyboard"]
        ]

    def picker(self, language="en"):
        entry = self.show_entry(language)
        self.press(entry, language)
        self.assertEqual(
            self.current()["text"], translate(language, "channel_setup_confirm")
        )
        confirm, _ = self.buttons()
        self.press(confirm, language)
        keyboard_id = self.selector.flow.keyboard_id
        keyboard = self.private.messages[OWNER][keyboard_id]
        return keyboard["reply_markup"]["keyboard"][0][0]["request_chat"]

    def shared(self, request, channel=CHANNEL, **route):
        message = self.private.add(OWNER, "")
        return {
            **self.chat(**route),
            "message_id": message["message_id"],
            "chat_shared": {"chat_id": channel, "request_id": request},
        }

    def complete(self):
        wait_for(lambda: self.selector.job[1].done())
        return self.selector.tick()

    def test_registered_owner_confirms_in_place_and_can_select_a_private_channel(self):
        entry = self.show_entry("ja")
        original = self.menu.current[OWNER]
        self.assertIsNone(self.selector.entry_button(PEER, "ja"))
        self.assertFalse(self.selector.open(self.chat(actor=PEER, chat=PEER), "ja"))
        self.assertFalse(self.selector.open(self.chat(kind="supergroup"), "ja"))
        for route in (
            {"actor": PEER, "chat": PEER},
            {"actor": OWNER, "chat": PEER},
            {"actor": OWNER, "kind": "supergroup"},
        ):
            self.assertTrue(
                self.selector.handle_callback(self.query(entry, **route), "ja")
            )
            self.assertEqual(self.current()["text"], "owner settings")
        self.press(entry, "ja")
        self.assertEqual(self.menu.current[OWNER], original)
        self.assertEqual(
            self.current()["text"], translate("ja", "channel_setup_confirm")
        )
        self.assertEqual(self.authority.calls, [])
        confirm, _ = self.buttons()
        self.press(confirm, "ja")
        picker_id = self.selector.flow.keyboard_id
        picker = self.private.messages[OWNER][picker_id]
        request = picker["reply_markup"]["keyboard"][0][0]["request_chat"]
        self.assertTrue(request["chat_is_channel"])
        self.assertFalse(request["chat_has_username"])
        self.assertTrue(
            all(request["bot_administrator_rights"][right] for right in CHANNEL_RIGHTS)
        )
        self.assertEqual(picker["text"], translate("ja", "channel_setup_picker"))
        self.assertEqual(self.authority.calls, [])
        self.press(confirm, "ja")
        self.assertEqual(self.selector.flow.keyboard_id, picker_id)

        for incorrect in (
            self.shared(request["request_id"] - 1),
            self.shared(request["request_id"], chat=PEER),
            self.shared(request["request_id"], actor=PEER, chat=PEER),
            self.shared(request["request_id"], kind="supergroup"),
        ):
            self.assertFalse(self.selector.handle_shared(incorrect))
            self.assertIn(picker_id, self.private.messages[OWNER])
        selected = self.shared(request["request_id"])
        self.assertTrue(self.selector.handle_shared(selected))
        self.assertFalse(self.selector.handle_shared(selected))
        self.assertNotIn(picker_id, self.private.messages[OWNER])
        self.assertNotIn(selected["message_id"], self.private.messages[OWNER])
        self.assertNotIn(OWNER, self.menu.keyboards)
        binding = self.complete()
        self.assertEqual(binding.destination.chat_id, CHANNEL)
        self.assertEqual(binding.destination.language, "ja")
        self.assertEqual(self.current()["text"], translate("ja", "channel_setup_saved"))

    def test_failed_channel_and_cancel_keep_prior_and_ignore_stale_routes(self):
        prior = self.access.bind(OWNER, CHANNEL)
        stale_entry = self.show_entry()
        self.menu.show(OWNER, "newer owner view", message_id=self.menu.current[OWNER])
        self.press(stale_entry)
        self.assertEqual(self.current()["text"], "newer owner view")
        request = self.picker()
        (old_cancel,) = self.buttons()
        self.press(old_cancel)
        self.assertEqual(
            self.current()["text"], translate("en", "channel_setup_cancelled")
        )
        self.assertNotIn(OWNER, self.menu.keyboards)
        self.assertFalse(
            self.selector.handle_shared(self.shared(request["request_id"]))
        )
        newer = self.picker()
        self.press(old_cancel)
        self.assertNotEqual(request["request_id"], newer["request_id"])
        self.assertFalse(
            self.selector.handle_shared(self.shared(request["request_id"]))
        )
        self.assertFalse(self.selector.handle_shared(self.shared(51952)))
        self.authority.chats[OTHER]["username"] = "public_fixture"
        self.assertTrue(
            self.selector.handle_shared(self.shared(newer["request_id"], OTHER))
        )
        self.assertIsNone(self.complete())
        self.assertIs(self.access.binding, prior)
        self.assertEqual(
            self.current()["text"], translate("en", "channel_setup_failed")
        )

        request = self.picker()
        stale = self.shared(request["request_id"])
        self.menu.show_keyboard(
            OWNER, "unrelated group picker", {"keyboard": []}, "closed"
        )
        self.assertFalse(self.selector.handle_shared(stale))
        self.press(self.buttons()[0])
        self.assertEqual(self.menu.keyboards[OWNER], "closed")

    def test_slow_setup_cannot_overwrite_newer_picker_or_delay_delivery(self):
        slow, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        session = ForumSession(self.root)
        session.settings(A)
        ordinary = session.send_prompt(A, 11, "ordinary fixture")
        template = filled_example(self.root)

        def hold(method, fields):
            if method == "getChat" and fields == {"chat_id": CHANNEL}:
                slow.set()
                if not release.wait(10):
                    raise TimeoutError

        def steps():
            request = self.picker()
            self.assertTrue(
                self.selector.handle_shared(self.shared(request["request_id"]))
            )
            self.assertTrue(slow.wait(5))
            old_view = self.menu.current[OWNER]
            self.assertTrue(self.selector.open(self.chat(), "zh-Hant"))
            self.assertEqual(self.menu.current[OWNER], old_view)
            self.press(self.buttons()[0], "zh-Hant")
            new_picker_id = self.selector.flow.keyboard_id
            revision = self.menu.revisions[OWNER]
            yield [ordinary]
            wait_for(lambda: len(session.receipts) == 1)
            self.assertFalse(release.is_set())
            release.set()
            self.assertEqual(self.complete().destination.chat_id, CHANNEL)
            self.assertEqual(self.menu.revisions[OWNER], revision)
            self.assertIn(new_picker_id, self.private.messages[OWNER])
            self.assertEqual(
                self.current()["text"],
                translate("zh-Hant", "channel_setup_picker_open"),
            )
            self.assertFalse(
                self.selector.handle_shared(self.shared(request["request_id"]))
            )

        script = steps()
        session.on_poll = lambda fields: next(script, None) or session.finish(fields)
        self.authority.before = hold
        with (
            patch.object(state, "WORKFLOW", template),
            patch.object(state, "TAG_WORKFLOW", self.root / "absent-tagger.json"),
        ):
            session.poll(dispatch=updates.handle_update)

    def test_all_locales_have_confirmation_picker_and_outcome_labels(self):
        keys = (
            "entry",
            "confirm",
            "continue",
            "choose",
            "picker",
            "picker_open",
            "keyboard_closed",
            "checking",
            "saved",
            "failed",
            "cancelled",
            "busy",
        )
        for language, catalog in CATALOGS.items():
            for key in keys:
                self.assertIn(f"channel_setup_{key}", catalog)
            self.assertEqual(
                notification_button("fixture_bot", language)["url"],
                "https://t.me/fixture_bot?start=channel-setup",
            )
