"""Exercise terminal character settings with local files and fake Telegram."""

import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import tests  # noqa: F401  Install the test guard.
from tests.test_private_menu import ALICE, API, BOB, FakeTelegram
from app.chat import private_prompts
from app.host.host_screen import CHARACTER_FILE, current_actor
from app.setup.first_start import first_start
from app.setup.owner import OwnerRegistration
from app.setup.owner_language import HOST_FILE
from app.translations import translate

CALLBACK = private_prompts.CHARACTER_CALLBACK


class TerminalCharacterTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.path = self.data / CHARACTER_FILE
        self.owner_path = self.data / "owner.local.json"
        self.telegram = FakeTelegram()
        self.fail_photo = False

    def connect(self, *, registered=True):
        if registered:
            self.owner_path.write_text(json.dumps({"owner_id": ALICE}))
        self.registration = OwnerRegistration(API, self.telegram, self.owner_path)
        self.settings = private_prompts.PrivatePromptSettings(
            API, {}, None, self.registration.is_owner, registration=self.registration
        )
        self.settings.menu.request = self.telegram

    def menu(self, user=ALICE):
        return self.telegram.messages[user][self.settings.menu.current[user]]

    def update(self, update):
        def upload(api, method, fields, kind, name, data, *, retry, limit):
            self.assertEqual(method, "sendPhoto")
            self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
            if self.fail_photo:
                raise OSError("Upload failed")
            return {"result": self.telegram.add(fields["chat_id"], "", photo=True)}

        with (
            patch.object(private_prompts, "telegram_request", self.telegram),
            patch.object(private_prompts, "upload", upload),
        ):
            self.assertTrue(self.settings.handle_update(update))

    def say(self, text, user=ALICE):
        self.update(
            {
                "message": {
                    "text": text,
                    "chat": {"id": user, "type": "private"},
                    "from": {"id": user},
                }
            }
        )

    def tap(self, action, user=ALICE, *, message_id=None, prefix=CALLBACK):
        if message_id is None:
            message_id = self.menu(user)["message_id"]
        self.update(
            {
                "callback_query": {
                    "id": "tap",
                    "data": prefix + action,
                    "from": {"id": user},
                    "message": {
                        "chat": {"id": user, "type": "private"},
                        "message_id": message_id,
                    },
                }
            }
        )

    def open_picker(self):
        self.say("/start")
        if self.settings.languages.selected(ALICE) is None:
            self.tap("en", prefix=private_prompts.OWNER_LANGUAGE_CALLBACK)
        self.tap("choose")
        return self.menu()["message_id"]

    def test_owner_choice_reaches_live_actor_and_next_setup(self):
        self.connect()
        with patch(
            "app.host.mascot.random.choice", side_effect=lambda options: options[0]
        ):
            actor = current_actor(self.data)
        self.assertEqual(actor.character.id, "girl-1")
        menu_id = self.open_picker()
        (photo_id,) = self.settings.menu.temporary[ALICE]
        self.assertLess(photo_id, menu_id)
        original = actor.character.preview_picture()
        with patch("app.host.host_screen.write_json", side_effect=PermissionError):
            self.tap("girl-3")
        self.assertEqual(actor.character.preview_picture(), original)
        self.assertFalse(self.path.exists())
        self.assertIn(
            translate("en", "terminal_character_unsaved"), self.menu()["text"]
        )

        self.tap("girl-3")
        self.assertNotEqual(actor.character.preview_picture(), original)
        self.assertEqual(json.loads(self.path.read_text()), {"character": "girl-3"})
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
import tests
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from app.host.host_screen import Actor
from app.setup.first_start import LanguageScreen, setup_language

owner = Path(sys.argv[1])
def setup(language, keys, original, *, actor, setup):
    assert actor.character.id == "girl-3"
    frame = LanguageScreen(actor, language)(0, 120, 40).lines
    assert frame and frame == LanguageScreen(Actor(2), language)(0, 120, 40).lines

with (
    patch("app.setup.first_start.keyboard", return_value=nullcontext()),
    patch("app.setup.first_start.ask_language", return_value="en"),
):
    setup_language(owner, owner.parent, setup)
