import io
import json
import os
import signal
import tempfile
import unittest
from concurrent.futures import Future
from contextlib import ExitStack, nullcontext, redirect_stdout
from pathlib import Path
from queue import SimpleQueue
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import tests
from tests.fake_telegram import FakeTransport

from app import main
from app.chat import group_access, private_prompts
from app.chat.bot import Bot
from app.chat.group_join import GROUP_REQUEST_ID, PICK_GROUP, GroupJoin, join_link
from app.comfy import state
from app.comfy.idle import IdleTimer
from app.messaging import telegram_api
from app.setup import first_start
from app.setup.owner import OwnerRegistration
from app.setup.token_screen import BotIdentity
from app.translations import translate

OWNER = 81
GROUP = -193408
BOT = 82
API = "https://telegram.invalid/botTEST"
PREFIX = group_access.CALLBACK


class GroupAccessTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.owner_file = self.root / "owner.local.json"
        self.choice = self.root / group_access.FILE
        self.clock = 100
        self.open = True
        self.profile_override = []
        self.failures = []
        self.tag_error = None
        self.calls = []
        self.chat = {}
        self.message_id = 100
        self.probe = lambda: []
        self.stack.enter_context(
            patch.multiple(
                state,
                DATA=self.root,
                DIRECTORY=self.root,
                ROOMS_FILE=self.root / "rooms.json",
            )
        )
        self.stack.enter_context(
            patch.object(
                group_access,
                "time",
                SimpleNamespace(monotonic=lambda: self.clock, sleep=self.sleep),
            )
        )
        self.stack.enter_context(
            patch.object(
                telegram_api, "_active_transport", FakeTransport(self.telegram)
            )
        )
        self.stack.enter_context(patch.object(main, "telegram_transport", nullcontext))
        self.host = self.stack.enter_context(redirect_stdout(io.StringIO()))

    def sleep(self, seconds):
        self.clock += seconds

    def telegram(self, url, fields, **kwargs):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, fields))
        if method == "setMySettings":
            self.assertEqual(fields.keys(), {"can_join_groups"})
            self.assertIs(type(fields["can_join_groups"]), bool)
            if self.failures:
                raise self.failures.pop(0)
            self.open = fields["can_join_groups"]
        elif method == "getMe":
            reported = (
                self.profile_override.pop(0) if self.profile_override else self.open
            )
            return {
                "result": {
                    "id": BOT,
                    "username": "test_bot",
                    "can_join_groups": reported,
                }
            }
        elif method == "getWebhookInfo":
            return {"result": {"url": ""}}
        elif method == "getUpdates":
            return {"result": self.probe()}
        elif method == "getChat":
            return {"result": {"id": GROUP, "type": "supergroup", "is_forum": True}}
        elif method == "getChatMember":
            return {
                "result": {
                    "status": "administrator",
                    "can_manage_topics": True,
                    "can_delete_messages": True,
                    "can_manage_tags": True,
                }
            }
        elif method == "setChatMemberTag" and self.tag_error:
            raise self.tag_error
        elif method == "sendMessage":
            self.message_id += 1
            if fields["chat_id"] == OWNER:
                self.chat[self.message_id] = fields
            return {"result": {"message_id": self.message_id}}
        elif method == "editMessageText" and fields["chat_id"] == OWNER:
            self.assertIn(fields["message_id"], self.chat)
            self.chat[fields["message_id"]] = fields
        elif method == "deleteMessage" and fields["chat_id"] == OWNER:
            self.chat.pop(fields["message_id"], None)
        elif method == "deleteMessages" and fields["chat_id"] == OWNER:
            for message_id in fields["message_ids"]:
                self.chat.pop(message_id, None)
        return {"result": True}

    def changes(self):
        return [fields["can_join_groups"] for fields in self.fields("setMySettings")]

    def fields(self, method):
        return [fields for name, fields in self.calls if name == method]

    def poll(self, *, new_token=False, stop_after=2):
        stop = None
        polls = 0

        def signal_handler(number, handler):
            nonlocal stop
            if number == signal.SIGTERM:
                stop = handler

        def probe():
            nonlocal polls
            polls += 1
            if polls == 1:
                self.clock += group_access.RETRY
            if polls == stop_after:
                stop()
            return []

        def save_token(*_args, **_kwargs):
            (self.root / ".env").write_text("TELEGRAM_BOT_TOKEN=TEST\n")
            return "TEST", BotIdentity("test_bot", "Test Bot")

        def private_guide(*_args):
            self.assertEqual(self.changes(), [False])

        self.probe = probe
        with (
            patch.object(main.signal, "signal", side_effect=signal_handler),
            patch.object(main, "comfy_configured", return_value=False),
            patch.object(main, "startup_issues", return_value=[]),
            patch.object(main, "next_steps", return_value=[]),
            patch.object(main, "interactive_terminal", return_value=new_token),
            patch.object(main, "can_draw", return_value=False),
            patch.object(main, "check_token_permissions"),
            patch.object(first_start, "keyboard", nullcontext),
            patch.object(first_start, "current_actor", return_value=None),
            patch.object(first_start, "ask_language", return_value="en"),
            patch.object(main, "select_host_comfy", return_value=(None, None)),
            patch.object(first_start, "ask_token", side_effect=save_token),
            patch.object(first_start, "ask_private", side_effect=private_guide) as page,
            patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "" if new_token else "TEST"}),
        ):
            main.run_bot_session(lambda: None)
        self.assertEqual(page.call_count, int(new_token))

    def menus(self, *, owner=True):
        if owner:
            self.owner_file.write_text(json.dumps({"owner_id": OWNER}))
        request = telegram_api.request
        self.access = main.group_access(API)
        self.access.connected({"can_join_groups": self.open}, eligible=not owner)
        self.registration = OwnerRegistration(API, request, self.owner_file)
        self.registration.open("test_bot")
        self.registration.languages.choose(OWNER, "en")
        self.private = private_prompts.PrivatePromptSettings(
            API, {}, None, self.registration.is_owner, registration=self.registration
        )
        self.setup = SimpleNamespace(
            is_owner=self.registration.is_owner,
            pending=lambda _: (),
            installs_elsewhere=lambda _: False,
            begin=Mock(),
        )
        self.join = GroupJoin(
            API,
            request,
            "test_bot",
            BOT,
            {},
            lambda _: SimpleNamespace(),
            self.setup,
            menu=self.private.menu,
            languages=self.registration.languages,
            access=self.access,
        )
        self.private.group_join = self.join

    def dispatch(self, update):
        def registered(*args):
            self.access.registered()
            self.private.registered(*args)

        if not self.join.handle_update(update) and not self.registration.handle_update(
            update, on_registered=registered
        ):
            self.private.handle_update(update)

    def message(self, text=None, **fields):
        self.message_id += 1
        self.chat[self.message_id] = text
        self.dispatch(
            {
                "message": {
                    "message_id": self.message_id,
                    "chat": {"id": OWNER, "type": "private"},
                    "from": {"id": OWNER, "language_code": "en"},
                    "text": text,
                    **fields,
                }
            }
        )

    def press(self, data, user=OWNER, *, message_id=None):
        self.dispatch(
            {
                "callback_query": {
                    "id": "test",
                    "from": {"id": user, "language_code": "en"},
                    "data": data,
                    "message": {
                        "chat": {"id": user, "type": "private"},
                        "message_id": message_id or self.menu_id(),
                    },
                }
            }
        )

    def menu_id(self):
        return self.private.menu.current[OWNER]

    def menu_text(self):
        return self.chat[self.menu_id()]["text"]

    def labels(self):
        return [
            button["text"]
            for row in self.chat[self.menu_id()]["reply_markup"]["inline_keyboard"]
            for button in row
        ]

    def test_first_setup_and_retry_leave_existing_hosts_alone(self):
        self.failures = [OSError("test outage")]
        with self.assertLogs(level="INFO") as logs:
            self.poll(new_token=True)
        self.assertEqual(self.changes(), [False, False])
        self.assertLess(
            [method for method, _ in self.calls].index("setMySettings"),
            [method for method, _ in self.calls].index("getMe"),
        )
        self.assertEqual(
            json.loads(self.choice.read_text()),
            {"bot": "TEST", "open": False, "asked": False},
        )
        self.assertIn(
            "Group access closed (first setup): failed", "\n".join(logs.output)
        )
        self.assertIn(
            "Group access closed (first setup): succeeded", "\n".join(logs.output)
        )

        self.choice.unlink()
        self.calls.clear()
        self.open = True
        self.poll()
        self.assertEqual(self.changes(), [False])
        self.assertTrue(self.fields("getMe"))

        for owner, enabled in ((True, False), (False, True)):
            with self.subTest(owner=owner, enabled=enabled):
                self.choice.write_text('{"open": 0, "asked": false}')
                self.calls.clear()
                self.open = True
                if owner:
                    self.owner_file.write_text(json.dumps({"owner_id": OWNER}))
                else:
                    self.owner_file.unlink()
                if enabled:
                    (self.root / f"rooms.{GROUP}.json").write_text(
                        '{"initialized": true}'
                    )
                self.poll()
                self.assertEqual(self.changes(), [])
                self.assertEqual(self.choice.read_text(), '{"open": 0, "asked": false}')

    def test_owner_adds_a_group_then_closes_on_join_timeout_or_restart(self):
        self.choice.write_text('{"bot": "TEST", "open": false, "asked": false}')
        self.open = False
        self.menus()
        self.message("/settings")
        self.assertNotIn(join_link("test_bot"), str(self.chat))
        self.failures = [OSError("test outage")]
        self.press(PICK_GROUP)
        self.assertIn(translate("en", "group_access_network"), self.menu_text())
        self.assertNotIn(join_link("test_bot"), str(self.chat))

        self.press(PICK_GROUP)
        self.assertTrue(self.open)
        self.assertIn(join_link("test_bot"), str(self.chat))
        keyboard = self.fields("sendMessage")[-1]["reply_markup"]["keyboard"]
        rights = keyboard[0][0]["request_chat"]["bot_administrator_rights"]
        for key in (
            "pin_messages",
            "post_messages",
            "edit_messages",
            "manage_direct_messages",
            "send_welcome_messages",
        ):
            self.assertIs(rights[f"can_{key}"], False)
        self.assertNotIn("can_manage_tags", rights)
        self.assertIn("+manage_tags", join_link("test_bot"))
        pending = "Adding to groups: open, retrying"
        self.message("/settings")
        self.assertIn("Who can add the Bot: Only me", self.labels())
        self.failures = [OSError("test outage")]
        with self.assertLogs(level="INFO") as logs:
            self.message(
                "", chat_shared={"chat_id": GROUP, "request_id": GROUP_REQUEST_ID}
            )
            self.access.tick()
            self.message("/settings")
            self.assertIn(pending, self.labels())
            self.clock += group_access.RETRY
            self.access.tick()
            self.access.tick()
        self.setup.begin.assert_called_once()
        self.assertFalse(self.open)
        self.assertIn("group 1: received chat_shared", "\n".join(logs.output))
        self.assertIn(
            "Group access closed (group joined): succeeded", "\n".join(logs.output)
        )
        self.press(PICK_GROUP)
        self.clock += group_access.WINDOW - 1
        self.access.tick()
        self.assertTrue(self.open)
        self.assertEqual(self.access.poll_timeout(), 1)
        self.message("/settings")
        self.assertIn("Who can add the Bot: Only me", self.labels())
        self.failures = [OSError("test outage")]
        self.clock += 1
        self.access.tick()
        self.access.tick()
        self.message("/settings")
        self.assertIn(pending, self.labels())
        self.clock += group_access.RETRY
        self.access.tick()
        self.access.tick()
        self.assertFalse(self.open)
        self.assertIn(pending, self.labels())
        self.message("/settings")
        self.assertIn("Who can add the Bot: Only me", self.labels())
        self.press(PICK_GROUP)
        self.assertTrue(self.open)
        self.profile_override = [False]
        self.poll(stop_after=4)
        self.assertFalse(self.open)
        self.assertEqual(
            self.changes(), [True, True, False, False, True, False, False, True, False]
        )

    def test_owner_menu_shows_pending_close_between_and_during_retries(self):
        self.choice.write_text('{"bot": "TEST", "open": false, "asked": false}')
        self.failures = [HTTPError(API, 400, "rejected", {}, io.BytesIO())]
        self.menus()
        self.assertIs(self.access.actual, True)
        pending = "Adding to groups: open, retrying"
        self.message("/settings")
        self.assertIn(pending, self.labels())

        self.private.show_groups(OWNER + 1, "en")
        visitor_menu = self.fields("sendMessage")[-1]
        self.assertEqual(visitor_menu["chat_id"], OWNER + 1)
        self.assertNotIn(PREFIX + "toggle", str(visitor_menu.get("reply_markup")))

        self.press(PREFIX + "toggle")
        self.assertEqual(self.labels(), ["No", "Hell no", "Yes"])
        self.press(PREFIX + "yes")
        self.assertEqual(self.labels(), ["Absolutely sure", "No", "Definitely No"])
        self.assertEqual(self.changes(), [False])

        future = Future()
        self.access.submit = Mock(return_value=future)
        self.clock += group_access.RETRY
        self.access.tick()
        self.assertIsNone(self.access.retry)
        self.message("/settings")
        self.assertIn(pending, self.labels())
        future.set_exception(OSError("test outage"))
        self.access.tick()
        self.assertIsNone(self.access.actual)
        self.message("/settings")
        self.assertIn(pending, self.labels())

    def test_shutdown_closes_group_access_before_images_finish_and_retries(self):
        self.owner_file.write_text(json.dumps({"owner_id": OWNER}))
        self.choice.write_text('{"bot": "TEST", "open": false, "asked": false}')
        self.open = False
        idle = IdleTimer(10)
        image = Future()
        image.set_running_or_notify_cancel()
        idle.jobs.append(image)
        at_image_completion = []

        def finish_image(_delay):
            at_image_completion.extend(self.changes())
            image.set_result(None)

        def stop():
            self.probe = lambda: []
            self.assertTrue(self.open)
            self.failures = [HTTPError(API, 500, "test outage", {}, io.BytesIO())]
            register.call_args.args[1]()
            return []

        updates = iter(
            [
                [
                    {
                        "update_id": 1,
                        "message": {
                            "message_id": 1,
                            "chat": {"id": OWNER, "type": "private"},
                            "from": {"id": OWNER},
                            "text": "/settings",
                        },
                    }
                ],
                [
                    {
                        "update_id": 2,
                        "callback_query": {
                            "id": "pick",
                            "from": {"id": OWNER},
                            "data": PICK_GROUP,
                            "message": {
                                "chat": {"id": OWNER, "type": "private"},
                                "message_id": 101,
                            },
                        },
                    }
                ],
            ]
        )
        self.probe = lambda: next(updates, None) or stop()
        with (
            patch.object(main.signal, "signal") as register,
            patch.object(main, "comfy_configured", return_value=False),
            patch.object(main, "time", SimpleNamespace(sleep=finish_image)),
            ExitStack() as workers,
        ):
            main.poll_bot(API, idle, workers)
        self.assertEqual(at_image_completion, [True, False])
        self.assertEqual(self.changes(), [True, False, False])
        self.assertFalse(self.open)

    def test_permanent_access_requires_both_owner_confirmations(self):
        self.choice.write_text('{"bot": "TEST", "open": false, "asked": false}')
        self.open = False
        self.menus()
        self.message("/start")
        original = self.menu_id()
        self.press(PREFIX + "sure")
        self.press(PREFIX + "toggle", user=OWNER + 1)
        self.assertEqual(self.changes(), [])

        def assert_one_button_per_row():
            keyboard = self.chat[self.menu_id()]["reply_markup"]["inline_keyboard"]
            self.assertEqual([len(row) for row in keyboard], [1, 1, 1])

        for second in (False, True):
            self.press(PREFIX + "toggle")
            self.assertEqual(self.labels(), ["No", "Hell no", "Yes"])
            assert_one_button_per_row()
            if second:
                self.press(PREFIX + "yes")
                self.assertEqual(
                    self.labels(), ["Absolutely sure", "No", "Definitely No"]
                )
                assert_one_button_per_row()
            self.press(PREFIX + "cancel")
            self.press(PREFIX + "sure")
            self.assertEqual(self.changes(), [])
        self.press(PREFIX + "toggle")
        self.press(PREFIX + "yes")
        self.assertEqual(self.changes(), [])
        self.press(PREFIX + "sure")
        self.assertTrue(self.open)
        self.assertEqual(self.menu_id(), original)
        self.assertEqual(
            json.loads(self.choice.read_text()),
            {"bot": "TEST", "open": True, "asked": True},
        )
        self.press(PICK_GROUP)
        self.assertEqual(self.changes(), [True])
        self.press(PREFIX + "toggle")
        self.assertFalse(self.open)
        self.assertEqual(self.changes(), [True, False])

    def test_registration_and_commands_leave_only_the_current_menu(self):
        self.failures = [OSError("test outage")]
        self.menus(owner=False)
        self.registration.deadlines = (0, 0)
        other = self.message_id + 1  # It can be a word, so it is not removed.
        self.message("ABCDEFGH")
        expired = self.fields("sendMessage")[-1]
        self.assertIn("owner:new", str(expired["reply_markup"]))
        retry_message = self.message_id
        self.press("owner:new", message_id=retry_message)
        self.press("owner:new", message_id=retry_message)
        self.assertEqual(len(self.fields("sendMessage")), 1)
        self.assertEqual(
            [edit["message_id"] for edit in self.fields("editMessageText")],
            [retry_message] * 2,
        )
        self.message(f"/start {self.registration.code}")
        self.access.tick()
        self.assertEqual(self.changes(), [False, False])
        self.assertEqual(list(self.chat), [other, self.menu_id()])
        for command in ("/start", "/settings"):
            self.message(command)
            self.assertEqual(list(self.chat), [other, self.menu_id()])

    def test_activation_and_language_change_tag_only_the_bot(self):
        access = main.group_access(API)
        group = Bot(API, GROUP, IdleTimer(10), None, SimpleQueue())
        group.bot_id = BOT
        group.initialized = True
        group.update_member_tag = access.tag
        access.sources[GROUP] = "button"

        def change(language):
            data = f"lang:{language}"
            group.handle_callback(
                {
                    "id": "lang",
                    "data": data,
                    "from": {"id": OWNER},
                    "message": {
                        "message_id": 9,
                        "reply_markup": {
                            "inline_keyboard": [[{"callback_data": data}]],
                        },
                    },
                }
            )

        with self.assertLogs(level="INFO") as logs:
            access.activated(group)
            change("zh-Hant")
            self.tag_error = HTTPError(
                API,
                400,
                "rejected",
                {},
                io.BytesIO(
                    b'{"description":"Bad Request: not enough rights to manage tags"}'
                ),
            )
            change("ja")
            change("ja")
            self.tag_error = HTTPError(
                API,
                403,
                "rejected",
                {},
                io.BytesIO(b'{"description":"Forbidden: Secret group -193408"}'),
            )
            change("en")
        self.assertEqual(group.language, "en")
        self.assertEqual(
            self.fields("setChatMemberTag"),
            [
                {"chat_id": GROUP, "user_id": BOT, "tag": "TeleChant"},
                {"chat_id": GROUP, "user_id": BOT, "tag": "テレチャント"},
                {"chat_id": GROUP, "user_id": BOT, "tag": "TeleChant"},
            ],
        )
        log = "\n".join(logs.output)
        self.assertIn("group 1: activated via button", log)
        self.assertIn("can_manage_tags", log)
        self.assertIn(
            "group 1: bot tag failed (bad request: not enough rights to manage tags)",
            log,
        )
        self.assertNotIn(str(GROUP), log)
        self.assertNotIn("Secret group", log)
        self.assertIn("group 1: bot tag failed (403)", log)
