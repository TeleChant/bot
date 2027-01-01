import io
import json
import os
import signal
import tempfile
import unittest
from concurrent.futures import Future
from contextlib import ExitStack, nullcontext, redirect_stdout
from copy import deepcopy
from pathlib import Path
from queue import SimpleQueue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from PIL import Image

import tests
from tests.fake_telegram import FakeTransport

from app import main
from app.chat import access_animation, general_access, group_access, private_prompts
from app.chat.bot import Bot
from app.chat.group_join import GROUP_REQUEST_ID, PICK_GROUP, GroupJoin, join_link
from app.chat.panels import NEGATIVE, SETTINGS, STATUS
from app.comfy import state
from app.comfy.idle import IdleTimer
from app.host.host_screen import change_character, current_actor
from app.host.playback import Actions
from app.messaging.errors import RequestNotSent
from app.messaging import telegram_api
from app.paths import ASSETS
from app.setup import first_start, telegram_setup
from app.setup.owner import OwnerRegistration
from app.setup.token_screen import BotIdentity
from app.translations import translate

OWNER = 81
GROUP = -193408
BOT = 82
API = "https://telegram.invalid/botTEST"
PREFIX = group_access.CALLBACK
GENERAL = general_access.CALLBACK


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
        self.menu_send_error = None
        self.text_edit_error = None
        self.animation = lambda *_: None
        self.calls = []
        self.chat = {}
        self.forum = {}
        self.send_failure = None
        self.general_edit_errors = []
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
            return {
                "result": {
                    "id": fields["chat_id"],
                    "type": "supergroup",
                    "is_forum": True,
                }
            }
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
        elif method == "createForumTopic":
            self.message_id += 1
            return {"result": {"message_thread_id": self.message_id}}
        elif method == "sendMessage":
            if fields["chat_id"] == OWNER and self.menu_send_error:
                raise self.menu_send_error()
            if self.send_failure and fields["text"] == self.send_failure[0]:
                _, error = self.send_failure
                self.send_failure = None
                raise error
            self.message_id += 1
            if fields["chat_id"] == OWNER:
                self.chat[self.message_id] = fields
            elif self.is_general_question(fields):
                self.forum[self.message_id] = fields
            return {"result": {"message_id": self.message_id}}
        elif method.startswith("editMessage") and (
            fields["chat_id"] == OWNER or fields["message_id"] in self.forum
        ):
            messages = self.chat if fields["chat_id"] == OWNER else self.forum
            if (
                method == "editMessageText"
                and fields["chat_id"] == OWNER
                and self.text_edit_error
            ):
                raise self.text_edit_error()
            if (
                messages is self.forum
                and method in ("editMessageText", "editMessageCaption")
                and self.general_edit_errors
            ):
                raise self.general_edit_errors.pop(0)
            message_id = fields["message_id"]
            if method == "editMessageMedia":
                self.assertEqual(
                    kwargs["limit"] if "file" in kwargs else kwargs["timeout"], 10
                )
                self.assertTrue(kwargs["background"])
                self.animation(fields, kwargs.get("file"))
            old = messages.get(message_id)
            if old is None or method == "editMessageText" and "caption" in old:
                raise HTTPError(url, 400, "no text to edit", {}, io.BytesIO())
            if method == "editMessageMedia":
                media = fields["media"]
                message = {
                    "caption": media["caption"],
                    "animation": {"file_id": f'gif:{media["caption"]}'},
                    "reply_markup": fields["reply_markup"],
                }
            elif method == "editMessageCaption":
                self.assertIn("caption", old)
                message = {**old, **fields}
            elif method == "editMessageReplyMarkup":
                message = {**old, "reply_markup": fields["reply_markup"]}
            else:
                message = fields
            messages[message_id] = message
            return {"result": message}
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

    @staticmethod
    def is_general_question(fields):
        return any(
            item.get("callback_data", "").startswith(GENERAL)
            for row in fields.get("reply_markup", {}).get("inline_keyboard", [])
            for item in row
        )

    def general_sends(self):
        return list(filter(self.is_general_question, self.fields("sendMessage")))

    def run_general(self, *steps):
        steps = iter(steps)
        stopping = main.PollStop()

        def build(*args):
            self.general = general_access.GeneralAccess(*args)
            return self.general

        def build_private(*args, **kwargs):
            self.poll_private = private_prompts.PrivatePromptSettings(*args, **kwargs)
            return self.poll_private

        def probe():
            step = next(steps, None)
            if step is None:
                self.drain_general_clips()
                stopping.set()
                return []
            return step()

        self.probe = probe
        with (
            ExitStack() as workers,
            patch.object(main, "comfy_configured", return_value=False),
            patch("app.chat.updates.comfy_configured", return_value=True),
            patch("app.chat.bot.panels.comfy_queue", return_value=None),
            patch("app.chat.bot.rooms.tag_workflow_configured", return_value=False),
            patch.object(
                state, "WORKFLOW", ASSETS / "examples/text-to-image-hires.json"
            ),
            patch.object(main, "can_draw", return_value=False),
            patch.object(
                telegram_setup.TelegramSetup,
                "check",
                telegram_setup.Groups.finish_activation,
            ),
            patch.object(telegram_setup.groups.time, "monotonic", lambda: self.clock),
            patch.object(access_animation, "gif", return_value=b"fake GIF"),
            patch.object(general_access, "monotonic", lambda: self.clock),
            patch.object(main, "GeneralAccess", side_effect=build),
            patch.object(main, "PrivatePromptSettings", side_effect=build_private),
            patch.object(
                access_animation.AccessAnimation,
                "start_clip",
                autospec=True,
                side_effect=access_animation.AccessAnimation.start_clip,
            ) as self.play_general,
        ):
            main._poll_bot(API, IdleTimer(10), workers, stopping=stopping)

    def observe_poll_setup(self, observe):
        tick = telegram_setup.TelegramSetup.tick

        def observe_tick(setup):
            observe()
            tick(setup)

        return patch.object(telegram_setup.TelegramSetup, "tick", observe_tick)

    def private_settings_update(self, update_id):
        return [
            {
                "update_id": update_id,
                "message": {
                    "chat": {"id": OWNER, "type": "private"},
                    "from": {"id": OWNER},
                    "message_id": update_id + 10,
                    "text": "/settings",
                },
            }
        ]

    def private_access_update(self, action, update_id):
        return self.private_callback_update(PREFIX + action, update_id)

    def private_callback_update(self, data, update_id):
        message_id = self.poll_private.menu.current[OWNER]
        return [
            {
                "update_id": update_id,
                "callback_query": {
                    "id": "private",
                    "from": {"id": OWNER},
                    "data": data,
                    "message": {
                        **deepcopy(self.chat[message_id]),
                        "chat": {"id": OWNER, "type": "private"},
                        "message_id": message_id,
                    },
                },
            }
        ]

    def advance_poll(self):
        self.clock += access_animation.RETRY
        return []

    def start_group(self, chat=GROUP, update_id=1):
        return [
            {
                "update_id": update_id,
                "message": {
                    "chat": {"id": chat, "type": "supergroup", "is_forum": True},
                    "from": {"id": OWNER},
                    "message_id": update_id + 10,
                    "text": "/start",
                },
            }
        ]

    def general_press(self, action, update_id, *, user=OWNER, anonymous=False):
        message_id, view = next(iter(self.forum.items()))
        return [
            {
                "update_id": update_id,
                "callback_query": {
                    "id": "general",
                    "from": {"id": user, "is_bot": anonymous},
                    "data": next(
                        item["callback_data"]
                        for row in view["reply_markup"]["inline_keyboard"]
                        for item in row
                        if item["callback_data"].startswith(f"{GENERAL}{action}:")
                    ),
                    "message": {
                        **deepcopy(view),
                        "chat": {"id": GROUP, "type": "supergroup", "is_forum": True},
                        "message_id": message_id,
                    },
                },
            }
        ]

    def general_setup(self, *, choice=True):
        self.owner_file.write_text(json.dumps({"owner_id": OWNER}))
        self.open = False
        if choice:
            self.choice.write_text(
                json.dumps({"bot": "TEST", "open": False, "asked": False})
            )

    def general_view(self):
        return next(iter(self.forum.values()))

    def finish_general_clip(self, action):
        self.drain_general_clips()
        self.assertEqual(self.play_general.call_args.args[3].action, action)

    def drain_general_clips(self):
        while uploads := [p.upload for p in self.general.prompts.values() if p.upload]:
            for upload in uploads:
                upload.future.result(timeout=3)
            self.general.tick()

    def test_only_first_group_gets_general_question_across_restarts(self):
        self.general_setup()
        language = "ja"
        registration = OwnerRegistration(API, telegram_api.request, self.owner_file)
        registration.languages.choose(OWNER, language)
        self.run_general(self.start_group, lambda: self.start_group(GROUP - 1, 2))
        [question] = self.general_sends()
        self.assertEqual(question["chat_id"], GROUP)
        self.assertNotIn("message_thread_id", question)
        self.assertEqual(question["text"], translate(language, "group_access_ask"))
        sends = self.fields("sendMessage")
        index = next(
            i
            for i, fields in enumerate(sends)
            if fields["text"] == translate(language, "choose_language")
        )
        self.assertLess(index, sends.index(question))
        self.assertEqual(json.loads(self.choice.read_text())["asked"], True)
        self.run_general(lambda: self.start_group(GROUP - 2, 3))
        self.assertEqual(self.general_sends(), [question])

    def test_poll_uses_owner_registration_for_an_existing_groups_power_button(self):
        panel_id, thread = 100, 8
        state.ROOMS_FILE.with_name(f"rooms.{GROUP}.json").write_text(
            json.dumps(
                {
                    "chat_id": GROUP,
                    "rooms": {STATUS: {"thread": thread, "panel": panel_id}},
                    "initialized": True,
                    "language": "en",
                }
            ),
            encoding="utf-8",
        )

        def press(update_id, actor):
            return [
                {
                    "update_id": update_id,
                    "callback_query": {
                        "id": "power",
                        "data": "power:off",
                        **actor,
                        "message": {
                            "chat": {
                                "id": GROUP,
                                "type": "supergroup",
                                "is_forum": True,
                            },
                            "message_id": panel_id,
                            "message_thread_id": thread,
                            "reply_markup": {
                                "inline_keyboard": [[{"callback_data": "power:off"}]]
                            },
                        },
                    },
                }
            ]

        def network(url, fields, **kwargs):
            if url.endswith("/getChatMember") and fields["user_id"] == OWNER:
                return {"result": {"status": "member"}}
            return self.telegram(url, fields, **kwargs)

        for registered in (False, True):
            with self.subTest(registered=registered):
                if registered:
                    self.general_setup()
                self.calls.clear()
                with (
                    patch.object(
                        telegram_api, "_active_transport", FakeTransport(network)
                    ),
                    patch.object(Bot, "handle_power", autospec=True) as power,
                ):
                    self.run_general(
                        lambda: press(1, {"from": {"id": OWNER}}),
                        lambda: press(2, {"from": "invalid"}),
                    )
                denial = translate("en", "power_owner_only")
                expected = {"callback_query_id": "power"}
                if registered:
                    [call] = power.call_args_list
                    group, action = call.args
                    self.assertEqual((group.chat_id, action), (GROUP, "off"))
                else:
                    power.assert_not_called()
                    expected["text"] = denial
                self.assertEqual(
                    self.fields("answerCallbackQuery"),
                    [expected, {"callback_query_id": "power", "text": denial}],
                )

    def test_existing_hosts_never_get_general_question(self):
        for legacy, choice in ((False, False), (False, True), (True, True)):
            with self.subTest(legacy=legacy, choice=choice):
                for saved in self.root.glob("rooms*.json"):
                    saved.unlink()
                self.choice.unlink(missing_ok=True)
                self.general_setup(choice=choice)
                old_group = GROUP - 9
                path = (
                    state.ROOMS_FILE
                    if legacy
                    else state.ROOMS_FILE.with_name(f"rooms.{old_group}.json")
                )
                path.write_text(
                    json.dumps(
                        {
                            "chat_id": old_group,
                            "rooms": {
                                SETTINGS: {"thread": 8},
                                STATUS: {"thread": None},
                                NEGATIVE: {"thread": 9},
                            },
                        }
                    )
                )
                self.run_general(self.start_group)
                self.run_general(lambda: self.start_group(GROUP - 1, 2))
                self.assertEqual(self.general_sends(), [])
                self.assertTrue(
                    state.ROOMS_FILE.with_name(f"rooms.{GROUP - 1}.json").is_file()
                )

    def test_owner_alone_can_open_with_both_general_buttons(self):
        self.general_setup()

        def reject_other():
            self.finish_general_clip("ask1")
            return self.general_press("yes", 2, user=OWNER + 10)

        def reject_anonymous():
            self.assertEqual(self.play_general.call_count, 1)
            self.assertEqual(
                self.fields("answerCallbackQuery")[-1]["text"],
                translate("en", "group_access_general_owner"),
            )
            return self.general_press("yes", 3, anonymous=True)

        def yes():
            self.assertEqual(self.play_general.call_count, 1)
            self.assertEqual(self.changes(), [])
            self.assertEqual(self.forum_labels(), ["No", "Hell no", "Yes"])
            return self.general_press("yes", 4)

        def sure():
            self.finish_general_clip("ask2")
            self.assertEqual(self.changes(), [])
            self.assertEqual(
                self.forum_labels(), ["Absolutely sure", "No", "Definitely No"]
            )
            return self.general_press("sure", 5)

        self.run_general(self.start_group, reject_other, reject_anonymous, yes, sure)
        self.assertEqual(self.play_general.call_args.args[3].action, "ask_yes")
        self.assertEqual(self.changes(), [True])
        self.assertTrue(json.loads(self.choice.read_text())["open"])
        self.assertEqual(
            self.general_view()["caption"], translate("en", "group_access_general_open")
        )
        self.assertEqual(self.forum_labels(), [])
        [message_id] = self.forum
        self.assertTrue(
            all(
                fields["message_id"] == message_id
                for fields in self.fields("editMessageMedia")
            )
        )
        self.assertFalse(
            any(
                fields["message_id"] == message_id
                for fields in self.fields("deleteMessage")
            )
        )

    def forum_labels(self):
        return [
            item["text"]
            for row in self.general_view()["reply_markup"]["inline_keyboard"]
            for item in row
        ]

    def test_general_no_on_either_question_closes_access(self):
        for second in (False, True):
            with self.subTest(second=second):
                for saved in self.root.glob("rooms*.json"):
                    saved.unlink()
                self.forum.clear()
                self.general_setup()
                access = main.group_access(API)

                def decline():
                    # Simulate the owner opening access from the private menu.
                    self.finish_general_clip("ask2" if second else "ask1")
                    self.assertIsNone(access.choose(True))
                    return self.general_press("decline" if second else "no", 3)

                steps = [self.start_group]
                if second:
                    steps.append(lambda: self.general_press("yes", 2))
                with patch.object(main, "group_access", return_value=access):
                    self.run_general(*steps, decline)
                self.assertEqual(self.play_general.call_args.args[3].action, "ask_no")
                self.assertEqual(self.changes()[-2:], [True, False])
                self.assertEqual(
                    self.general_view()["caption"],
                    translate("en", "group_access_general_closed"),
                )
                self.assertEqual(self.forum_labels(), [])
                self.assertFalse(json.loads(self.choice.read_text())["open"])

    def test_general_second_question_restarts_after_restart(self):
        self.general_setup()
        self.run_general(self.start_group, lambda: self.general_press("yes", 2))
        self.assertNotIn("result", json.loads(self.choice.read_text()))
        self.run_general(lambda: self.general_press("sure", 3))
        self.assertEqual(self.changes(), [])
        self.assertEqual(self.forum_labels(), ["No", "Hell no", "Yes"])
        self.assertEqual(len(self.general_sends()), 1)
        self.run_general(
            lambda: self.general_press("yes", 4), lambda: self.general_press("sure", 5)
        )
        self.assertEqual(self.changes(), [True])

    def test_general_choice_change_invalidates_old_sure_and_errors_reset(self):
        self.general_setup()
        access = main.group_access(API)

        def change_privately():
            self.assertIsNone(access.choose(True))
            self.assertIsNone(access.choose(False))
            return self.general_press("sure", 3)

        def try_again():
            self.assertEqual(self.changes(), [True, False])
            return self.general_press("yes", 4)

        def fail():
            self.failures.append(OSError("offline"))
            return self.general_press("sure", 5)

        def after_error():
            view = self.general_view()
            self.assertIn(
                translate("en", "group_access_network"),
                view.get("caption", view.get("text")),
            )
            self.assertEqual(self.forum_labels(), ["No", "Hell no", "Yes"])
            self.assertFalse(self.open)
            return self.general_press("yes", 6)

        with patch.object(main, "group_access", return_value=access):
            self.run_general(
                self.start_group,
                lambda: self.general_press("yes", 2),
                change_privately,
                try_again,
                fail,
                after_error,
                lambda: self.general_press("sure", 7),
            )
        self.assert_general_result(True)

    def test_access_answers_invalidate_both_chats_and_keep_general_result_current(self):
        self.general_setup()
        self.menus()
        self.message("/settings")
        general_result_clips = []

        def private_second_question():
            self.press(PREFIX + "toggle")
            self.assertEqual(self.labels(), ["No", "Hell no", "Yes"])
            self.press(PREFIX + "yes")
            self.assertEqual(self.labels(), ["Absolutely sure", "No", "Definitely No"])

        def private_no():
            self.finish_general_clip("ask2")
            private_second_question()
            other = OWNER + 5
            self.private.menu.current[other] = 900
            answers = self.access.answers
            self.press(PREFIX + "cancel", user=other, message_id=899)
            self.assertEqual(self.access.answers, answers)
            self.press(PREFIX + "cancel")
            return self.general_press("sure", 3)

        def general_no():
            self.finish_general_clip("ask1")
            self.assertEqual(self.forum_labels(), ["No", "Hell no", "Yes"])
            self.assertEqual(self.changes(), [])
            private_second_question()
            return self.general_press("no", 4)

        def check_closed():
            self.finish_general_clip("ask_no")
            self.assert_general_result(False)
            self.press(PREFIX + "sure")
            self.assertEqual(self.changes(), [])
            return []

        def private_open():
            self.assert_general_result(False)
            general_result_clips.append(len(self.fields("editMessageMedia")))
            private_second_question()
            self.press(PREFIX + "sure")
            return []

        def private_close():
            self.assert_general_result(True)
            self.press(PREFIX + "toggle")
            return []

        with patch.object(main, "group_access", return_value=self.access):
            self.run_general(
                self.start_group,
                lambda: self.general_press("yes", 2),
                private_no,
                general_no,
                check_closed,
            )
        [message_id] = self.forum
        self.assertEqual(
            json.loads(self.choice.read_text())["result"], [GROUP, message_id]
        )
        self.menus()
        self.message("/settings")
        with patch.object(main, "group_access", return_value=self.access):
            self.run_general(private_open, private_close)
        self.assertEqual(self.changes(), [True, False])
        self.assert_general_result(False)
        self.assertEqual(
            json.loads(self.choice.read_text())["result"], [GROUP, message_id]
        )
        self.assertEqual(len(self.fields("editMessageMedia")), general_result_clips[0])

    def test_general_result_shows_rejected_temporary_close_until_retry_succeeds(self):
        self.general_setup()
        access = group_access.GroupAccess(API, telegram_api.request, self.choice)

        def reject_close():
            self.finish_general_clip("ask_no")
            self.assertIsNone(access.open_for_group())
            self.failures.append(
                HTTPError(API, 403, "close rejected", {}, io.BytesIO(b"{}"))
            )
            access.close_window("group joined")
            self.assertTrue(access.closing_pending)
            return []

        def before_retry():
            self.assertTrue(self.open)
            self.assertEqual(
                self.general_view()["caption"],
                translate("en", "group_access_closing_pending"),
            )
            self.assertEqual(self.forum_labels(), [])
            self.clock += group_access.RETRY
            return []

        with patch.object(main, "group_access", return_value=access):
            self.run_general(
                self.start_group,
                lambda: self.general_press("no", 2),
                reject_close,
                before_retry,
            )
        self.assertEqual(self.changes(), [True, False, False])
        self.assert_general_result(False)

    def test_missing_or_malformed_general_result_preserves_owner_choice(self):
        for extra in (
            {},
            {"result": None},
            {"result": {"chat": GROUP, "message": 17}},
            {"result": [GROUP]},
            {"result": [str(GROUP), 17]},
            {"result": [GROUP, True]},
            {"result": [GROUP, 0]},
        ):
            with self.subTest(extra=extra):
                self.general_setup()
                self.open = True
                choice = {"bot": "TEST", "open": True, "asked": False, **extra}
                self.choice.write_text(json.dumps(choice))
                self.run_general()
                self.assertEqual(self.general.prompts, {})
                self.assertIs(self.general.access.preferred, True)
                self.assertIs(self.general.access.choice["asked"], False)
                self.assertEqual(json.loads(self.choice.read_text()), choice)

    def test_general_animation_failure_keeps_text(self):
        self.general_setup()

        def reject_clip(*_):
            raise ValueError("bad clip")

        self.animation = reject_clip

        def answer():
            self.finish_general_clip("ask1")
            self.assertIn("text", self.general_view())
            return self.general_press("no", 2)

        self.run_general(self.start_group, answer)
        self.assertIn("text", self.general_view())
        self.assertEqual(self.forum_labels(), [])

    def test_general_send_or_save_failure_is_never_retried(self):
        for fail_send in (True, False):
            with self.subTest(fail_send=fail_send):
                for saved in self.root.glob("rooms*.json"):
                    saved.unlink()
                self.calls.clear()
                self.general_setup()
                if fail_send:
                    self.send_failure = (
                        translate("en", "group_access_ask"),
                        TimeoutError(),
                    )
                save = (
                    nullcontext()
                    if fail_send
                    else patch.object(
                        group_access, "write_json", side_effect=OSError("disk full")
                    )
                )
                with save, self.assertLogs(level="WARNING"):
                    self.run_general(
                        self.start_group, lambda: self.start_group(GROUP - 1, 2)
                    )
                self.run_general(lambda: self.start_group(GROUP - 2, 3))
                self.assertEqual(len(self.general_sends()), 1)
                self.assertFalse(json.loads(self.choice.read_text())["asked"])

    def test_general_question_follows_activation_retry(self):
        self.general_setup()
        self.send_failure = (
            translate("en", "choose_language"),
            HTTPError(
                API,
                429,
                "rate limited",
                {},
                io.BytesIO(b'{"parameters":{"retry_after":2}}'),
            ),
        )

        def before_retry():
            self.assertEqual(self.general_sends(), [])
            self.clock += 3
            return []

        self.run_general(self.start_group, before_retry)
        self.assertEqual(len(self.general_sends()), 1)
        self.assertTrue(json.loads(self.choice.read_text())["asked"])

    def test_general_answer_while_question_clip_is_uploading(self):
        self.general_setup()
        caption = translate("en", "group_access_ask")
        entered, release = self.block_animation(caption)

        def answer():
            self.assertTrue(entered.wait(3))
            return self.general_press("no", 2)

        def finish():
            self.assertEqual(self.forum_labels(), [])
            self.assertFalse(self.open)
            release.set()
            self.finish_general_clip("ask_no")
            return []

        self.run_general(self.start_group, answer, finish)
        self.assert_general_result(False)

    def test_general_timed_out_clip_is_repaired_if_it_lands_late(self):
        self.general_setup()
        late = {}

        def time_out(fields, _file):
            if fields["media"]["caption"] == translate("en", "group_access_ask"):
                late.update(
                    caption=fields["media"]["caption"],
                    animation={"file_id": "late"},
                    reply_markup=fields["reply_markup"],
                )
                raise TimeoutError()

        self.animation = time_out

        def answer():
            self.finish_general_clip("ask1")
            return self.general_press("no", 2)

        def late_clip():
            self.finish_general_clip("ask_no")
            self.general_view().update(late)
            self.clock += access_animation.LIMIT
            return []

        self.run_general(self.start_group, answer, late_clip)
        self.assert_general_result(False)

    def test_general_result_retries_a_rate_limit_or_disconnection(self):
        for rate_limited in (True, False):
            with self.subTest(rate_limited=rate_limited):
                for saved in self.root.glob("rooms*.json"):
                    saved.unlink()
                self.forum.clear()
                self.general_setup()
                delay = 7 if rate_limited else access_animation.RETRY

                def sure():
                    self.finish_general_clip("ask2")
                    self.general_edit_errors.append(
                        HTTPError(
                            API,
                            429,
                            "limited",
                            {},
                            io.BytesIO(b'{"parameters":{"retry_after":7}}'),
                        )
                        if rate_limited
                        else OSError("disconnected")
                    )
                    return self.general_press("sure", 3)

                def before_retry():
                    self.assertTrue(self.open)
                    self.assertEqual(
                        self.forum_labels(), ["Absolutely sure", "No", "Definitely No"]
                    )
                    self.clock += delay - 1
                    return []

                def retry():
                    self.assertEqual(
                        self.forum_labels(), ["Absolutely sure", "No", "Definitely No"]
                    )
                    self.clock += 1
                    return []

                self.run_general(
                    self.start_group,
                    lambda: self.general_press("yes", 2),
                    sure,
                    before_retry,
                    retry,
                )
                self.assert_general_result(True)

    def test_general_old_button_repairs_result_after_retries_exhausted(self):
        self.general_setup()
        access = main.group_access(API)
        stale = []

        def answer():
            self.finish_general_clip("ask2")
            stale.extend(self.general_press("sure", 20))
            self.general_edit_errors.extend(
                OSError("disconnected") for _ in range(access_animation.TRIES)
            )
            return self.general_press("decline", 3)

        def advance():
            self.clock += access_animation.RETRY
            return []

        def replay():
            self.assertFalse(self.general_edit_errors)
            self.assertEqual(self.general.poll_timeout(), 25)
            self.assertIsNone(access.choose(True))
            return stale

        with patch.object(main, "group_access", return_value=access):
            self.run_general(
                self.start_group,
                lambda: self.general_press("yes", 2),
                answer,
                *([advance] * access_animation.TRIES),
                replay,
            )
        self.assert_general_result(True)
        self.assertEqual(self.changes(), [True])

    def test_deleted_general_result_stops_retrying_with_or_without_restart(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                for saved in self.root.glob("rooms*.json"):
                    saved.unlink()
                self.general_setup()
                deleted = None
                bodies = []
                attempted = set()
                followed = set()

                def telegram(url, fields, **kwargs):
                    if (
                        deleted is not None
                        and fields.get("chat_id") == GROUP
                        and fields.get("message_id") == deleted
                        and url.rsplit("/", 1)[-1].startswith("editMessage")
                    ):
                        body = io.BytesIO(
                            b'{"description":"Bad Request: message to edit not found"}'
                        )
                        bodies.append(body)
                        attempted.add((len(bodies), self.clock))
                        raise HTTPError(url, 400, "message to edit not found", {}, body)
                    return self.telegram(url, fields, **kwargs)

                def delete_result():
                    nonlocal deleted
                    self.finish_general_clip("ask_no")
                    self.assert_general_result(False)
                    [deleted] = self.forum
                    self.forum.pop(deleted)
                    return []

                advance = [self.advance_poll] * (access_animation.TRIES + 2)
                with (
                    patch.object(
                        telegram_api, "_active_transport", FakeTransport(telegram)
                    ),
                    self.observe_poll_setup(
                        lambda: followed.add((len(bodies), self.clock))
                    ),
                ):
                    steps = (
                        self.start_group,
                        lambda: self.general_press("no", 2),
                        delete_result,
                    )
                    if restart:
                        self.run_general(*steps)
                        self.run_general(*advance)
                    else:
                        self.run_general(
                            *steps,
                            lambda: self.private_settings_update(3),
                            lambda: self.private_access_update("toggle", 4),
                            lambda: self.private_access_update("yes", 5),
                            lambda: self.private_access_update("sure", 6),
                            *advance,
                        )
                self.assertEqual(len(bodies), access_animation.TRIES)
                self.assertLessEqual(attempted, followed)
                self.assertTrue(all(body.closed for body in bodies))
                self.assertEqual(self.general.poll_timeout(), 25)
                self.assertIs(self.open, not restart)
                self.assertIs(json.loads(self.choice.read_text())["open"], not restart)

    def test_deleted_private_menu_stops_retrying_without_interrupting_polling(self):
        for code in (400, 403):
            with self.subTest(code=code):
                self.check_private_back_button(code, permanent=True)

    def test_private_back_button_recovers_after_more_than_five_failures(self):
        for code in (None, 429, 500):
            with self.subTest(code=code):
                self.check_private_back_button(code, permanent=False)

    def check_private_back_button(self, code, *, permanent):
        self.general_setup()
        target = None
        recovered = False
        sends = []
        edit_bodies = []
        back_attempts = []
        followed = set()
        failed_edits = 1 if permanent else access_animation.TRIES + 1

        def telegram(url, fields, **kwargs):
            nonlocal recovered
            method = url.rsplit("/", 1)[-1]
            if target is not None and fields.get("chat_id") == OWNER:
                if method == "sendMessage" and not recovered:
                    body = io.BytesIO(
                        b'{"description":"Too Many Requests","parameters":{"retry_after":5}}'
                    )
                    sends.append(body)
                    raise HTTPError(url, 429, "rate limited", {}, body)
                if (
                    method == "editMessageReplyMarkup"
                    and fields["message_id"] == target
                    and not recovered
                ):
                    back_attempts.append(self.clock)
                    if permanent or len(back_attempts) <= failed_edits:
                        if code is None:
                            raise OSError("Telegram disconnected")
                        body = io.BytesIO(
                            b'{"description":"message to edit not found","parameters":{"retry_after":5}}'
                        )
                        edit_bodies.append(body)
                        raise HTTPError(url, code, "cannot edit", {}, body)
                    recovered = True
            return self.telegram(url, fields, **kwargs)

        def finish_private_clip():
            animation = self.poll_private.access_animation
            message_id = self.poll_private.menu.current[OWNER]
            scene = animation.scenes.get((OWNER, message_id))
            if scene and scene.upload:
                scene.upload.future.result(timeout=3)
            return message_id

        def answer():
            finish_private_clip()
            return self.private_access_update("cancel", 3)

        def interrupt_return():
            nonlocal target
            target = finish_private_clip()
            self.assertIn("animation", self.chat[target])
            if code == 400:
                self.chat.pop(target)
            return self.advance_poll()

        def press_back():
            [[back]] = self.chat[target]["reply_markup"]["inline_keyboard"]
            self.assertEqual(back["text"], translate("en", "back"))
            self.assertEqual(back["callback_data"], "force:groups")
            return self.private_callback_update(back["callback_data"], 4)

        with (
            patch.object(telegram_api, "_active_transport", FakeTransport(telegram)),
            patch.object(access_animation, "monotonic", lambda: self.clock),
            self.observe_poll_setup(lambda: followed.add(self.clock)),
        ):
            self.run_general(
                lambda: self.private_settings_update(1),
                lambda: self.private_access_update("toggle", 2),
                answer,
                interrupt_return,
                *([self.advance_poll] * (access_animation.TRIES + failed_edits + 2)),
                *([] if permanent else [press_back]),
            )
        self.assertEqual(len(sends), access_animation.TRIES)
        self.assertEqual(len(back_attempts), 1 if permanent else failed_edits + 1)
        self.assertLessEqual(set(back_attempts), followed)
        self.assertTrue(all(body.closed for body in sends + edit_bodies))
        self.assertEqual(self.poll_private.access_animation.poll_timeout(), 25)
        self.assertFalse(self.poll_private.access_animation.scenes)
        if not permanent:
            message_id = self.poll_private.menu.current[OWNER]
            self.assertNotEqual(message_id, target)
            self.assertIn(
                PREFIX + "toggle",
                [
                    item["callback_data"]
                    for row in self.chat[message_id]["reply_markup"]["inline_keyboard"]
                    for item in row
                ],
            )

    def assert_general_result(self, opened):
        view = self.general_view()
        key = "group_access_general_open" if opened else "group_access_general_closed"
        self.assertEqual(view.get("caption", view.get("text")), translate("en", key))
        self.assertEqual(self.forum_labels(), [])
        self.assertIs(self.open, opened)
        self.assertIs(json.loads(self.choice.read_text())["open"], opened)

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

    def menus(self, *, owner=True, animate=False):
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
        if not animate:
            self.private.access_animation._start = Mock()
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

        with self.private.access_animation.observe(update):
            if not self.join.handle_update(
                update
            ) and not self.registration.handle_update(update, on_registered=registered):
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
        message_id = message_id or self.menu_id()
        message = self.chat.get(message_id)
        self.dispatch(
            {
                "callback_query": {
                    "id": "test",
                    "from": {"id": user, "language_code": "en"},
                    "data": data,
                    "message": {
                        "chat": {"id": user, "type": "private"},
                        "message_id": message_id,
                        **(
                            {"animation": message["animation"]}
                            if isinstance(message, dict) and "animation" in message
                            else {}
                        ),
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

    def animated_menu(self):
        self.open = False
        self.menus(animate=True)
        self.stack.enter_context(
            patch.object(access_animation, "monotonic", side_effect=lambda: self.clock)
        )
        self.message("/settings")
        return self.menu_id()

    def finish_animation(self, message_id=None):
        scene = self.private.access_animation.scenes[
            OWNER, message_id or self.menu_id()
        ]
        scene.upload.future.result(timeout=3)
        self.private.access_animation.tick()

    def block_animation(self, caption):
        entered, release = Event(), Event()
        self.addCleanup(release.set)

        def animate(fields, _file):
            if fields["media"]["caption"] == caption:
                entered.set()
                release.wait(3)

        self.animation = animate
        return entered, release

    def test_access_animation_flow_and_file_ids(self):
        original = self.animated_menu()
        self.assertEqual(self.private.access_animation.poll_timeout(), 25)
        for answer, result in (("cancel", "closed"), ("sure", "open")):
            self.press(PREFIX + "toggle")
            self.assertEqual(self.private.access_animation.poll_timeout(), 1)
            first_text = self.fields("editMessageText")[-1]
            self.finish_animation()
            ask1 = self.chat[original]
            self.assertEqual(ask1["caption"], translate("en", "group_access_ask"))
            self.assertEqual(first_text["text"], ask1["caption"])
            self.assertEqual(first_text["reply_markup"], ask1["reply_markup"])
            self.assertEqual(self.labels(), ["No", "Hell no", "Yes"])
            self.press(PREFIX + "yes")
            self.finish_animation()
            ask2 = self.chat[original]
            caption_edit = self.fields("editMessageCaption")[-1]
            self.assertEqual(ask2["caption"], translate("en", "group_access_sure"))
            self.assertEqual(caption_edit["caption"], ask2["caption"])
            self.assertEqual(caption_edit["reply_markup"], ask2["reply_markup"])
            self.assertEqual(self.labels(), ["Absolutely sure", "No", "Definitely No"])
            if answer == "sure":
                self.assertTrue(
                    self.fields("editMessageMedia")[-1]["media"]["media"].startswith(
                        "gif:"
                    )
                )
            self.press(PREFIX + answer)
            self.assertIs(self.open, answer == "sure")
            self.finish_animation()
            self.assertEqual(
                self.chat[original]["caption"],
                translate("en", f"group_access_{result}"),
            )
            self.assertEqual(self.labels(), [])
            self.clock += 1
            self.private.access_animation.tick()
            self.assertEqual(self.menu_id(), original)
            self.clock += 1
            self.private.access_animation.tick()
            self.assertEqual(list(self.chat), [self.menu_id()])
            self.assertNotEqual(self.menu_id(), original)
            self.assertEqual(self.private.access_animation.poll_timeout(), 25)
            original = self.menu_id()

    def test_slow_upload_reconciles_latest_question_and_rejects_old_buttons(self):
        original = self.animated_menu()
        entered, release = self.block_animation(translate("en", "group_access_ask"))
        self.press(PREFIX + "toggle")
        self.assertTrue(entered.wait(3))
        self.press(PREFIX + "yes")
        self.assertEqual(self.menu_text(), translate("en", "group_access_sure"))
        self.assertEqual(len(self.fields("editMessageMedia")), 1)
        release.set()
        self.finish_animation()
        self.assertEqual(self.labels(), ["Absolutely sure", "No", "Definitely No"])
        self.finish_animation()
        self.assertEqual(self.menu_id(), original)
        self.assertEqual(
            self.chat[original]["caption"], translate("en", "group_access_sure")
        )
        self.press(
            PREFIX + "yes"
        )  # The first upload briefly exposed this button again.
        self.press(PREFIX + "sure", message_id=original)
        self.assertEqual(self.changes(), [])
        self.assertEqual(list(self.chat), [self.menu_id()])

    def test_input_and_deadline_while_uploading(self):
        original = self.animated_menu()
        entered, release = self.block_animation(translate("en", "group_access_ask"))
        self.press(PREFIX + "toggle")
        self.assertTrue(entered.wait(3))
        self.press(PREFIX + "yes")
        self.press(PREFIX + "sure")
        self.assertTrue(self.open)
        self.message("/settings")
        current = self.menu_id()
        release.set()
        self.finish_animation(original)
        self.assertEqual(list(self.chat), [current])
        self.assertEqual(len(self.fields("editMessageMedia")), 1)

        for incoming in ("/settings", "hello", "button", None):
            self.press(PREFIX + "toggle")
            original = self.menu_id()
            self.press(PREFIX + "toggle")
            self.finish_animation()
            entered, release = self.block_animation(
                translate("en", "group_access_closed")
            )
            self.press(PREFIX + "cancel")
            self.assertTrue(entered.wait(3))
            self.assertEqual(self.labels(), [])
            if incoming == "button":
                self.press("owner-language:choose")
                self.assertIn("owner-language:en", str(self.chat[self.menu_id()]))
            elif incoming:
                self.message(incoming)
                if incoming == "hello":
                    self.assertIn("Who can add the Bot: Only me", self.labels())
            else:
                self.clock += 6
                self.private.access_animation.tick()
                self.assertIn("Who can add the Bot: Only me", self.labels())
            self.assertNotIn(original, self.chat)
            current = self.chat.copy()
            release.set()
            self.finish_animation(original)
            self.clock += 3
            self.private.access_animation.tick()
            self.assertEqual(self.chat, current)
            self.press(PREFIX + "toggle")
            self.finish_animation()
            self.press(PREFIX + "yes")
            self.finish_animation()
            original = self.menu_id()
            self.press(PREFIX + "sure")
            self.finish_animation()
            self.clock += 2
            self.private.access_animation.tick()

    def test_group_activity_does_not_cancel_access_result(self):
        original = self.animated_menu()
        self.press(PREFIX + "toggle")
        self.finish_animation()
        self.press(PREFIX + "cancel")
        self.finish_animation()
        message = {"chat": {"id": GROUP, "type": "supergroup"}, "message_id": 123}
        self.dispatch({"message": {**message, "from": {"id": OWNER}, "text": "hello"}})
        self.dispatch(
            {
                "callback_query": {
                    "id": "group-test",
                    "data": "force:groups",
                    "from": {"id": OWNER},
                    "message": message,
                }
            }
        )
        self.assertEqual(self.menu_id(), original)
        self.assertEqual(
            self.chat[original]["caption"], translate("en", "group_access_closed")
        )
        self.clock += 2
        self.private.access_animation.tick()
        self.assertNotEqual(self.menu_id(), original)
        self.assertEqual(list(self.chat), [self.menu_id()])
        self.assertIn("Who can add the Bot: Only me", self.labels())

    def test_result_menu_retries_are_scoped_and_bounded(self):
        self.animated_menu()
        animations = self.private.access_animation
        for code, delay in ((429, 3), (403, 5), (None, 5)):
            original = self.menu_id()
            self.press(PREFIX + "toggle")
            self.finish_animation()
            self.press(PREFIX + "cancel")
            self.finish_animation()
            self.menu_send_error = lambda: (
                HTTPError(
                    API,
                    code,
                    "send rejected",
                    {},
                    io.BytesIO(b'{"parameters":{"retry_after":3}}'),
                )
                if code is not None
                else OSError("disconnected")
            )
            before = len(self.fields("sendMessage"))
            if code == 429:
                self.message("hello")  # The immediate return uses the same retry path.
            else:
                self.clock += 2
                animations.tick()
            self.assertEqual(self.menu_id(), original)
            self.assertIn(original, self.chat)
            self.clock += delay - 1
            animations.tick()
            self.assertEqual(len(self.fields("sendMessage")), before + 1)
            if code is None:
                for _ in range(access_animation.TRIES):
                    self.clock += delay
                    animations.tick()
                self.assertEqual(
                    len(self.fields("sendMessage")), before + access_animation.TRIES
                )
                self.assertEqual(animations.poll_timeout(), 25)
                self.assertEqual(self.labels(), [translate("en", "back")])
                self.menu_send_error = None
                self.press("force:groups")
            else:
                self.menu_send_error = None
                self.clock += 1
                animations.tick()
                self.assertNotEqual(self.menu_id(), original)
            self.assertEqual(
                [key for key, record in self.chat.items() if isinstance(record, dict)],
                [self.menu_id()],
            )

    def test_rejected_text_edit_and_replacement_keep_the_current_question(self):
        original = self.animated_menu()
        self.animation = Mock(
            side_effect=HTTPError(API, 400, "media rejected", {}, None)
        )
        self.press(PREFIX + "toggle")
        self.finish_animation()
        self.text_edit_error = lambda: HTTPError(API, 403, "text rejected", {}, None)
        self.menu_send_error = lambda: OSError("disconnected")
        self.press(PREFIX + "yes")
        self.assertEqual(self.menu_id(), original)
        self.assertEqual(self.labels(), ["No", "Hell no", "Yes"])
        self.assertEqual(self.private.access_confirmation[OWNER], (original, "yes"))
        self.menu_send_error = None
        self.clock += 5
        self.private.access_animation.tick()
        self.finish_animation()
        self.assertNotEqual(self.menu_id(), original)
        self.assertEqual(list(self.chat), [self.menu_id()])
        self.assertEqual(self.menu_text(), translate("en", "group_access_sure"))
        self.assertEqual(self.labels(), ["Absolutely sure", "No", "Definitely No"])
        self.press(PREFIX + "sure")
        self.assertTrue(self.open)

    def test_late_clip_cannot_leave_an_earlier_question_after_repair(self):
        original = self.animated_menu()
        entered, release = self.block_animation(translate("en", "group_access_ask"))
        block = self.animation

        def late(fields, file):
            block(fields, file)
            raise TimeoutError()

        self.animation = late
        self.press(PREFIX + "toggle")
        self.assertTrue(entered.wait(3))
        first = self.chat[original]
        self.press(PREFIX + "yes")
        self.menu_send_error = lambda: OSError("disconnected")
        release.set()
        self.finish_animation()
        self.assertEqual(self.menu_id(), original)
        self.chat[original] = {
            "caption": first["text"],
            "animation": {"file_id": "late"},
            "reply_markup": first["reply_markup"],
        }
        self.clock += 5
        self.private.access_animation.tick()
        self.assertEqual(
            self.chat[original]["caption"], translate("en", "group_access_sure")
        )
        self.assertEqual(self.labels(), ["Absolutely sure", "No", "Definitely No"])
        self.assertEqual(self.private.access_confirmation[OWNER], (original, "sure"))
        self.menu_send_error = None
        self.animation = lambda *_: None
        self.clock += 5
        self.private.access_animation.tick()
        self.finish_animation()
        self.assertEqual(list(self.chat), [self.menu_id()])
        self.assertNotEqual(self.menu_id(), original)
        self.assertEqual(
            self.private.access_confirmation[OWNER], (self.menu_id(), "sure")
        )

    def test_cancel_with_failed_group_list_send_ignores_late_question_upload(self):
        for index, actions in enumerate(
            (("cancel",), ("yes", "cancel"), ("yes", "sure"), ("/help",))
        ):
            with self.subTest(actions=actions):
                if index:
                    self.doCleanups()
                    self.setUp()
                original = self.animated_menu()
                entered, release = self.block_animation(
                    translate("en", "group_access_ask")
                )
                self.press(PREFIX + "toggle")
                self.assertTrue(entered.wait(3))
                for action in actions[:-1]:
                    self.press(PREFIX + action)
                self.menu_send_error = Mock(
                    side_effect=lambda: HTTPError(
                        API,
                        429,
                        "send rejected",
                        {},
                        io.BytesIO(b'{"parameters":{"retry_after":3}}'),
                    )
                )
                if actions[-1] == "/help":
                    self.message("/help")
                else:
                    self.press(PREFIX + actions[-1])
                released_error = self.menu_send_error
                self.menu_send_error = None
                release.set()
                self.finish_animation(original)
                self.assertEqual(released_error.call_count, 1)
                self.assertEqual(self.menu_id(), original)
                self.clock += 3
                self.private.access_animation.tick()
                self.assertNotIn(OWNER, self.private.access_confirmation)
                self.assertNotIn(original, self.chat)
                self.assertEqual(len(self.fields("editMessageMedia")), 1)
                opened = actions[-1] == "sure"
                self.assertIn(
                    translate(
                        "en", "group_access_open" if opened else "group_access_closed"
                    ),
                    self.labels(),
                )
                choices = self.changes()
                self.press(PREFIX + "sure", message_id=original)
                self.assertEqual(self.changes(), choices)
                self.assertIs(self.open, opened)

    def test_leaving_after_failed_question_edit_cancels_repair(self):
        self.animated_menu()
        self.animation = Mock(
            side_effect=HTTPError(API, 400, "media rejected", {}, None)
        )
        for exit_action in (PREFIX + "cancel", "owner-language:choose", "/settings"):
            with self.subTest(exit_action=exit_action):
                self.press(PREFIX + "toggle")
                self.finish_animation()
                original = self.menu_id()
                self.text_edit_error = lambda: HTTPError(
                    API, 403, "text rejected", {}, None
                )
                self.menu_send_error = lambda: OSError("disconnected")
                self.press(PREFIX + "yes")
                self.assertIn((OWNER, original), self.private.access_animation.scenes)
                self.text_edit_error = self.menu_send_error = None
                if exit_action.startswith("/"):
                    self.message(exit_action)
                else:
                    self.press(exit_action)
                current = self.menu_id()
                menu = self.chat[current]
                if exit_action == PREFIX + "cancel":
                    self.assertEqual(current, original)
                    self.assertIn("Who can add the Bot: Only me", self.labels())
                elif exit_action == "owner-language:choose":
                    self.assertEqual(current, original)
                    self.assertIn("owner-language:en", str(menu["reply_markup"]))
                requests = len(self.fields("editMessageText")) + len(
                    self.fields("sendMessage")
                )
                self.clock += 6
                self.private.access_animation.tick()
                self.assertEqual(
                    len(self.fields("editMessageText"))
                    + len(self.fields("sendMessage")),
                    requests,
                )
                self.assertEqual(list(self.chat), [current])
                self.assertEqual(self.chat[current], menu)
                self.assertNotIn(OWNER, self.private.access_confirmation)
                self.press(PREFIX + "sure", message_id=original)
                self.assertEqual(self.changes(), [])

    def test_failed_close_caption_matches_menu_and_old_add_group_is_rejected(self):
        self.choice.write_text('{"bot": "TEST", "open": false, "asked": true}')
        self.failures = [OSError("disconnected")] * 3
        self.menus(animate=True)
        self.stack.enter_context(
            patch.object(access_animation, "monotonic", side_effect=lambda: self.clock)
        )
        self.message("/settings")
        status = translate("en", "group_access_closing_pending")
        self.assertIn(status, self.labels())
        original = self.menu_id()
        self.press(PREFIX + "toggle")
        self.finish_animation()
        self.press(PREFIX + "cancel")
        self.finish_animation()
        self.assertEqual(self.chat[original]["caption"], status)
        self.message_id += 1
        old = self.message_id
        self.chat[old] = {"text": "old group list"}
        changes = self.changes()
        self.press(PICK_GROUP, message_id=old)
        self.assertEqual(self.changes(), changes)
        self.assertEqual(list(self.chat), [self.menu_id()])
        self.assertIn(status, self.labels())

    def test_animation_errors_keep_text_confirmation(self):
        original = self.animated_menu()
        for error in (
            HTTPError(API, 429, "rate limited", {}, io.BytesIO()),
            RequestNotSent("connection failed"),
            HTTPError(API, 400, "edit refused", {}, io.BytesIO()),
            ValueError("no GIF"),
        ):
            with (
                self.subTest(error=type(error).__name__),
                self.assertLogs(level="WARNING") as logs,
            ):
                self.animation = Mock(side_effect=error)
                gif_error = error if isinstance(error, ValueError) else None
                with patch.object(
                    access_animation,
                    "gif",
                    side_effect=gif_error,
                    wraps=access_animation.gif,
                ):
                    for action, caption in (("toggle", "ask"), ("yes", "sure")):
                        self.press(PREFIX + action)
                        self.finish_animation()
                        self.assertEqual(self.menu_id(), original)
                        self.assertEqual(
                            self.menu_text(), translate("en", f"group_access_{caption}")
                        )
                    self.assertEqual(self.changes(), [])
                    self.press(PREFIX + "cancel")
                self.assertEqual(
                    logs.output,
                    ["WARNING:root:Could not add the group access animation"] * 2,
                )
                self.assertEqual(self.animation.call_count, 0 if gif_error else 2)
        self.press(PREFIX + "toggle")
        self.finish_animation()
        self.press(PREFIX + "yes")
        self.finish_animation()
        self.press(PREFIX + "sure")
        self.assertEqual(self.changes(), [True])

    def test_gif_dimensions_timing_and_character_selection(self):
        self.animated_menu()
        data = self.registration.path.parent
        for character in ("girl-1", "cat-1", "butler-1", "girl-2", None):
            change_character(character, data)
            expected = character or current_actor(data).character.id
            self.press(PREFIX + "toggle")
            scene = self.private.access_animation.scenes[OWNER, self.menu_id()]
            self.assertEqual(scene.upload.key, (expected, "ask1"))
            self.finish_animation()
            self.message("/settings")
            sheet = Actions.load(access_animation.PEOPLE / f"{expected}.xz")
            for action in ("ask1", "ask2", "ask_no", "ask_yes"):
                animation = Image.open(
                    io.BytesIO(access_animation.gif(expected, action))
                )
                segment = sheet.states[action]["loop"]
                self.assertEqual(animation.size, (500, 400))
                self.assertEqual(animation.mode, "P")
                self.assertEqual(animation.info["loop"], 0)
                self.assertEqual(animation.n_frames, len(segment.rows[0]))
                for frame in range(animation.n_frames):
                    animation.seek(frame)
                    hold = (
                        2000
                        if frame == animation.n_frames - 1
                        and action in ("ask_no", "ask_yes")
                        else 0
                    )
                    self.assertEqual(
                        animation.info["duration"],
                        round(segment.interval * 1000) + hold,
                    )
        self.assertEqual(access_animation.gif.cache_info().currsize, 4)

    def test_access_error_and_old_animation_return_directly_to_text(self):
        original = self.animated_menu()
        self.press(PREFIX + "toggle")
        self.finish_animation()
        self.menus(animate=True)
        self.press(PREFIX + "yes", message_id=original)
        self.assertEqual(list(self.chat), [self.menu_id()])
        self.assertNotEqual(self.menu_id(), original)
        self.assertEqual(self.changes(), [])

        self.press(PREFIX + "toggle")
        self.finish_animation()
        self.press(PREFIX + "yes")
        self.finish_animation()
        count = len(self.fields("editMessageMedia"))
        self.failures = [OSError("could not change access")]
        self.press(PREFIX + "sure")
        self.assertIn(translate("en", "group_access_network"), self.menu_text())
        self.assertEqual(len(self.fields("editMessageMedia")), count)
        self.assertEqual(list(self.chat), [self.menu_id()])

    def test_cancel_from_a_replaced_or_duplicate_second_question(self):
        for lost_reply in (False, True):
            with self.subTest(lost_reply=lost_reply):
                if lost_reply:
                    self.doCleanups()
                    self.setUp()
                original = self.animated_menu()
                self.press(PREFIX + "toggle")
                self.finish_animation()
                self.animation = Mock(side_effect=TimeoutError())
                self.press(PREFIX + "yes")
                if lost_reply:
                    handler = telegram_api._active_transport.handler
                    sent = []

                    def lose_first_reply(url, fields, **options):
                        result = handler(url, fields, **options)
                        if url.endswith("/sendMessage") and not sent:
                            sent.append(result["result"]["message_id"])
                            raise OSError("answer lost")
                        return result

                    with patch.object(
                        telegram_api._active_transport, "handler", lose_first_reply
                    ):
                        self.finish_animation()
                    self.assertEqual(self.menu_id(), original)
                    self.clock += access_animation.RETRY
                    self.private.access_animation.tick()
                    stale = sent[0]
                    self.assertIn("Absolutely sure", str(self.chat[stale]))
                else:
                    self.finish_animation()
                    stale = original
                    self.assertNotIn(stale, self.chat)
                current = self.menu_id()
                self.assertNotEqual(current, stale)
                self.assertEqual(
                    self.private.access_confirmation[OWNER], (current, "sure")
                )
                self.press(PREFIX + "cancel", message_id=stale)
                self.assertNotIn(OWNER, self.private.access_confirmation)
                self.assertEqual(list(self.chat), [self.menu_id()])
                self.assertIn(translate("en", "group_access_closed"), self.labels())
                self.press(PREFIX + "sure", message_id=current)
                self.assertEqual(self.changes(), [])

    def test_successful_close_clears_the_error_from_a_pending_list(self):
        self.choice.write_text('{"bot": "TEST", "open": true, "asked": true}')
        self.menus(animate=True)
        self.stack.enter_context(
            patch.object(access_animation, "monotonic", side_effect=lambda: self.clock)
        )
        self.message("/settings")
        message_id = self.menu_id()

        def limited():
            return HTTPError(
                API,
                429,
                "rate limited",
                {},
                io.BytesIO(b'{"parameters":{"retry_after":7}}'),
            )

        self.failures = [limited()]
        self.text_edit_error = self.menu_send_error = limited
        self.press(PREFIX + "toggle")
        scene = self.private.access_animation.scenes[OWNER, message_id]
        notice = translate("en", "group_access_http", code=429)
        self.assertEqual(scene.notice, notice)
        self.assertTrue(self.open)

        self.text_edit_error = self.menu_send_error = None
        self.press(PREFIX + "toggle")
        self.assertFalse(self.open)
        self.clock += 7
        self.private.access_animation.tick()
        self.assertIn(translate("en", "group_access_closed"), self.labels())
        self.assertNotIn(notice, self.menu_text())
        self.assertEqual(list(self.chat), [self.menu_id()])

    def test_rejected_cached_file_id_is_forgotten_and_result_failure_returns_to_text(
        self,
    ):
        self.animated_menu()
        self.press(PREFIX + "toggle")
        self.finish_animation()
        self.press(PREFIX + "cancel")
        self.finish_animation()
        self.clock += 2
        self.private.access_animation.tick()

        def reject(_fields, _file):
            raise HTTPError(API, 400, "media refused", {}, io.BytesIO())

        self.animation = reject
        self.press(PREFIX + "toggle")
        attempt = self.private.access_animation.scenes[OWNER, self.menu_id()].upload
        self.assertIsNotNone(attempt.file_id)
        self.finish_animation()
        self.assertNotIn(attempt.key, self.private.access_animation.files)
        self.assertEqual(self.menu_text(), translate("en", "group_access_ask"))
        self.press(PREFIX + "cancel")

        self.animation = Mock()
        self.press(PREFIX + "toggle")
        self.finish_animation()
        self.assertIsNotNone(self.animation.call_args.args[1])
        self.animation = reject
        self.press(PREFIX + "cancel")
        self.finish_animation()
        self.assertEqual(list(self.chat), [self.menu_id()])
        self.assertIn("Who can add the Bot: Only me", self.labels())
        self.assertEqual(self.private.access_animation.poll_timeout(), 25)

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
