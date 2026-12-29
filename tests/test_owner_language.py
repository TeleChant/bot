import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from tests import guard
from tests.bot_files import bot_files
from tests.test_private_menu import ALICE, API, BOB, GROUP, FakeTelegram

import bot
import owner
from owner_language import CALLBACK, FILE
from translations import LANGUAGES, translate

VISITOR = 9


class LanguageTelegram(FakeTelegram):
    failed_send = None

    def __call__(self, api, method, fields, **kwargs):
        if method == "sendMessage" and fields["chat_id"] == self.failed_send:
            self.failed_send = None
            raise OSError("Send failed")
        if method in ("editMessageText", "editMessageReplyMarkup", "deleteMessage"):
            if fields["message_id"] not in self.messages[fields["chat_id"]]:
                raise OSError("Message not found")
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
        with patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"):
            self.group = bot.Bot(API, GROUP, None, None, None)
        self.group.initialized = True
        self.group.language = "ja"
        self.group.topic_names = {4: "任意名稱"}
        self.group.save_forced_prompts({"negative": "arbitrary prompt"})
        self.shared = bot.SharedPrompts(self.root / "prompts.local.json")
        self.restart()

    def restart(self):
        with redirect_stdout(self.screen):
            self.registration = owner.OwnerRegistration(
                API, self.telegram, self.owner_path
            )
            self.registration.open("test_bot")
        with patch.object(bot, "telegram_request", self.telegram):
            self.settings = bot.PrivatePromptSettings(
                API,
                {GROUP: self.group},
                self.shared,
                self.registration.is_owner,
                registration=self.registration,
            )

    def route(self, update):
        with patch.object(bot, "telegram_request", self.telegram):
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

    def test_first_private_message_uses_one_language_menu(self):
        self.connect()
        self.say("/settings", BOB, "zh-Hant")
        self.assert_picker(BOB, "zh-Hant")
        first = self.menu(BOB)["message_id"]
        self.tap(CALLBACK + "ja", BOB, "zh-Hant")
        self.assertEqual(self.menu(BOB)["message_id"], first)
        self.assertIn(translate("ja", "owner_language_link"), self.menu(BOB)["text"])
        self.assertEqual(
            self.buttons(BOB)[CALLBACK + "choose"], translate("ja", "language")
        )
        self.tap(f"force:group:{GROUP}", BOB)
        self.assertEqual(
            self.buttons(BOB)[f"force:negative:{GROUP}"],
            translate("ja", "forced_negative"),
        )
        self.say("/start", BOB)
        self.assertIn(translate("ja", "owner_language_link"), self.menu(BOB)["text"])
        self.say("/start", VISITOR)
        self.tap(CALLBACK + "zh-Hans", VISITOR)
        self.assertEqual(
            self.menu(VISITOR)["text"], translate("zh-Hans", "owner_language_link")
        )
        self.assertFalse(self.language_path.exists())

    def test_registration_uses_a_private_choice_or_asks_after_linking(self):
        self.connect()
        self.say("/start")
        self.tap(CALLBACK + "zh-Hans")
        self.say(self.registration.code, client="en")
        result, _ = self.bot_messages()
        result = result.copy()
        self.assertEqual(result["text"], translate("zh-Hans", "owner_registered"))
        self.assertFalse(result.get("reply_markup", {}).get("inline_keyboard"))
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
        self.assertEqual(self.bot_messages(), [result, self.menu()])
        self.assertEqual(self.telegram.messages[ALICE][result["message_id"]], result)
        self.connect()
        self.say(f"/start {self.registration.code}", client="ja")
        self.assertEqual(
            self.bot_messages()[0]["text"], translate("ja", "owner_registered")
        )
        self.assertEqual(set(self.buttons()), {CALLBACK + code for code in LANGUAGES})
        self.assertFalse(self.language_path.exists())
        self.tap(CALLBACK + "en")
        self.assertEqual(self.menu()["text"], translate("en", "forced_groups"))

        self.connect()
        self.say("/start")
        self.tap(CALLBACK + "ja")
        self.telegram.failed_send = ALICE
        with patch("owner_language.write_json", side_effect=PermissionError):
            with self.assertRaisesRegex(OSError, "Send failed"):
                self.say(self.registration.code)
        self.say("/start")
        self.assertIn(translate("ja", "owner_language_unsaved"), self.menu()["text"])

    def test_owner_language_changes_persist_across_restart(self):
        self.connect(registered=True)
        self.say("/start")
        original = self.menu()["message_id"]
        self.telegram.failed_edit = (ALICE, original)
        self.telegram.failed_send = ALICE
        with patch("owner_language.write_json", side_effect=PermissionError):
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

    def test_existing_owner_is_asked_and_can_use_an_old_menu_before_choosing(self):
        self.connect(registered=True)
        self.tap(f"force:group:{GROUP}", client="zh-Hant", message_id=100)
        self.assertEqual(
            self.buttons()[f"force:negative:{GROUP}"],
            translate("zh-Hant", "forced_negative"),
        )
        self.tap(f"force:negative:{GROUP}", client="zh-Hant")
        self.say(
            "updated prompt", client="zh-Hant", reply=self.settings.pending[ALICE][2]
        )
        self.assertIn(translate("zh-Hant", "forced_saved"), self.menu()["text"])
        self.say("/start", client="zh-Hant")
        self.assert_picker(ALICE, "zh-Hant")
        self.tap(CALLBACK + "ja")
        self.assertEqual(self.menu()["text"], translate("ja", "forced_groups"))

    def test_other_admin_uses_the_client_language(self):
        self.connect(registered=True)
        self.say("/start", client="ja")
        self.tap(CALLBACK + "ja")
        before = self.language_path.read_bytes()
        self.say("/settings", BOB, "zh-Hans")
        self.assertEqual(self.menu(BOB)["text"], translate("zh-Hans", "forced_groups"))
        menu = self.menu(BOB).copy()
        self.tap(CALLBACK + "en", BOB, "zh-Hans")
        self.assertEqual(self.menu(BOB), menu)
        self.tap(f"force:group:{GROUP}", BOB, "zh-Hans")
        self.assertEqual(
            self.buttons(BOB)[f"force:negative:{GROUP}"],
            translate("zh-Hans", "forced_negative"),
        )
        self.say("/start", VISITOR, "ja")
        self.assertEqual(
            self.menu(VISITOR)["text"], translate("ja", "forced_no_groups")
        )
        self.assertEqual(self.language_path.read_bytes(), before)

    def test_invalid_language_records_leave_ownership_usable(self):
        self.connect(registered=True)
        for record in (
            b"",
            b"{",
            b'{"owner_id":null,"language":"ja"}',
            b'{"owner_id":8,"language":"ja"}',
            b'{"owner_id":7,"language":"unknown"}',
        ):
            with self.subTest(record=record):
                self.language_path.write_bytes(record)
                self.telegram = LanguageTelegram()
                self.restart()
                self.say("/start", client="ja")
                self.assert_picker(ALICE, "ja")
                self.assertTrue(self.registration.is_owner(ALICE))
                self.assertEqual(self.language_path.read_bytes(), record)
        self.tap(CALLBACK + "ja")
        self.telegram = LanguageTelegram()
        self.owner_path.unlink()
        self.restart()
        self.say(self.registration.code)
        self.assertEqual(
            self.bot_messages()[0]["text"], translate("ja", "owner_registered")
        )
        self.restart()
        self.assertEqual(self.registration.languages.selected(ALICE), "ja")
        self.owner_path.unlink()
        self.restart()
        self.say("/start")
        self.tap(CALLBACK + "zh-Hant")
        self.say(self.registration.code)
        self.assertEqual(self.registration.languages.selected(ALICE), "zh-Hant")
        self.owner_path.unlink()
        self.restart()
        self.say(self.registration.code, BOB, "en")
        self.assertEqual(
            set(self.buttons(BOB)), {CALLBACK + code for code in LANGUAGES}
        )
        self.assertTrue(self.registration.is_owner(BOB))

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

    def test_damaged_owner_record_has_host_instructions(self):
        with redirect_stdout(self.screen):
            self.connect(available=False, admin=False)
            self.say("/start", VISITOR, "ja")
            self.assert_picker(VISITOR, "ja")
            self.tap(CALLBACK + "zh-Hans", VISITOR, "ja")
        self.assertEqual(
            self.menu(VISITOR)["text"], translate("zh-Hans", "owner_language_host")
        )
        self.assertEqual(self.owner_path.read_text(), "{")
        self.assertFalse(self.language_path.exists())

    def test_choices_leave_code_attempts_and_deadlines_identical(self):
        outcomes = []
        for change_language in (False, True):
            with (
                redirect_stdout(self.screen),
                patch.object(
                    owner.secrets,
                    "choice",
                    side_effect=iter("A" * 8 + "B" * 8 + "C" * 8),
                ),
                patch.object(owner.time, "time", return_value=1000),
                patch.object(owner.time, "monotonic", return_value=1000) as clock,
            ):
                self.connect()
                registration = self.registration
                history = []
                for user, text in [
                    (ALICE, "22222222"),
                    (BOB, "33333333"),
                    (VISITOR, "44444444"),
                    (ALICE, "55555555"),
                    (BOB, "66666666"),
                    (ALICE, "AAAAAAAA"),
                ]:
                    if change_language:
                        self.say("/start", user)
                        self.tap(CALLBACK + "ja", user)
                    history.append(registration.claim(user, text))
                    history.append(
                        (
                            registration.failures,
                            registration.deadlines,
                            registration.code,
                        )
                    )
                clock.return_value = 1600
                history.append(registration.claim(ALICE, "BBBBBBBB"))
                history.append(registration.renew())
                history.append(
                    (registration.failures, registration.deadlines, registration.code)
                )
                history.append(registration.claim(ALICE, "CCCCCCCC"))
                outcomes.append(history)
        self.assertEqual(*outcomes)

    def test_group_setup_and_activation_use_the_sender_of_start(self):
        from tests.test_telegram_setup import INSTALLED, plan

        ready = plan(upscaler=INSTALLED, tagger=INSTALLED)
        calls, setup, stop = [], [], []
        implementation = bot.TelegramSetup
        self.owner_path.write_text('{"owner_id":7}')
        self.language_path.write_text('{"owner_id":7,"language":"zh-Hant"}')

        def update(chat, user, **sender):
            return {
                "message": {
                    "chat": {"id": chat, "is_forum": True, "type": "supergroup"},
                    "from": {"id": user},
                    "message_id": 31,
                    "text": "/start",
                    **sender,
                }
            }

        initial = [
            update(-101, BOB),
            update(-101, ALICE),
            update(-102, BOB),
            update(-103, ALICE, sender_chat={"id": -103}),
            update(-105, ALICE),
        ]
        initial.append(
            {
                "callback_query": {
                    "id": "language",
                    "data": CALLBACK + "ja",
                    "from": {"id": ALICE},
                    "message": {
                        "chat": {"id": ALICE, "type": "private"},
                        "message_id": 1,
                    },
                }
            }
        )
        restarted = False
        command_refreshes = []
        started = []

        def telegram(api, method, fields=None, **kwargs):
            nonlocal restarted
            calls.append((method, fields))
            if method == "answerCallbackQuery":
                started.append(setup[0].job[0])
            if method == "getMe":
                return {"result": {"username": "test_bot", "id": 42}}
            if method == "getWebhookInfo":
                return {"result": {"url": ""}}
            if method == "getChatMember":
                return {"result": {"status": "administrator"}}
            if method == "createForumTopic":
                return {"result": {"message_thread_id": 55}}
            if method == "getUpdates":
                if not fields["offset"]:
                    return {
                        "result": [
                            {"update_id": index, **event}
                            for index, event in enumerate(initial, 1)
                        ]
                    }
                if setup[0].job:
                    setup[0].job[2].result(timeout=3)
                elif not setup[0].waiting:
                    if not restarted:
                        restarted = True
                        group = started[0].group
                        group.language = "zh-Hans"
                        # Optional messages after activation use the request that opened setup.
                        offer = replace(started[0], optional=True)
                        setup[0].show(offer, "setup_checking")
                        active = update(-102, ALICE)
                        active["message"]["chat"]["is_forum"] = False
                        new = update(-104, ALICE)
                        new["message"]["chat"]["is_forum"] = False
                        return {
                            "result": [
                                {"update_id": 7, **active},
                                {"update_id": 8, **new},
                                {"update_id": 9, **update(-105, ALICE)},
                                {"update_id": 10, **update(-105, BOB)},
                            ]
                        }
                    stop[0]()
                return {"result": []}
            return {"result": {"message_id": 1000 + len(calls)}}

        def open_rooms(group):
            if group.chat_id == -105 and not group.rooms:
                with patch.object(group, "save_rooms", side_effect=PermissionError):
                    group.create_room("settings")
            group.rooms.update(settings={"thread": 55})

        begin = implementation.begin
        takeover_group = {}

        def reuse_group(router, group, message, reply, **kwargs):
            if group.chat_id == -101:
                group = takeover_group.setdefault(group.chat_id, group)
            return begin(router, group, message, reply, **kwargs)

        def create_setup(*args, **kwargs):
            setup.append(implementation(*args, **kwargs))
            return setup[0]

        with (
            bot_files(self.root),
            patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"),
            patch.object(
                bot,
                "WORKFLOW",
                Path(bot.__file__).with_name("examples") / "text-to-image-hires.json",
            ),
            patch.object(bot, "comfy_configured", return_value=False),
            patch.object(bot, "apply_setup_config", return_value=True),
            patch.object(bot.Bot, "open_rooms", open_rooms),
            patch.object(
                bot.Bot,
                "refresh_commands",
                lambda group: command_refreshes.append((group.chat_id, group.language)),
            ),
            patch.object(implementation, "run_setup", return_value=(ready, None)),
            patch.object(implementation, "begin", reuse_group),
            patch.object(bot, "TelegramSetup", side_effect=create_setup),
            patch.object(bot, "telegram_request", side_effect=telegram),
            patch.object(bot.signal, "signal", lambda _, handler: stop.append(handler)),
            bot.ExitStack() as workers,
        ):
            bot.poll_bot(API, Mock(), workers)
        for chat_id, language in (
            (-101, "zh-Hant"),
            (-102, "en"),
            (-103, "en"),
            (-105, "zh-Hant"),
        ):
            saved = json.loads((self.root / f"rooms.{chat_id}.json").read_text())
            with self.subTest(chat=chat_id):
                self.assertTrue(saved["initialized"])
                self.assertEqual(saved["language"], language)
        with self.subTest(screen="takeover"):
            self.assertTrue(
                any(
                    method == "editMessageText"
                    and fields["chat_id"] == -101
                    and fields["text"] == translate("zh-Hant", "setup_checking")
                    for method, fields in calls
                )
            )
        with self.subTest(screen="optional"):
            self.assertTrue(
                any(
                    method == "sendMessage"
                    and fields["chat_id"] == -101
                    and fields["text"] == translate("zh-Hans", "setup_checking")
                    for method, fields in calls
                )
            )
        with self.subTest(screen="commands"):
            self.assertEqual(command_refreshes.count((-101, "zh-Hant")), 1)
        for chat_id, language in ((-102, "en"), (-104, "ja")):
            self.assertTrue(
                any(
                    method == "sendMessage"
                    and fields["chat_id"] == chat_id
                    and fields["text"] == translate(language, "enable_topics")
                    for method, fields in calls
                )
            )
        self.language_path.unlink()
        registration = owner.OwnerRegistration(API, Mock(), self.owner_path)
        self.assertEqual(registration.languages.for_group(ALICE), "en")
