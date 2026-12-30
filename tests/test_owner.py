import contextlib
import io
import json
import os
import re
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.bot_files import bot_files
import bot
import owner
from telegram_setup import StartRequest, TelegramSetup
from translations import translate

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

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_existing_owner_file_is_restricted_to_the_bot_user(self):
        self.path.write_text('{"owner_id": 7}')
        self.path.chmod(0o644)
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


if __name__ == "__main__":
    unittest.main()
