import contextlib
import errno
import io
import json
import os
import re
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

import bot
from tests.bot_files import bot_files
import owner
from telegram_setup import StartRequest, TelegramSetup
from translations import LANGUAGES, translate

API = "https://telegram.test/api"
ALICE, BOB = 7, 8


class OwnerRegistrationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "owner.local.json"
        self.now = 1000.0
        for clock in ("time", "monotonic"):
            patcher = patch.object(owner.time, clock, side_effect=lambda: self.now)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.request = Mock(return_value={"result": {"message_id": 1}})
        self.host = io.StringIO()
        self.registration = self.start()

    def start(self):
        with contextlib.redirect_stdout(self.host):
            registration = owner.OwnerRegistration(API, self.request, self.path)
            registration.open("test_bot")
        return registration

    def codes(self):
        return re.findall(r"\?start=([A-Z0-9]+)", self.host.getvalue())

    def message(self, text, user=ALICE, **fields):
        return {
            "message": {
                "message_id": 5,
                "chat": {"id": user, "type": "private"},
                "from": {"id": user, "language_code": "zh-hant"},
                "text": text,
                **fields,
            }
        }

    def say(self, text, user=ALICE, **fields):
        """Return whether registration handled the message, and its reply."""
        self.request.reset_mock()
        with contextlib.redirect_stdout(self.host):
            handled = self.registration.handle_update(
                self.message(text, user, **fields)
            )
        replies = [
            call.args[2]["text"]
            for call in self.request.call_args_list
            if call.args[1] == "sendMessage"
        ]
        self.assertLessEqual(len(replies), 1)
        for reply in replies:
            for code in self.codes():
                self.assertNotIn(code, reply)
        return handled, replies[0] if replies else None

    def tap_new_code(self, user=ALICE, **chat):
        self.request.reset_mock()
        with contextlib.redirect_stdout(self.host):
            return self.registration.handle_update(
                {
                    "callback_query": {
                        "id": "new",
                        "from": {"id": user, "language_code": "zh-hant"},
                        "message": {"chat": {"id": user, "type": "private", **chat}},
                        "data": "owner:new",
                    }
                }
            )

    def tr(self, key):
        return translate("zh-Hant", key)

    def test_code_or_link_registers_one_owner_and_later_starts_stay_quiet(self):
        for form in ("{}", "/start {}", "/start@test_bot {}", " {} "):
            for change in (str.upper, str.lower):
                with self.subTest(form=form, change=change.__name__):
                    self.path.unlink(missing_ok=True)
                    self.host.truncate(0)
                    self.registration = self.start()
                    (code,) = self.codes()
                    self.assertRegex(code, r"\A[A-HJKMNP-Z2-9]{8}\Z")
                    lines = self.host.getvalue().splitlines()
                    self.assertEqual(len([line for line in lines if code in line]), 2)
                    self.assertEqual(lines[-1], f"https://t.me/test_bot?start={code}")
                    self.assertNotIn("\033", self.host.getvalue())
                    self.assertEqual(
                        self.say(form.format(change(code))),
                        (True, self.tr("owner_registered")),
                    )
                    self.assertTrue(self.registration.is_owner(ALICE))
                    self.assertFalse(self.registration.is_owner(BOB))
        self.assertEqual(json.loads(self.path.read_text()), {"owner_id": ALICE})
        self.assertNotIn(code, self.path.read_text())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(
            [item.name for item in self.path.parent.iterdir()], [self.path.name]
        )
        printed = self.host.getvalue()
        self.registration = self.start()
        self.assertEqual(self.host.getvalue(), printed)
        self.assertTrue(self.registration.is_owner(ALICE))
        self.assertEqual(
            self.say(f"/start {code}", BOB), (True, self.tr("owner_code_invalid"))
        )
        self.assertEqual(self.say(code, BOB), (False, None))
        for payload in (code, "anything"):
            self.assertEqual(
                self.say(f"/start {payload}"), (True, self.tr("owner_already"))
            )
        self.assertTrue(self.registration.is_owner(ALICE))

    def test_only_one_of_many_simultaneous_correct_codes_wins(self):
        (code,) = self.codes()
        barrier = Barrier(8)

        def claim(user):
            barrier.wait(5)
            self.registration.handle_update(self.message(code, user))

        with contextlib.redirect_stdout(self.host), ThreadPoolExecutor(8) as people:
            list(people.map(claim, range(11, 19)))
        winners = [user for user in range(11, 19) if self.registration.is_owner(user)]
        self.assertEqual(len(winners), 1)
        self.assertEqual(json.loads(self.path.read_text()), {"owner_id": winners[0]})
        replies = [call.args[2]["text"] for call in self.request.call_args_list]
        self.assertEqual(replies.count(self.tr("owner_registered")), 1)

    def test_another_process_cannot_be_overwritten(self):
        (code,) = self.codes()
        self.path.write_text('{"owner_id": 99}')
        with self.assertLogs(level="WARNING") as logs:
            self.assertEqual(self.say(code), (True, self.tr("owner_code_invalid")))
        self.assertNotIn(code, "".join(logs.output))
        self.assertEqual(json.loads(self.path.read_text()), {"owner_id": 99})
        self.assertFalse(self.registration.is_owner(ALICE))
        self.assertTrue(self.registration.is_owner(99))

    def test_five_wrong_codes_from_any_accounts_replace_the_code(self):
        (code,) = self.codes()
        for user, text in (
            (ALICE, "22222222"),
            (BOB, "/start \ud800"),
            (9, "/start ２２２２２２２２"),
            (10, "zzzzzzzz"),
        ):
            self.assertEqual(
                self.say(text, user), (True, self.tr("owner_code_invalid"))
            )
        self.assertEqual(len(self.codes()), 1)
        self.assertEqual(
            self.say("/start wrong", 12), (True, self.tr("owner_code_replaced"))
        )
        old, new = self.codes()
        self.assertNotEqual(old, new)
        self.assertEqual(self.say(code), (True, self.tr("owner_code_invalid")))
        self.assertFalse(self.path.exists())
        self.assertEqual(self.say(new), (True, self.tr("owner_registered")))

    def test_expired_code_can_be_replaced_from_private_chat_only_on_the_host(self):
        (code,) = self.codes()
        self.tap_new_code()
        self.assertEqual(len(self.codes()), 1, "A current code is not replaced")
        self.assertEqual(
            self.request.call_args.args[2]["text"], self.tr("owner_code_current")
        )
        self.now += 600
        self.assertEqual(self.say(code), (True, self.tr("owner_code_expired")))
        markup = self.request.call_args.args[2]["reply_markup"]
        self.assertEqual(markup["inline_keyboard"][0][0]["callback_data"], "owner:new")
        self.assertEqual(self.say("22222222"), (True, self.tr("owner_code_expired")))
        self.assertFalse(self.tap_new_code(type="supergroup"))
        self.assertEqual(len(self.codes()), 1)
        self.assertTrue(self.tap_new_code(BOB))
        self.tap_new_code(BOB)
        self.assertEqual(len(self.codes()), 2, "Requests share the ten-minute limit")
        self.assertEqual(self.say(code), (True, self.tr("owner_code_invalid")))
        self.assertEqual(self.say(self.codes()[1]), (True, self.tr("owner_registered")))
        self.now += 600
        self.tap_new_code(BOB)
        self.assertEqual(len(self.codes()), 2)

    def test_restart_invalidates_the_previous_code(self):
        self.registration = self.start()
        old, new = self.codes()
        self.assertEqual(self.say(old), (True, self.tr("owner_code_invalid")))
        self.assertEqual(self.say(new), (True, self.tr("owner_registered")))

    def test_groups_bots_and_replies_are_left_to_the_existing_handlers(self):
        (code,) = self.codes()
        for fields in (
            {"chat": {"id": -100, "type": "supergroup", "is_forum": True}},
            {"chat": {"id": -100, "type": "group"}},
            {"chat": {"id": -100, "type": "channel"}},
            {"from": {"id": ALICE, "is_bot": True}},
            {"from": {"id": BOB}},
            {"sender_chat": {"id": -100}},
            {"message_thread_id": 3},
            {"reply_to_message": {"message_id": 4}},
        ):
            for text in (code, f"/start {code}", "22222222"):
                with self.subTest(fields=fields, text=len(text)):
                    self.assertEqual(self.say(text, **fields), (False, None))
        for text in ("/start", "/settings", "/start@other_bot x", "hello", "a cat, 8"):
            self.assertEqual(self.say(text), (False, None))
        self.assertFalse(self.path.exists())
        self.assertEqual(self.say(code), (True, self.tr("owner_registered")))

    def test_private_prompt_editing_continues_around_registration(self):
        (code,) = self.codes()
        with (
            patch.object(bot, "ROOMS_FILE", self.path.with_name("rooms.json")),
            patch.object(bot, "telegram_request", self.request),
            patch.object(bot.Bot, "is_admin", return_value=True),
        ):
            group = bot.Bot(API, -100, None, None, None)
            group.initialized = True
            shared = bot.SharedPrompts(self.path.with_name("shared.local.json"))
            prompts = bot.PrivatePromptSettings(
                API, {-100: group}, shared, self.registration.is_owner
            )
            for registered, text in ((False, "NSFWNSFW"), (True, "23456789")):
                with self.subTest(registered=registered):
                    if registered:
                        self.say(code)
                    self.assertEqual(self.registration.is_owner(ALICE), registered)
                    prompts.pending[ALICE] = (-100, "negative", 4)
                    self.assertTrue(self.say("/start wrong")[0])
                    self.assertEqual(prompts.pending[ALICE], (-100, "negative", 4))
                    update = self.message(text, reply_to_message={"message_id": 4})
                    self.assertFalse(self.registration.handle_update(update))
                    self.request.reset_mock()
                    self.assertTrue(prompts.handle_update(update))
                    saved = {"negative": text.lower()}
                    self.assertEqual(group.forced_prompts, saved)
                    reloaded = bot.Bot(API, -100, None, None, None)
                    self.assertEqual(reloaded.forced_prompts, saved)
                    (confirmation,) = [
                        call.args[2]["text"]
                        for call in self.request.call_args_list
                        if call.args[1] in ("sendMessage", "editMessageText")
                    ]
                    self.assertIn(self.tr("forced_saved"), confirmation)
                    self.assertNotIn(ALICE, prompts.pending)

    def test_damaged_owner_file_never_reopens_registration(self):
        damaged = [b"", b"{", b"\xff", b"[]", b"{}", b"null", b"[" * 100000] + [
            json.dumps({"owner_id": value}).encode()
            for value in (None, True, "7", 0, -7, 7.0)
        ]
        for content in damaged:
            with self.subTest(content=content[:20]):
                self.path.write_bytes(content)
                self.host.truncate(0)
                self.registration = self.start()
                self.assertEqual(self.codes(), [])
                self.assertIn(self.path.name, self.host.getvalue())
                self.assertFalse(self.registration.is_owner(ALICE))
                self.assertEqual(
                    self.say("/start 22222222"),
                    (True, self.tr("owner_code_invalid")),
                )
                self.assertTrue(self.tap_new_code())
                self.assertEqual(self.codes(), [])
                self.assertEqual(self.path.read_bytes(), content)
        if os.name != "nt":  # Creating links on Windows can require extra rights.
            self.path.unlink()
            self.path.symlink_to(self.path.with_name("missing"))
            self.host.truncate(0)
            self.start()
            self.assertEqual(self.codes(), [])
        self.path.unlink()
        self.path.write_text('{"owner_id": 7}')
        with patch.object(Path, "read_bytes", side_effect=PermissionError):
            self.start()
        self.assertEqual(self.codes(), [])

    def test_failed_save_keeps_registration_closed_to_that_code(self):
        (code,) = self.codes()
        with (
            patch.object(owner, "atomic_new", side_effect=OSError(28, "No space")),
            self.assertLogs(level="WARNING") as logs,
        ):
            self.assertEqual(self.say(code), (True, self.tr("owner_save_failed")))
        self.assertNotIn(code, "".join(logs.output))
        self.assertFalse(self.registration.is_owner(ALICE))
        self.assertEqual(self.say(code), (True, self.tr("owner_code_invalid")))
        self.assertEqual(
            self.say(self.codes()[-1]), (True, self.tr("owner_registered"))
        )

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_existing_owner_file_is_restricted_to_the_bot_user(self):
        self.path.write_text('{"owner_id": 7}')
        self.path.chmod(0o644)
        with patch.object(
            Path, "chmod", side_effect=PermissionError(errno.EPERM, "not the owner")
        ):
            registration = self.start()
        self.assertFalse(registration.is_owner(ALICE))
        self.assertFalse(registration.available)
        self.assertTrue(self.start().is_owner(ALICE))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_owner_and_configured_admins_still_need_group_administration(self):
        self.say(self.codes()[0])
        setup = TelegramSetup(
            API,
            self.request,
            Mock(),
            Mock(),
            self.path.parent,
            Mock(),
            self.registration.is_owner,
        )
        self.addCleanup(setup.executor.shutdown)
        group = Mock()
        for user, admin, allowed in (
            (ALICE, True, True),
            (ALICE, False, False),
            (42, True, False),  # A removed setting has no effect.
            (42, False, False),
            (BOB, True, False),
            (None, True, False),
        ):
            group.is_admin.return_value = admin
            with (
                self.subTest(user=user, admin=admin),
                patch.dict(os.environ, {"TELECOMFY_SETUP_ADMINS": "42"}),
            ):
                self.assertEqual(
                    setup.allowed(StartRequest(group, {}, {}, user)), allowed
                )

    def test_poll_loop_registers_once_and_keeps_the_code_out_of_logs(self):
        root, stop, routed, replies, edits = self.path.parent, [], [], [], []

        def telegram(api, method, fields=None, **kwargs):
            if method == "getMe":
                return {"result": {"username": "test_bot", "id": 9}}
            if method == "getWebhookInfo":
                return {"result": {"url": ""}}
            if method == "sendMessage":
                replies.append(fields)
                return {"result": {"message_id": len(replies)}}
            if method == "editMessageText":
                edits.append(fields)
            if method != "getUpdates":
                return {"result": True}
            if fields["offset"] == 0:
                code = self.codes()[-1]
                group = {"id": -100, "type": "supergroup", "is_forum": True}
                updates = (
                    self.message(code, chat=group),
                    self.message(f"/start {code}"),
                    {
                        "callback_query": {
                            "id": "language",
                            "from": {"id": ALICE, "language_code": "zh-Hant"},
                            "data": bot.OWNER_LANGUAGE_CALLBACK + "ja",
                            "message": {
                                "chat": {"id": ALICE, "type": "private"},
                                "message_id": 2,
                            },
                        }
                    },
                    self.message(code, BOB),
                )
                return {
                    "result": [
                        {"update_id": number, **update}
                        for number, update in enumerate(updates, 1)
                    ]
                }
            stop[0]()
            return {"result": []}

        with (
            patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "TEST"}),
            bot_files(root),
            patch.object(bot, "ROOMS_FILE", root / "rooms.json"),
            patch.object(bot, "comfy_configured", return_value=False),
            patch.object(bot, "startup_issues", return_value=[]),
            patch.object(bot, "telegram_request", side_effect=telegram),
            patch.object(
                bot,
                "handle_update",
                side_effect=lambda update, *_: routed.append(update["message"]["chat"]),
            ),
            patch.object(bot.signal, "signal", lambda _, handler: stop.append(handler)),
            contextlib.redirect_stdout(self.host),
            self.assertLogs(level="DEBUG") as logs,
        ):
            for start in range(2):
                bot.main()
                stop.clear()
        self.assertEqual(len(self.codes()), 2, "setUp and the first main() print one")
        self.assertEqual(json.loads(self.path.read_text()), {"owner_id": ALICE})
        self.assertEqual([chat["id"] for chat in routed], [-100, -100])
        self.assertEqual(replies[0]["text"], self.tr("owner_registered"))
        self.assertNotIn("reply_markup", replies[0])
        self.assertIn(self.tr("group_join_next"), replies[1]["text"])
        rows = replies[1]["reply_markup"]["inline_keyboard"]
        self.assertIn(
            self.tr("group_join_choose"), [key["text"] for row in rows for key in row]
        )
        self.assertEqual(edits[0]["text"], translate("ja", "group_join_next"))
        labels = [
            key["text"]
            for row in edits[0]["reply_markup"]["inline_keyboard"]
            for key in row
        ]
        self.assertIn("グループを追加", labels)
        self.assertIn("全グループの強制プロンプト", labels)
        for code in self.codes():
            self.assertNotIn(
                code, "".join(logs.output + [reply["text"] for reply in replies])
            )

    def test_replies_use_the_telegram_language(self):
        for code, language in (
            ("zh-hans", "zh-Hans"),
            ("zh-CN", "zh-Hans"),
            ("zh-TW", "zh-Hant"),
            ("zh", "zh-Hant"),
            ("ja", "ja"),
            ("en-GB", "en"),
            ("fr", "en"),
            (None, "en"),
        ):
            self.assertIn(language, LANGUAGES)
            with self.subTest(code=code):
                sender = {"id": ALICE, "language_code": code}
                self.assertEqual(
                    self.say("/start x", **{"from": sender})[1]
                    in (
                        translate(language, "owner_code_invalid"),
                        translate(language, "owner_code_replaced"),
                    ),
                    True,
                )


if __name__ == "__main__":
    unittest.main()
