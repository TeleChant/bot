import io
import itertools
import json
import os
import tempfile
import threading
import unittest
from copy import deepcopy
from http.client import IncompleteRead
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch
from urllib.error import HTTPError

import httpx

import bot
from tests.bot_files import bot_files
import telegram_api
from tests.fake_telegram import FakeTransport, response, transport
import telegram_setup
from setup_host import (
    AssetVerificationError,
    EnvironmentsError,
    RepairChangedError,
    RestoreError,
    OptionPlan,
    SetupCliUnavailable,
    SetupError,
    SetupPlan,
    SpaceError,
    WorkflowAccessError,
)

INSTALLED = OptionPlan(installed=True)
UPSCALER = OptionPlan(("RealESRGAN (66,857,836 bytes)",), 66857836)
TAGGER = OptionPlan(("wd-eva02 (1,260,796,004 bytes)", "WDTagger node"), 1261104472)


def plan(base=(), size=0, upscaler=UPSCALER, tagger=TAGGER, space=()):
    options = {"Upscaler": upscaler, "WDTagger": tagger}
    return SetupPlan(base, {}, base=base, size=size, options=options, space=dict(space))


class SetupCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.calls = []
        self.groups = {}
        self.admins = {(-101, 7), (-101, 8), (-102, 7)}
        self.creators = set()
        self.fail_progress = {}
        self.install_begun = threading.Event()
        self.pending = threading.Event()
        self.addCleanup(self.pending.set)
        self.clock = 100
        self.route = telegram_setup.TelegramSetup(
            "api",
            telegram_api.request,
            self.activate,
            lambda *args: True,
            self.root,
            None,
            lambda user_id: user_id in (7, 9),
        )
        self.addCleanup(self.route.executor.shutdown)
        self.addCleanup(self.pending.set)
        self.plan = plan(base=("SDXL (6,938,078,334 bytes)",), size=6938078334)
        self.install_calls = []
        self.failure = None
        self.options = {}
        self.ready = False
        self.ready_plan = plan(upscaler=INSTALLED, tagger=INSTALLED)

        for patcher in (
            patch.dict(os.environ, {"TELECOMFY_SETUP_ADMINS": "8"}),
            patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"),
            patch.object(
                bot, "WORKFLOW", bot.DIRECTORY / "examples/text-to-image-hires.json"
            ),
            patch.object(
                telegram_api, "_active_transport", FakeTransport(self.telegram)
            ),
            patch.object(
                bot.Bot,
                "open_rooms",
                lambda group: group.rooms.update(settings={"thread": 55}),
            ),
            patch.object(telegram_setup, "host_setup", self.setup_host),
            patch.object(telegram_setup.time, "monotonic", lambda: self.clock),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def telegram(self, url, fields=None, **kwargs):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, deepcopy(fields)))
        if method in self.fail_progress:
            code = self.fail_progress.pop(method)
            if isinstance(code, Exception):
                raise code
            body = {"description": "rate limited", "parameters": {"retry_after": 10}}
            raise HTTPError(
                url, code, "retry", {}, io.BytesIO(json.dumps(body).encode())
            )
        if method == "getChatMember":
            member = fields["chat_id"], fields["user_id"]
            if member in self.creators:
                return {"result": {"status": "creator"}}
            return {
                "result": {
                    "status": "administrator" if member in self.admins else "member"
                }
            }
        return {"result": {"message_id": 1000 + len(self.calls)}}

    def setup_host(
        self,
        root,
        plan=None,
        choice=0,
        authorize=None,
        progress=None,
        repairs=None,
        files=None,
    ):
        if plan is None:
            return self.ready_plan if self.ready else self.plan
        self.install_calls.append((plan, choice))
        progress("setup_progress", item="SDXL")
        self.install_begun.set()
        if not self.pending.wait(3):
            raise AssertionError("Installation test did not release worker")
        if not authorize():
            raise telegram_setup.SetupDenied
        if self.failure:
            raise self.failure
        self.ready = True
        return SetupPlan((), {}, self.options)

    def create_group(self, chat_id):
        return bot.Bot("api", chat_id, None, None, SimpleQueue())

    def activate(self, group, message, *, retry=False, progress_id=None):
        try:
            if retry:
                group.send_start_panel(message)
            else:
                group.handle_message(message, "/start", start_progress_id=progress_id)
        finally:
            self.groups[group.chat_id] = group
        return group.initialized

    def dispatch(self, update):
        return bot.handle_update(
            update, self.groups, self.create_group, "api", "qa_bot", 42, self.route
        )

    def start(self, chat=-101, user=7, thread=29, **extra):
        self.dispatch(
            {
                "message": {
                    "chat": {"id": chat, "is_forum": True, "type": "supergroup"},
                    "from": {"id": user},
                    "message_id": 31,
                    "message_thread_id": thread,
                    "text": "/start@qa_bot",
                    **extra,
                }
            }
        )

    def tick_after_job(self):
        try:
            self.route.job[2].result(timeout=3)
        except (OSError, telegram_setup.SetupDenied):
            pass
        self.route.tick()

    def offer(self, **kwargs):
        self.start(**kwargs)
        self.tick_after_job()
        token = next(iter(self.route.offers))
        return "host-setup:" + token

    def confirm(self, data, chat=-101, user=7, panel=None, action="i0", **extra):
        self.dispatch(
            {
                "callback_query": {
                    "id": "click",
                    "from": {"id": user},
                    "data": f"{data}:{action}",
                    "message": {
                        "chat": {"id": chat, "is_forum": True, "type": "supergroup"},
                        "date": 1,
                        "message_id": panel or self.route.panels.get(chat, 2000),
                        **extra,
                    },
                }
            }
        )

    def methods(self, method):
        return [fields for name, fields in self.calls if name == method]

    @staticmethod
    def buttons(shown):
        return [
            button for row in shown["reply_markup"]["inline_keyboard"] for button in row
        ]

    def data(self, shown):
        return self.buttons(shown)[0]["callback_data"].rsplit(":", 1)[0]

    def chosen(self, shown):
        """Return the choice that a message shows, or None if it cannot be installed."""
        found = [
            int(button["callback_data"][-1])
            for button in self.buttons(shown)
            if button["callback_data"].split(":")[2].startswith("i")
        ]
        return found[0] if found else None