""",
                str(self.owner_path),
            ],
            check=True,
            capture_output=True,
            timeout=15,
        )
        self.tap("random")
        self.assertFalse(self.path.exists())
        self.assertEqual(actor.character.id, "girl-3")
        self.tap("back")
        self.assertNotIn(photo_id, self.telegram.messages[ALICE])
        self.fail_photo = True
        with self.assertLogs("root", level="WARNING"):
            self.tap("choose")
        self.tap("cat-1")
        self.assertEqual(actor.character.id, "cat-1")

    def test_other_users_and_unregistered_bots_cannot_choose(self):
        self.connect(registered=False)
        self.say("/start", BOB)
        self.tap("en", BOB, prefix=private_prompts.OWNER_LANGUAGE_CALLBACK)
        before = self.menu(BOB).copy()
        self.tap("girl-3", BOB)
        self.assertEqual(self.menu(BOB), before)
        self.assertFalse(self.path.exists())
        self.owner_path.write_text(json.dumps({"owner_id": ALICE}))
        self.registration.load()
        owner_menu = self.open_picker()
        self.say("/start", BOB)
        for row in self.menu(BOB)["reply_markup"]["inline_keyboard"]:
            for item in row:
                self.assertFalse(item["callback_data"].startswith(CALLBACK))
        self.tap("choose", BOB)
        self.tap("girl-3", BOB, message_id=owner_menu)
        self.assertFalse(self.path.exists())
        self.registration.owner = BOB
        self.tap("girl-3", message_id=owner_menu)
        self.assertFalse(self.path.exists())

    def test_owner_character_notices_keep_the_selected_button(self):
        self.connect()
        for language, butler, cat in (
            (
                "en",
                "Menswear????? …Just for today, okay?",
                "A mascot suit… It's so hot in here.",
            ),
            (
                "ja",
                "男装ですか？？？？？……今日だけですからね。",
                "着ぐるみ……中、すごく暑いです。",
            ),
            ("zh-Hant", "男裝嗎？？？？？……只有今天喔。", "布偶裝……裡面好熱喔。"),
            ("zh-Hans", "男装吗？？？？？……只有今天哦。", "玩偶服……里面好热哦。"),
        ):
            self.assertTrue(self.settings.languages.choose(ALICE, language))
            menu_id = self.open_picker()
            for choice, text in (
                ("cat-4", cat),
                ("butler-2", butler),
                ("girl-3", translate(language, "terminal_character_changed")),
                ("random", translate(language, "terminal_character_next_random")),
            ):
                with self.subTest(language=language, choice=choice):
                    self.tap(choice, message_id=menu_id)
                    menu = self.menu()
                    self.assertEqual(menu["message_id"], menu_id)
                    self.assertEqual(menu["text"].split("\n\n", 1)[0], text)
                    selected = [
                        button["callback_data"]
                        for row in menu["reply_markup"]["inline_keyboard"]
                        for button in row
                        if button["text"].startswith("✅ ")
                    ]
                    self.assertEqual(selected, [CALLBACK + choice])

    def test_bad_settings_still_start_with_a_random_character(self):
        self.path.write_bytes(b"{")
        with patch(
            "app.host.host_screen.read_selection",
            side_effect=AssertionError("Background startup read the character file"),
        ):
            _, actor, _, _ = first_start(
                self.data,
                self.owner_path,
                "test-token",
                None,
                interactive=False,
                select_comfy=None,
            )
        self.assertIsNone(actor)

        records = (b"{", b'{"character": 3}', b'{"character": "girl-99"}')
        for index, record in enumerate(records):
            with self.subTest(record=record):
                data = self.data / str(index)
                data.mkdir()
                path = data / CHARACTER_FILE
                path.write_bytes(record)
                (data / HOST_FILE).write_text('{"language": "en"}')
                with (
                    patch(
                        "app.host.mascot.random.choice",
                        side_effect=lambda options: options[-1],
                    ) as choose,
                    patch("app.setup.first_start.keyboard", nullcontext),
                ):
                    _, actor, _, _ = first_start(
                        self.data,
                        data / "owner.local.json",
                        "test-token",
                        None,
                        interactive=True,
                        select_comfy=lambda *args, **kwargs: (None, None),
                    )
                choose.assert_called_once()
                self.assertEqual(actor.character.id, "butler-3")
                self.assertEqual(path.read_bytes(), record)
