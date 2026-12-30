import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tests.test_private_menu import ALICE, API, BOB, GROUP, FakeTelegram

from tests.patches import patch_private_prompt_requests
from app.chat import private_prompts, shared_prompts
from app.chat.bot import Bot
from app.comfy import state
from app.setup import owner
from app.setup.owner_language import CALLBACK, FILE
from app.translations import LANGUAGES, translate


class LanguageTelegram(FakeTelegram):
    failed_send = None

    def __init__(self):
        super().__init__()
        self.sent = []

    def __call__(self, api, method, fields, **kwargs):
        if method == "sendMessage" and fields["chat_id"] == self.failed_send:
            self.failed_send = None
            raise OSError("Send failed")
        if method in ("editMessageText", "editMessageReplyMarkup", "deleteMessage"):
            if fields["message_id"] not in self.messages[fields["chat_id"]]:
                raise OSError("Message not found")
        if method == "sendMessage":
            self.sent.append(fields.copy())
        return super().__call__(api, method, fields, **kwargs)


class OwnerLanguageTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.owner_path = self.root / "owner.local.json"
        self.language_path = self.root / FILE
        self.screen = io.StringIO()

    def connect(self, *, registered=False, available=True, admin=True):
        self.telegram = LanguageTelegram()
        self.telegram.admins = {ALICE, BOB} if admin else set()
        self.owner_path.unlink(missing_ok=True)
        self.language_path.unlink(missing_ok=True)
        if registered:
            self.owner_path.write_text(json.dumps({"owner_id": ALICE}))
        elif not available:
            self.owner_path.write_text("{")
        with patch.object(state, "ROOMS_FILE", self.root / "rooms.json"):
            self.group = Bot(API, GROUP, None, None, None)
        self.group.initialized = True
        self.group.language = "ja"
        self.group.topic_names = {4: "任意名稱"}
        self.group.save_forced_prompts({"negative": "arbitrary prompt"})
        self.shared = shared_prompts.SharedPrompts(self.root / "prompts.local.json")
        self.restart()

    def restart(self):
        with redirect_stdout(self.screen):
            self.registration = owner.OwnerRegistration(
                API, self.telegram, self.owner_path
            )
            self.registration.open("test_bot")
        with patch.object(private_prompts, "telegram_request", self.telegram):
            self.settings = private_prompts.PrivatePromptSettings(
                API,
                {GROUP: self.group},
                self.shared,
                self.registration.is_owner,
                registration=self.registration,
            )

    def route(self, update):
        with patch_private_prompt_requests(self.telegram):
            self.assertTrue(
                self.registration.handle_update(
                    update, on_registered=self.settings.registered
                )
                or self.settings.handle_update(update)
            )

    def say(self, text, user=ALICE, client="en", *, reply=None):
        message = self.telegram.add(
            user,
            text,
            chat={"type": "private", "id": user},
            **{"from": {"id": user, "language_code": client}},
        )
        if reply is not None:
            message["reply_to_message"] = {"message_id": reply}
        self.route({"message": message})

    def tap(self, data, user=ALICE, client="en", *, message_id=None):
        if message_id is None:
            message_id = self.menu(user)["message_id"]
        self.route(
            {
                "callback_query": {
                    "id": "tap",
                    "data": data,
                    "from": {"id": user, "language_code": client},
                    "message": {
                        "chat": {"type": "private", "id": user},
                        "message_id": message_id,
                    },
                }
            }
        )

    def menu(self, user=ALICE):
        return self.bot_messages(user)[-1]

    def bot_messages(self, user=ALICE):
        return [m for m in self.telegram.messages[user].values() if "from" not in m]

    def buttons(self, user=ALICE):
        return {
            button["callback_data"]: button["text"]
            for row in self.menu(user)
            .get("reply_markup", {})
            .get("inline_keyboard", [])
            for button in row
        }

    def assert_picker(self, user, client):
        self.assertEqual(
            self.menu(user)["text"],
            " / ".join(
                translate(language, "owner_language_pick") for language in LANGUAGES
            ),
        )
        self.assertEqual(
            self.buttons(user),
            {
                CALLBACK + code: ("✅ " if code == client else "") + name
                for code, name in LANGUAGES.items()
            },
        )

    def test_registration_uses_a_private_choice_or_asks_after_linking(self):
        self.connect()
        self.say("/start")
        self.tap(CALLBACK + "zh-Hans")
        self.say(self.registration.code, client="en")
        result = self.telegram.sent[-2]
        self.assertEqual(result["text"], translate("zh-Hans", "owner_registered"))
        self.assertFalse(result.get("reply_markup", {}).get("inline_keyboard"))
        self.assertEqual(list(self.telegram.messages[ALICE].values()), [self.menu()])
        self.assertEqual(
            self.buttons()[CALLBACK + "choose"], translate("zh-Hans", "language")
        )
        self.tap(CALLBACK + "choose")
        self.tap(CALLBACK + "ja")
        self.say("/settings")
        self.say("/start")
        self.restart()
        self.tap(CALLBACK + "choose", message_id=self.menu()["message_id"])
        self.tap(CALLBACK + "en")
        self.assertEqual(list(self.telegram.messages[ALICE].values()), [self.menu()])
        self.connect()
        self.say(f"/start {self.registration.code}", client="ja")
        self.assertEqual(
            self.telegram.sent[-2]["text"], translate("ja", "owner_registered")
        )
        self.assertEqual(list(self.telegram.messages[ALICE].values()), [self.menu()])
        self.assertEqual(set(self.buttons()), {CALLBACK + code for code in LANGUAGES})
        self.assertFalse(self.language_path.exists())
        self.tap(CALLBACK + "en")
        self.assertEqual(self.menu()["text"], translate("en", "forced_groups"))

        self.connect()
        self.say("/start")
        self.tap(CALLBACK + "ja")
        self.telegram.failed_send = ALICE
        with patch("app.setup.owner_language.write_json", side_effect=PermissionError):
            self.say(self.registration.code)
        self.assertIn(translate("ja", "owner_language_unsaved"), self.menu()["text"])
        self.say("/start")
        self.assertIn(translate("ja", "owner_language_unsaved"), self.menu()["text"])

    def test_owner_language_changes_persist_across_restart(self):
        self.connect(registered=True)
        self.say("/start")
        original = self.menu()["message_id"]
        self.telegram.failed_edit = (ALICE, original)
        self.telegram.failed_send = ALICE
        with patch("app.setup.owner_language.write_json", side_effect=PermissionError):
            with self.assertRaisesRegex(OSError, "Send failed"):
                self.tap(CALLBACK + "ja")
        self.say("/settings")
        self.assertIn(translate("ja", "owner_language_unsaved"), self.menu()["text"])
        self.assertNotEqual(self.menu()["message_id"], original)
        self.assertFalse(self.language_path.exists())
        self.tap(CALLBACK + "choose")
        self.assertIn(translate("ja", "owner_language_unsaved"), self.menu()["text"])
        self.tap(CALLBACK + "zh-Hant", message_id=original)
        self.assertEqual(self.menu()["text"], translate("zh-Hant", "forced_groups"))
        self.tap(CALLBACK + "choose")
        self.tap(CALLBACK + "zh-Hans")
        self.tap(CALLBACK + "en", message_id=original)
        self.restart()
        self.say("/start", client="ja")
        self.assertEqual(
            self.bot_messages()[-1]["text"], translate("en", "forced_groups")
        )
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.language_path.stat().st_mode), 0o600)

    def test_owner_private_language_does_not_change_group_files(self):
        self.connect(registered=True)
        sessions = self.root / f"topic-sessions.{GROUP}.local.json"
        sessions.write_text("{}\n")
        group_files = {
            file: file.read_bytes() for file in (*self.root.glob("rooms*"), sessions)
        }
        self.say("/start", client="zh-Hans")
        self.assert_picker(ALICE, "zh-Hans")
        self.tap(CALLBACK + "en")
        menu_id = self.menu()["message_id"]
        self.tap(CALLBACK + "choose")
        self.tap(CALLBACK + "zh-Hant")
        self.assertEqual(self.menu()["message_id"], menu_id)
        self.tap(f"force:group:{GROUP}", client="ja")
        self.assertIn(
            translate("zh-Hant", "forced_group", chat_id=GROUP), self.menu()["text"]
        )
        self.assertEqual(self.buttons()["force:groups"], translate("zh-Hant", "back"))
        self.telegram.admins.clear()
        self.tap(f"force:group:{GROUP}", client="ja")
        self.assertEqual(self.menu()["text"], translate("zh-Hant", "forced_denied"))
        self.assertEqual(
            group_files,
            {file: file.read_bytes() for file in (*self.root.glob("rooms*"), sessions)},
        )
        self.assertEqual(self.group.language, "ja")
