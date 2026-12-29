import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

from tests import guard  # Install the network guard before importing bot.

import bot
from translations import translate

API = "https://telegram.test/api"
ALICE, BOB = 7, 8
GROUP = -101


class FakeTelegram:
    def __init__(self):
        self.messages = defaultdict(dict)
        self.last_id = defaultdict(int)
        self.admins = {ALICE, BOB}
        self.failed_edit = None

    def add(self, chat_id, text, **fields):
        self.last_id[chat_id] += 1
        message_id = self.last_id[chat_id]
        message = {"message_id": message_id, "text": text, **fields}
        self.messages[chat_id][message_id] = message
        return message

    def __call__(self, api, method, fields, **kwargs):
        if method == "answerCallbackQuery":
            return {"result": True}
        if method == "getChatMember":
            status = "administrator" if fields["user_id"] in self.admins else "member"
            return {"result": {"status": status}}
        if method == "getChat":
            return {"result": {"title": "Room"}}
        chat_id = fields["chat_id"]
        if method == "sendMessage":
            return {
                "result": self.add(
                    chat_id, fields["text"], reply_markup=fields.get("reply_markup", {})
                )
            }
        messages = self.messages[chat_id]
        message_id = fields["message_id"]
        if method == "deleteMessage":
            del messages[message_id]
            return {"result": True}
        if method == "editMessageText":
            if self.failed_edit == (chat_id, message_id):
                self.failed_edit = None
                raise OSError("Menu edit failed")
            messages[message_id]["text"] = fields["text"]
        elif method != "editMessageReplyMarkup":
            raise AssertionError(method)
        messages[message_id]["reply_markup"] = fields["reply_markup"]
        return {"result": messages[message_id]}


class PrivateMenuTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.telegram = FakeTelegram()
        for patcher in (
            patch.object(bot, "telegram_request", self.telegram),
            patch.object(bot, "ROOMS_FILE", root / "rooms.json"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.group = bot.Bot(API, GROUP, None, None, None)
        self.group.initialized = True
        self.shared = bot.SharedPrompts(root / "shared.local.json")
        self.settings = self.new_settings()

    def new_settings(self):
        return bot.PrivatePromptSettings(
            API, {GROUP: self.group}, self.shared, lambda user: user == ALICE
        )

    def say(self, text, user=ALICE, *, reply=None):
        fields = {"chat": {"id": user, "type": "private"}, "from": {"id": user}}
        if reply is not None:
            fields["reply_to_message"] = {"message_id": reply}
        message = self.telegram.add(user, text, **fields)
        self.assertTrue(self.settings.handle_update({"message": message}))
        return message["message_id"]

    def tap(self, menu, data, user=ALICE):
        message = self.telegram.messages[user][menu]
        data = "force:" + data
        keyboard = message["reply_markup"]["inline_keyboard"]
        self.assertIn(
            data, [button["callback_data"] for row in keyboard for button in row]
        )
        query = {
            "id": "tap",
            "from": {"id": user},
            "message": {**message, "chat": {"id": user, "type": "private"}},
            "data": data,
        }
        self.assertTrue(self.settings.handle_update({"callback_query": query}))

    def bot_messages(self, user=ALICE):
        return {
            key: message
            for key, message in self.telegram.messages[user].items()
            if "from" not in message
        }

    def start(self, user=ALICE):
        self.say("/start", user)
        return max(self.bot_messages(user))

    def open_input(self, menu, user=ALICE, *, scope=GROUP):
        self.tap(menu, f"negative:{scope}", user)
        prompt = max(self.bot_messages(user))
        self.assertEqual(
            self.bot_messages(user)[prompt]["reply_markup"], {"force_reply": True}
        )
        return prompt

    def test_navigation_and_save_keep_the_original_menu(self):
        menu = self.start()
        self.tap(menu, f"group:{GROUP}")
        self.tap(menu, "groups")
        self.assertEqual(set(self.bot_messages()), {menu})
        self.tap(menu, f"group:{GROUP}")
        prompt = self.open_input(menu)
        self.say("soft shadows", reply=prompt)
        self.assertEqual(set(self.telegram.messages[ALICE]), {menu - 1, menu})
        text = self.bot_messages()[menu]["text"]
        self.assertIn(self.group.tr("forced_saved"), text)
        self.assertIn("soft shadows", text)
        self.assertEqual(self.group.prompt("negative"), "soft shadows")

    def test_start_replaces_the_menu_and_clears_input(self):
        menu = self.start()
        self.tap(menu, f"group:{GROUP}")
        self.open_input(menu)
        replacement = self.start()
        self.assertNotEqual(menu, replacement)
        self.assertEqual(set(self.bot_messages()), {replacement})

    def test_failed_save_leaves_the_input_available(self):
        menu = self.start()
        self.tap(menu, f"group:{GROUP}")
        prompt = self.open_input(menu)
        with (
            patch.object(
                self.group,
                "save_forced_prompts",
                side_effect=PermissionError("private term"),
            ),
            self.assertLogs(level="WARNING") as log,
        ):
            reply = self.say("private term", reply=prompt)
        self.assertNotIn("private term", "\n".join(log.output))
        self.assertIn(reply, self.telegram.messages[ALICE])
        self.assertIn(prompt, self.bot_messages())
        self.assertEqual(self.group.prompt("negative"), "")
        self.say("new value", reply=prompt)
        self.assertEqual(set(self.bot_messages()), {menu})
        self.assertIn("new value", self.bot_messages()[menu]["text"])
        self.assertEqual(self.group.prompt("negative"), "new value")

    def test_users_can_edit_independently(self):
        alice_menu, bob_menu = self.start(), self.start(BOB)
        self.tap(alice_menu, "group:all")
        self.tap(bob_menu, f"group:{GROUP}", BOB)
        alice_prompt = self.open_input(alice_menu, scope="all")
        bob_prompt = self.open_input(bob_menu, BOB)
        self.say("shared value", reply=alice_prompt)
        self.assertEqual(set(self.bot_messages()), {alice_menu})
        self.assertIn(bob_prompt, self.bot_messages(BOB))
        self.assertEqual(self.group.prompt("negative"), "")
        self.say("group value", BOB, reply=bob_prompt)
        self.assertEqual(set(self.bot_messages(BOB)), {bob_menu})
        self.assertIn("shared value", self.bot_messages()[alice_menu]["text"])
        self.assertIn("group value", self.bot_messages(BOB)[bob_menu]["text"])
        self.assertEqual(self.shared.prompt("negative"), "shared value")
        self.assertEqual(self.group.prompt("negative"), "group value")

    def test_lost_access_clears_input_and_displays_denial(self):
        self.group.save_forced_prompts({"negative": "private value"})
        menu = self.start(BOB)
        self.tap(menu, f"group:{GROUP}", BOB)
        prompt = self.open_input(menu, BOB)
        self.telegram.admins.remove(BOB)
        self.tap(menu, f"negative:{GROUP}", BOB)
        (message,) = self.bot_messages(BOB).values()
        self.assertEqual(message["text"], translate("en", "forced_denied"))
        self.say("ignored", BOB, reply=prompt)
        self.assertEqual(self.group.prompt("negative"), "private value")

    def test_failed_menu_edit_sends_a_replacement(self):
        menu = self.start()
        self.telegram.failed_edit = (ALICE, menu)
        self.tap(menu, f"group:{GROUP}")
        (replacement,) = self.bot_messages().keys() - {menu}
        self.assertEqual(
            self.bot_messages()[menu]["reply_markup"], {"inline_keyboard": []}
        )
        prompt = self.open_input(replacement)
        self.say("new value", reply=prompt)
        self.assertEqual(set(self.bot_messages()), {menu, replacement})
        self.assertIn("new value", self.bot_messages()[replacement]["text"])

    def test_restart_accepts_the_previous_menu(self):
        menu = self.start()
        self.settings = self.new_settings()
        self.tap(menu, f"group:{GROUP}")
        prompt = self.open_input(menu)
        self.say("saved after restart", reply=prompt)
        self.assertEqual(set(self.bot_messages()), {menu})
        self.assertIn("saved after restart", self.bot_messages()[menu]["text"])