class TelegramSetupTest(SetupCase):
    def test_group_activation_accepts_administrator_roles(self):
        self.ready = True
        self.creators.add((-103, 10))
        for chat, user, extra in (
            (-103, 10, {}),
            (-101, 8, {}),
            (-104, 1087968824, {"sender_chat": {"id": -104}}),
        ):
            with self.subTest(chat=chat):
                self.calls.clear()
                self.start(chat=chat, user=user, **extra)
                checks = [{"chat_id": chat, "user_id": user}] if not extra else []
                self.assertEqual(self.methods("getChatMember"), checks)
                if user == 8:
                    self.admins.remove((chat, user))
                self.tick_after_job()
                self.assertTrue(self.groups[chat].initialized)
                # The language panel still checks whether to show the launch button.
                self.assertEqual(self.methods("getChatMember"), checks * 2)
        self.assertFalse(self.install_calls)

    def test_group_activation_requires_an_administrator(self):
        self.offer()
        offers = self.route.offers.copy()
        panels = self.route.panels.copy()
        self.route.initial_language = lambda user: "ja"
        for user, extra in (
            (10, {}),
            (7, {"sender_chat": {"id": -303}, "is_automatic_forward": True}),
        ):
            with (
                self.subTest(user=user),
                patch.object(bot.Bot, "open_rooms") as open_rooms,
                patch.object(bot.Bot, "save_rooms") as save_rooms,
                patch.object(self.route, "run_setup") as run_setup,
            ):
                self.calls.clear()
                self.start(user=user, **extra)
                replies = self.methods("sendMessage")
                self.assertEqual(len(replies), 1)
                self.assertEqual(replies[0]["reply_parameters"]["message_id"], 31)
                self.assertIn("group administrator", replies[0]["text"])
                self.assertEqual(len(self.methods("getChatMember")), int(not extra))
                self.assertFalse(self.groups)
                open_rooms.assert_not_called()
                save_rooms.assert_not_called()
                run_setup.assert_not_called()
                self.assertFalse(bot.group_rooms_file(-101).exists())
                self.assertEqual(self.route.offers, offers)
                self.assertEqual(self.route.panels, panels)
                self.assertFalse(self.route.waiting)
                self.assertIsNone(self.route.job)

        self.start(user=10, **{"from": {"id": 10, "language_code": "ja"}})
        self.assertEqual(
            self.methods("sendMessage")[-1]["text"],
            bot.translate("ja", "group_activation_denied"),
        )
        bot.group_rooms_file(-101).write_text(
            '{"initialized": false, "language": "zh-Hant"}', encoding="utf-8"
        )
        self.start(user=10, **{"from": {"id": 10, "language_code": "ja"}})
        self.assertEqual(
            self.methods("sendMessage")[-1]["text"],
            bot.translate("zh-Hant", "group_activation_denied"),
        )

    def test_group_activation_can_retry_an_unavailable_administrator_check(self):
        self.ready = True
        for error in (TimeoutError(), 429, 500):
            with self.subTest(error=error), self.assertLogs(level="WARNING"):
                self.fail_progress["getChatMember"] = error
                self.start()
                self.assertIn(
                    "try again shortly", self.methods("sendMessage")[-1]["text"]
                )
                self.assertIsNone(self.route.job)
                self.assertFalse(bot.group_rooms_file(-101).exists())
        self.start()
        self.tick_after_job()
        self.assertTrue(self.groups[-101].initialized)

    def test_initialized_group_keeps_its_start_lookup(self):
        group = self.groups[-101] = self.create_group(-101)
        group.initialized = True
        with patch.object(bot, "comfy_configured", return_value=True):
            self.start(user=8)
        self.assertEqual(
            self.methods("getChatMember"), [{"chat_id": -101, "user_id": 8}]
        )
        self.assertEqual(
            self.methods("sendMessage")[-1]["text"], group.tr("already_started")
        )
        self.assertIsNone(self.route.job)
        for pending, configured in ((True, True), (False, False)):
            with (
                self.subTest(pending=pending),
                patch.object(bot, "comfy_configured", return_value=configured),
                patch.object(self.route, "begin") as begin,
            ):
                self.calls.clear()
                group.start_panel_pending = pending
                self.start(user=10)
                begin.assert_called_once()
                self.assertFalse(self.methods("getChatMember"))

    def test_non_general_install_edits_one_panel_and_only_deletes_that_panel(self):
        data = self.offer(thread=83)
        panel = self.route.panels[-101]
        self.assertEqual(len(self.methods("sendMessage")), 1)
        self.assertEqual(self.methods("sendMessage")[0]["chat_id"], -101)
        self.assertNotIn("reply_parameters", self.methods("sendMessage")[0])
        self.assertNotIn("message_thread_id", self.methods("sendMessage")[0])
        self.assertIn("6,938,078,334", self.methods("editMessageText")[0]["text"])
        self.start(user=8)
        self.assertEqual(len(self.methods("editMessageText")), 1)
        self.confirm(data)
        self.assertTrue(self.install_begun.wait(1))
        self.route.tick()
        self.assertIn("SDXL", self.methods("editMessageText")[-1]["text"])
        self.assertNotIn(-101, self.groups)
        self.assertFalse(bot.group_rooms_file(-101).exists())
        self.confirm(data)
        self.assertIn("Installing", self.methods("answerCallbackQuery")[-1]["text"])
        self.pending.set()
        self.tick_after_job()
        self.assertEqual(len(self.install_calls), 1)
        self.assertTrue(self.groups[-101].initialized)
        self.assertEqual(
            self.methods("deleteMessage"), [{"chat_id": -101, "message_id": panel}]
        )
        self.assertTrue(
            all(x["message_id"] == panel for x in self.methods("editMessageText"))
        )
        self.assertEqual(self.methods("sendMessage")[-1]["message_thread_id"], 83)
        self.assertEqual(
            self.methods("sendMessage")[-1]["reply_parameters"],
            {"message_id": 31, "allow_sending_without_reply": True},
        )
        self.assertEqual(set(x["chat_id"] for x in self.methods("sendMessage")), {-101})
        self.confirm(data, panel=panel)
        self.assertIsNone(self.route.job)

    def test_confirmation_requires_both_roles_and_exact_general_panel(self):
        for user, extra in ((8, {}), (7, {"sender_chat": {"id": -101}})):
            self.start(user=user, **extra)
            self.tick_after_job()
            self.assertFalse(self.route.offers)
        data = self.offer()
        panel = self.route.panels[-101]
        for fields in (
            {"chat": -102, "panel": panel},
            {"panel": panel + 1},
            {"user": 8},
            {"message_thread_id": 29},
            {"date": 0},
        ):
            self.confirm(data, **fields)
            self.assertIsNone(self.route.job)
        self.admins.remove((-101, 7))
        self.confirm(data)
        self.assertIsNone(self.route.job)
        self.admins.add((-101, 7))
        self.confirm(data, message_thread_id=1)
        self.admins.remove((-101, 7))
        self.pending.set()
        self.tick_after_job()
        self.assertNotIn(-101, self.groups)
        self.assertFalse(self.methods("deleteMessage"))

    def test_failed_install_retries_and_preserves_other_group(self):
        data = self.offer()
        panel = self.route.panels[-101]
        self.failure = OSError("asset download interrupted")
        self.confirm(data)
        self.start(chat=-102)
        self.assertEqual(self.route.job[0].group.chat_id, -101)
        other = self.create_group(-102)
        other.initialized = True
        self.groups[-102] = other
        with patch.object(other, "handle_message") as handle:
            self.dispatch(
                {
                    "message": {
                        "chat": {"id": -102, "is_forum": True, "type": "supergroup"},
                        "text": "ordinary prompt",
                        "message_id": 22,
                    }
                }
            )
            handle.assert_called_once()
        self.pending.set()
        self.tick_after_job()
        self.assertNotIn(-101, self.groups)
        self.assertFalse(self.methods("deleteMessage"))
        self.assertIn("/start", self.methods("editMessageText")[-1]["text"])
        self.failure = None
        self.confirm(self.offer())
        self.tick_after_job()
        self.assertTrue(self.groups[-101].initialized)
        self.assertIs(self.groups[-102], other)
        self.assertEqual(
            self.methods("deleteMessage"), [{"chat_id": -101, "message_id": panel}]
        )

    def test_telegram_429_defers_progress_delete_after_success(self):
        data = self.offer()
        panel = self.route.panels[-101]
        self.fail_progress["editMessageText"] = 429
        self.confirm(data)
        self.pending.set()
        self.tick_after_job()
        self.assertTrue(self.groups[-101].initialized)
        self.assertFalse(self.methods("deleteMessage"))
        self.clock += 9
        self.route.tick()
        self.assertFalse(self.methods("deleteMessage"))
        self.clock += 1
        self.route.tick()
        self.assertEqual(
            self.methods("deleteMessage"), [{"chat_id": -101, "message_id": panel}]
        )

    def test_existing_ready_host_activates_without_install_access(self):
        self.ready = True
        self.start(user=8)
        self.tick_after_job()
        self.assertTrue(self.groups[-101].initialized)
        self.assertFalse(self.route.offers)
        self.assertFalse(self.install_calls)

    def test_a_failed_option_still_enables_the_group_and_can_be_retried(self):
        self.options = {
            "Upscaler": SpaceError("/secret", 3 * 2**30),
            "WDTagger": OSError("/secret"),
        }
        self.pending.set()
        self.confirm(self.offer(), action="i3")
        panel = self.route.panels[-101]
        self.tick_after_job()
        self.assertTrue(self.groups[-101].initialized)
        # The activation removes its own message. The result has another one.
        self.assertEqual(
            self.methods("deleteMessage"), [{"chat_id": -101, "message_id": panel}]
        )
        result = self.methods("sendMessage")[-1]
        self.assertNotIn("/secret", str(self.calls))
        self.assertIn(
            "❌ Hires upscaling\nThe host needs at least 3.0 GiB", result["text"]
        )
        self.assertIn("❌ Image to tags\nHost setup could not finish", result["text"])
        [[retry]] = result["reply_markup"]["inline_keyboard"]
        self.ready_plan = plan()
        data, action = retry["callback_data"].rsplit(":", 1)
        self.confirm(data, panel=self.route.panels[-101, "options"], action=action)
        self.tick_after_job()
        # What failed is chosen again, and nothing is installed without a press.
        shown = self.methods("editMessageText")[-1]
        self.assertEqual(len(self.install_calls), 1)
        self.assertEqual(self.chosen(shown), 3)
        self.options = {}
        self.confirm(
            self.data(shown), panel=self.route.panels[-101, "options"], action="i3"
        )
        self.tick_after_job()
        shown = self.methods("editMessageText")[-1]
        self.assertIn("✅ Hires upscaling", shown["text"])
        self.assertIn("✅ Image to tags", shown["text"])
        self.assertFalse(shown["reply_markup"]["inline_keyboard"])

    def test_only_someone_who_may_install_learns_about_the_host(self):
        from urllib.error import URLError

        self.pending.set()
        environment = [(Path("/secret/.venv"), "3.15.1")]
        errors = {
            "permissions and links": WorkflowAccessError("/secret"),
            "3.15.1": EnvironmentsError(environment),
            "3.0 GiB": SpaceError("/secret", 3 * 2**30),
            "verification": AssetVerificationError("/secret"),
            "interrupted": URLError("/secret"),
            "Another process": telegram_setup.HostSetupBusy("/secret"),
            "uv sync": SetupCliUnavailable(),
            "could not finish": SetupError("/secret"),
            "setup log": OSError("/secret"),
        }
        anonymous = {"sender_chat": {"id": -101}}
        for (detail, error), (user, extra, allowed) in itertools.product(
            errors.items(),
            ((7, {}, True), (8, {}, False), (9, {}, False), (10, {}, False))
            + ((7, anonymous, False),),
        ):
            # Before a group is active, and after that, when nobody asked for a check.
            for active in (False, True):
                self.calls.clear()
                self.route.offers.clear()
                self.route.panels.clear()
                bot.group_rooms_file(-101).unlink(missing_ok=True)
                self.groups.clear()
                if active:
                    group = self.groups[-101] = self.create_group(-101)
                    group.initialized = True

                def check(*args, **kwargs):
                    raise error

                with (
                    self.subTest(detail=detail, user=user, active=active, **extra),
                    patch.object(telegram_setup, "host_setup", check),
                    patch.object(bot, "comfy_configured", return_value=True),
                ):
                    self.start(user=user, **extra)
                    owner = user in (7, 9) and not extra
                    eligible = user in (7, 8) or bool(extra)
                    self.assertEqual(
                        self.route.job is None, not (owner if active else eligible)
                    )
                    if self.route.job is not None:
                        self.route.job[2].exception(timeout=3)
                        with self.assertLogs(level="WARNING"):
                            self.route.tick()
                    texts = [
                        fields["text"]
                        for method, fields in self.calls
                        if method in ("sendMessage", "editMessageText")
                    ]
                    self.assertNotIn("/secret", str(self.calls))
                    if active:
                        # The usual reply, and only a problem that stops images.
                        self.assertIn("already set up", texts[0])
                        shown = allowed and detail == "permissions and links"
                        self.assertEqual(len(texts), 1 + shown)
                        self.assertEqual(detail in texts[-1], shown)
                    elif allowed:
                        self.assertIn(detail, texts[-1])
                    else:
                        expected = (
                            "Only the Bot owner" if eligible else "group administrator"
                        )
                        self.assertIn(expected, texts[-1])
                        self.assertNotIn(detail, texts[-1])

    def test_a_private_chat_never_checks_the_host(self):
        """So none of its errors can be shown there, to the owner or anyone else."""
        with patch.object(telegram_setup, "host_setup") as check:
            for user, text in itertools.product((7, 8, 9, 10), ("/start", "hello")):
                self.dispatch(
                    {
                        "message": {
                            "chat": {"id": user, "type": "private"},
                            "from": {"id": user},
                            "message_id": 31,
                            "text": text,
                        }
                    }
                )
                self.confirm("host-setup:token", chat=user, user=user, panel=31)
            check.assert_not_called()
        self.assertIsNone(self.route.job)
        self.assertFalse(self.methods("editMessageText"))

    def test_a_lost_connection_still_tells_the_owner_why_it_stopped(self):
        """The check for administrators needs the same connection as the download."""
        for lose_ownership in (False, True):
            self.pending.clear()
            self.install_begun.clear()
            self.confirm(self.offer())
            self.assertTrue(self.install_begun.wait(1))
            real, self.route.is_owner = self.route.is_owner, self.route.is_owner
            self.failure = ConnectionResetError("/secret")
            job = self.route.job[2]
            self.pending.set()
            job.exception(timeout=3)
            if lose_ownership:
                self.route.is_owner = lambda _: False
            with (
                self.subTest(lose_ownership=lose_ownership),
                patch.object(bot.Bot, "is_admin", return_value=False),
            ):
                self.route.tick()
                text = self.methods("editMessageText")[-1]["text"]
                self.assertEqual("interrupted" in text, not lose_ownership)
                self.assertEqual("Only the Bot owner" in text, lose_ownership)
            self.route.is_owner = real

    def test_settings_that_cannot_be_applied_are_tried_once(self):
        self.ready = True
        calls = []

        def apply(*args):
            calls.append(args)
            raise OSError("/secret")

        self.route.apply_config = apply
        self.start()
        self.tick_after_job()
        self.route.tick()
        self.assertEqual(len(calls), 1)
        self.assertIsNone(self.route.job)
        self.assertNotIn(-101, self.groups)

    def test_language_reply_429_retries_in_original_topic_without_reopening_rooms(self):
        self.ready = True
        self.start(thread=83)
        panel = self.route.panels[-101]
        self.fail_progress["sendMessage"] = 429
        with patch.object(bot.Bot, "open_rooms", autospec=True) as open_rooms:
            open_rooms.side_effect = lambda group: group.rooms.update(
                settings={"thread": 55}
            )
            self.tick_after_job()
            self.assertTrue(self.groups[-101].initialized)
            self.assertTrue(self.create_group(-101).start_panel_pending)
            self.assertFalse(self.methods("deleteMessage"))
            self.assertIn(-101, self.route.activations)
            self.clock += 9
            self.route.tick()
            self.assertFalse(self.methods("deleteMessage"))
            self.clock += 1
            self.route.tick()
            open_rooms.assert_called_once()
        self.assertIsNone(self.route.job)
        self.assertFalse(self.install_calls)
        self.assertFalse(self.create_group(-101).start_panel_pending)
        self.assertEqual(self.methods("sendMessage")[-1]["message_thread_id"], 83)
        self.assertEqual(
            self.methods("deleteMessage"), [{"chat_id": -101, "message_id": panel}]
        )

    def test_permanent_language_reply_failure_recovers_from_start_after_restart(self):
        self.ready = True
        self.start()
        self.fail_progress["sendMessage"] = 403
        self.tick_after_job()
        self.assertTrue(self.groups[-101].initialized)
        self.assertIn("/start", self.methods("editMessageText")[-1]["text"])
        self.assertFalse(self.methods("deleteMessage"))
        panel = self.route.panels[-101]
        self.groups[-101] = self.create_group(-101)
        self.route = telegram_setup.TelegramSetup(
            "api",
            telegram_api.request,
            self.activate,
            lambda *args: True,
            self.root,
            None,
            lambda user_id: False,
        )
        self.addCleanup(self.route.executor.shutdown)
        with patch.object(bot, "comfy_configured", return_value=True):
            self.start(thread=84)
        self.assertFalse(self.create_group(-101).start_panel_pending)
        self.assertEqual(self.methods("sendMessage")[-1]["message_thread_id"], 84)
        self.assertEqual(
            self.methods("deleteMessage"), [{"chat_id": -101, "message_id": panel}]
        )
        self.assertIsNone(self.create_group(-101).start_progress_id)
        self.assertFalse(self.install_calls)

    def test_language_reply_timeout_leaves_bot_and_other_group_operable(self):
        self.ready = True
        self.start(thread=83)
        panel = self.route.panels[-101]
        self.fail_progress["sendMessage"] = TimeoutError("connection interrupted")
        self.tick_after_job()
        self.assertTrue(self.create_group(-101).start_panel_pending)
        self.assertIn("/start", self.methods("editMessageText")[-1]["text"])
        self.assertFalse(self.methods("deleteMessage"))

        self.start(chat=-102)
        self.tick_after_job()
        self.assertTrue(self.groups[-102].initialized)
        self.assertTrue(self.create_group(-101).start_panel_pending)

        with patch.object(bot, "comfy_configured", return_value=True):
            self.fail_progress["sendMessage"] = IncompleteRead(b"partial")
            self.start(thread=84)
            self.assertTrue(self.create_group(-101).start_panel_pending)
            self.start(thread=84)
        self.assertFalse(self.create_group(-101).start_panel_pending)
        self.assertEqual(
            self.methods("deleteMessage")[-1], {"chat_id": -101, "message_id": panel}
        )
        self.assertFalse(self.install_calls)

    def test_restarts_after_language_delivery_and_cleans_only_recorded_progress(self):
        self.ready = True
        self.start()
        panel = self.route.panels[-101]
        self.fail_progress["deleteMessage"] = 429
        self.tick_after_job()
        group = self.create_group(-101)
        self.assertFalse(group.start_panel_pending)
        self.assertEqual(group.start_progress_id, panel)
        self.calls.clear()
        self.route = telegram_setup.TelegramSetup(
            "api",
            telegram_api.request,
            self.activate,
            lambda *args: True,
            self.root,
            None,
            lambda user_id: False,
        )
        self.addCleanup(self.route.executor.shutdown)
        self.route.restore_completed_progress(self.create_group(-102))
        self.route.restore_completed_progress(group)
        self.assertEqual(
            self.calls, [("deleteMessage", {"chat_id": -101, "message_id": panel})]
        )
        self.assertIsNone(self.create_group(-101).start_progress_id)

    def test_worker_failure_categories_do_not_expose_host_details(self):
        from setup_host import CHECKPOINT, install_asset
        from urllib.error import URLError

        self.pending.set()
        target = self.root / "model.safetensors"
        stream = io.BytesIO(b"payload")
        with (
            patch("setup_host.urlopen", return_value=stream),
            patch.object(
                stream,
                "read",
                side_effect=[b"partial", ConnectionResetError("/secret/download")],
            ),
        ):
            with self.assertRaises(ConnectionResetError) as interrupted:
                install_asset(CHECKPOINT, target)
        self.assertFalse(target.exists())
        self.assertFalse(list(self.root.glob(".telechant-*")))
        for error, expected in (
            (interrupted.exception, "download was interrupted"),
            (telegram_setup.HostSetupBusy("/secret/lock"), "Another process"),
            (AssetVerificationError("/secret/model"), "failed verification"),
            (WorkflowAccessError("/secret"), "permissions and links"),
            (RepairChangedError("/secret"), "changed after you confirmed"),
            (RestoreError(Path("/secret/workflow.old-1.json")), "workflow.old-1.json"),
            (URLError("/secret/downloader"), "download was interrupted"),
            (SpaceError("/secret", 3 * 2**30), "at least 3.0 GiB more"),
            (
                EnvironmentsError([(Path("/secret/.venv"), "3.15.1")]),
                ".venv (Python 3.15.1). It needs Python 3.10–3.14.",
            ),
        ):
            with self.subTest(error=type(error).__name__):
                self.failure = error
                self.confirm(self.offer())
                try:
                    self.route.job[2].result(timeout=3)
                except (OSError, SetupError):
                    pass
                self.route.tick()
                text = self.methods("editMessageText")[-1]["text"]
                self.assertIn(expected, text)
                self.assertIn("/start", text)
                self.assertNotIn("/secret", text)
                self.assertFalse(self.methods("deleteMessage"))


