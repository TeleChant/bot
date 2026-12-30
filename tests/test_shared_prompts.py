import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import tests  # noqa: F401  Install the test guard.
from tests.patches import patch_private_prompt_requests
from app import main as bot
from app.chat import private_prompts, shared_prompts
from app.comfy import state
from app.translations import translate

API = "https://telegram.test/api"
OWNER, ADMIN = 7, 8
GROUP, OTHER = -101, -102


class SharedPromptSettingsTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = self.root / "forced-prompts.local.json"
        stack.enter_context(patch.object(state, "ROOMS_FILE", self.root / "rooms.json"))
        self.sent, self.owner, self.next_id = [], OWNER, 50
        stack.enter_context(patch_private_prompt_requests(side_effect=self.telegram))
        self.admins = {(GROUP, ADMIN), (OTHER, OWNER)}
        self.groups = {}
        for chat in (GROUP, OTHER):
            group = self.groups[chat] = bot.Bot(API, chat, None, None, None)
            group.initialized = True
            group.save_forced_prompts({"negative": f"group {chat}"})
        self.shared = shared_prompts.SharedPrompts(self.path)
        self.settings = private_prompts.PrivatePromptSettings(
            API, self.groups, self.shared, lambda user: user == self.owner
        )

    def telegram(self, api, method, fields=None, **kwargs):
        if method == "getChatMember":
            admin = (fields["chat_id"], fields["user_id"]) in self.admins
            return {"result": {"status": "administrator" if admin else "member"}}
        if method == "getChat":
            return {"result": {"title": f"Room {fields['chat_id']}"}}
        if method == "sendMessage":
            self.sent.append(fields)
        if method == "editMessageText":
            self.edited.append(fields)
        self.next_id += 1
        return {"result": {"message_id": self.next_id}}

    def update(self, user, *, text=None, data=None, reply=None):
        self.sent.clear()
        self.edited = []
        message = {"message_id": 5, "chat": {"id": user, "type": "private"}}
        sender = {"id": user, "language_code": "zh-hant"}
        if data is not None:
            message["message_id"] = self.settings.menu.current.get(user, 5)
            update = {
                "callback_query": {
                    "id": "tap",
                    "from": sender,
                    "message": message,
                    "data": data,
                }
            }
        else:
            message.update({"from": sender, "text": text})
            if reply:
                message["reply_to_message"] = {"message_id": reply}
            update = {"message": message}
        self.assertTrue(self.settings.handle_update(update))
        return self.sent or self.edited

    @staticmethod
    def buttons(fields):
        return [
            entry["callback_data"]
            for row in fields.get("reply_markup", {}).get("inline_keyboard", [])
            for entry in row
        ]

    def edit(self, user, side, chat, text):
        self.update(user, data=f"force:{side}:{chat}")
        prompt = self.settings.pending[user][2]
        return self.update(user, text=text, reply=prompt)

    def test_owner_edits_and_clears_prompts_for_all_groups(self):
        (menu,) = self.update(OWNER, text="/start")
        self.assertEqual(
            self.buttons(menu), ["force:group:all", f"force:group:{OTHER}"]
        )
        (screen,) = self.update(OWNER, data="force:group:all")
        self.assertIn(translate("zh-Hant", "forced_all"), screen["text"])
        self.assertNotIn(translate("zh-Hant", "forced_shared_note"), screen["text"])
        self.assertEqual(
            self.buttons(screen),
            ["force:positive:all", "force:negative:all", "force:groups"],
        )
        before = [group.rooms_file.read_bytes() for group in self.groups.values()]
        for side, text, saved in (
            ("positive", "Best Quality，\n masterpiece", "best quality, masterpiece"),
            ("negative", "NSFW", "nsfw"),
            ("positive", "-", ""),
        ):
            with self.subTest(side=side, text=text):
                (screen,) = self.edit(OWNER, side, "all", text)
                self.assertIn(translate("zh-Hant", "forced_saved"), screen["text"])
                self.assertEqual(self.shared.forced_prompts[side], saved)
                self.assertEqual(
                    shared_prompts.SharedPrompts(self.path).forced_prompts,
                    self.shared.forced_prompts,
                )
        self.assertEqual(
            [group.rooms_file.read_bytes() for group in self.groups.values()], before
        )
        self.assertEqual([item.name for item in self.root.glob(".telechant-*")], [])
        self.assertEqual(
            self.shared.forced_prompts, {"positive": "", "negative": "nsfw"}
        )
        shown = self.update(OWNER, data="force:negative:all")
        self.assertEqual(shown[0]["text"], "nsfw")

    def states(self):
        """Return the state shown for each side on the owner's screen."""
        (screen,) = self.update(OWNER, data="force:group:all")
        lines = dict(
            line.split(": ", 1) for line in screen["text"].splitlines() if ": " in line
        )
        return [
            lines[translate("zh-Hant", f"forced_{side}")]
            for side in ("positive", "negative")
        ]

    def test_other_administrators_cannot_see_or_change_shared_prompts(self):
        self.shared.save_forced_prompts({"negative": "secret term"})
        before = self.path.read_bytes()
        (menu,) = self.update(ADMIN, text="/start")
        self.assertEqual(self.buttons(menu), [f"force:group:{GROUP}"])
        self.assertEqual(menu["text"], translate("zh-Hant", "forced_groups"))
        for data in ("force:group:all", "force:positive:all", "force:negative:all"):
            (reply,) = self.update(ADMIN, data=data)
            self.assertEqual(reply["text"], translate("zh-Hant", "forced_denied"))
            self.assertNotIn(ADMIN, self.settings.pending)
        self.settings.pending[ADMIN] = ("all", "negative", 4)
        (reply,) = self.update(ADMIN, text="-", reply=4)
        self.assertEqual(reply["text"], translate("zh-Hant", "forced_denied"))
        self.assertEqual(self.path.read_bytes(), before)

        group = self.groups[GROUP]
        note = translate("zh-Hant", "forced_shared_note")
        (screen,) = self.update(ADMIN, data=f"force:group:{GROUP}")
        self.assertIn(note, screen["text"])
        for fields in (
            screen,
            *self.update(ADMIN, data=f"force:negative:{GROUP}"),
            *self.edit(ADMIN, "negative", GROUP, "group edit"),
        ):
            self.assertNotIn("secret term", json.dumps(fields))
        self.assertEqual(group.forced_prompts, {"negative": "group edit"})
        self.assertEqual(self.path.read_bytes(), before)
        self.shared.save_forced_prompts({"positive": "", "negative": ""})
        (screen,) = self.update(ADMIN, data=f"force:group:{GROUP}")
        self.assertNotIn(note, screen["text"])

    def test_failed_save_keeps_the_current_prompts(self):
        self.shared.save_forced_prompts({"negative": "nsfw"})
        with (
            patch.object(Path, "replace", side_effect=PermissionError),
            self.assertLogs(level="WARNING"),
        ):
            (reply,) = self.edit(OWNER, "negative", "all", "-")
        self.assertIn(translate("zh-Hant", "forced_save_failed"), reply["text"])
        with self.assertLogs(level="WARNING"):
            (reply,) = self.edit(OWNER, "negative", "all", "\ud800")
        self.assertIn(translate("zh-Hant", "forced_save_failed"), reply["text"])
        self.assertEqual(self.shared.forced_prompts, {"negative": "nsfw"})
        self.assertEqual(
            shared_prompts.SharedPrompts(self.path).forced_prompts, {"negative": "nsfw"}
        )
        self.assertEqual(list(self.root.glob(".telechant-*")), [])

    def test_damaged_file_stops_startup_instead_of_dropping_prompts(self):
        for content in (
            b"",
            b"{",
            b"\xff",
            b"[]",
            b'{"negative": 3}',
            b'{"other": "x"}',
            b'{"negative": "\\ud800"}',
            b'{"negative": "a", "negative": "b"}',
            b"null",
            b'"ab"',
            b"[1]",
            b'[["negative", ""]]',
        ):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                with self.assertRaises(SystemExit) as raised:
                    shared_prompts.SharedPrompts(self.path)
                self.assertIn(self.path.name, str(raised.exception))
                self.assertEqual(self.path.read_bytes(), content)


if __name__ == "__main__":
    unittest.main()