class HostSetupLockTest(unittest.TestCase):
    def test_shared_host_lock_and_changed_plan_prevent_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installed = SetupPlan((), {})
            offered = plan(base=("SDXL",))
            with (
                patch.object(telegram_setup, "HOST_LOCK", root / "lock"),
                patch.object(telegram_setup, "setup", return_value=installed) as setup,
            ):

                def check_under_lock():
                    with self.assertRaises(TimeoutError):
                        telegram_setup.host_setup(root / "other-telechant")

                with (
                    telegram_setup.file_lock(root / "lock"),
                    bot.ThreadPoolExecutor(1) as writer,
                ):
                    writer.submit(check_under_lock).result(timeout=3)
                setup.assert_not_called()

                with self.assertRaises(telegram_setup.SetupError):
                    telegram_setup.host_setup(root, offered, 0, lambda: True)
                self.assertEqual(setup.call_count, 1)
                self.assertTrue(setup.call_args.kwargs["preview"])
                # A change of an option matters only if it was chosen.
                offered = plan()
                setup.return_value = plan(tagger=INSTALLED)
                for choice in (2, 3):
                    with self.assertRaisesRegex(SetupError, "changed"):
                        telegram_setup.host_setup(root, offered, choice, lambda: True)
                self.assertTrue(setup.call_args.kwargs["preview"])
                for choice in (0, 1):
                    telegram_setup.host_setup(root, offered, choice, lambda: True)
                    self.assertNotIn("preview", setup.call_args.kwargs)


class TelegramPollingRecoveryTest(unittest.TestCase):
    def test_login_and_polling_recover_from_truncated_telegram_response(self):
        phases = {
            "getMe": {"id": 42, "username": "qa_bot"},
            "getWebhookInfo": {"url": ""},
            "getUpdates": [],
        }

        for failed_phase in phases:
            with self.subTest(phase=failed_phase), tempfile.TemporaryDirectory() as tmp:
                stop = None
                attempts = []

                def register_signal(signum, handler):
                    nonlocal stop
                    stop = handler

                def network(request):
                    method = request.url.path.rsplit("/", 1)[-1]
                    if method not in phases:
                        return response(True)
                    attempts.append(method)
                    if method == failed_phase and attempts.count(method) == 1:
                        raise httpx.RemoteProtocolError("partial Telegram response")
                    if method == "getUpdates":
                        stop()
                    return response(phases[method])

                with (
                    patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "isolated-test"}),
                    bot_files(Path(tmp)),
                    patch.object(bot, "ROOMS_FILE", Path(tmp) / "rooms.json"),
                    patch.object(bot, "comfy_configured", return_value=False),
                    patch.object(bot.signal, "signal", register_signal),
                    patch(
                        "telegram_ptb.PtbTransport",
                        return_value=transport(network, network),
                    ),
                    patch.object(bot.time, "sleep") as sleep,
                    self.assertLogs(level="INFO"),
                ):
                    bot.main()
                self.assertEqual(attempts.count(failed_phase), 2)
                self.assertEqual(attempts[-1], "getUpdates")
                sleep.assert_called_once_with(5)
