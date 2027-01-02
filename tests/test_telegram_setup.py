import io
import json
import tempfile
import threading
import unittest
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from queue import SimpleQueue
from string import Formatter
from unittest.mock import patch
from urllib.error import HTTPError

from tests.fake_telegram import FakeTransport
from app import translations
from app.chat import updates
from app.chat.bot import Bot
from app.chat.bot.rooms import Rooms, group_rooms_file
from app.comfy import state
from app.host.live import shorten, width
from app.messaging import telegram_api
from app.paths import ASSETS
from app.setup.assets import AssetVerificationError
from app.setup import gpu_selection, gpus
from app.setup.engine import EnvironmentsError, GPUChoiceRequired, GPUUnavailable
from app.setup.install_progress import Installation, InstallProgress
from app.setup.repair import RepairChangedError, RestoreError, WorkflowAccessError
from app.setup.setup_host import OptionPlan, SetupPlan
from app.setup.space import GIB, SpaceError
from app.setup.telegram_setup import TelegramSetup, host_run
from app.setup.telegram_setup import jobs as setup_jobs
from app.setup.telegram_setup.progress import (
    installation_failure,
    installation_text,
    recoverable_result,
)
from app.setup.telegram_setup.requests import StartRequest
from app.storage.files import SetupError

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
        self.route = TelegramSetup(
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
            patch.dict("os.environ", {}, clear=True),
            patch.object(state, "COMFY_ARGS", ()),
            patch.object(state, "ROOMS_FILE", self.root / "rooms.json"),
            patch.object(
                state, "WORKFLOW", ASSETS / "examples/text-to-image-hires.json"
            ),
            patch.object(
                telegram_api, "_active_transport", FakeTransport(self.telegram)
            ),
            patch.object(
                Bot,
                "open_rooms",
                lambda group, message: (
                    group.rooms.update(settings={"thread": 55}) or True
                ),
            ),
            patch.object(setup_jobs, "host_setup", self.setup_host),
            patch.object(setup_jobs.time, "monotonic", lambda: self.clock),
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
            raise host_run.SetupDenied
        if self.failure:
            raise self.failure
        self.ready = True
        return SetupPlan((), {}, self.options)

    def create_group(self, chat_id):
        return Bot("api", chat_id, None, None, SimpleQueue())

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
        return updates.handle_update(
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
        except (OSError, host_run.SetupDenied):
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
    def test_gpu_offer_retries_and_checks_owner_expiry_and_inventory(self):
        card = gpus.GPU(
            "nvidia", "RTX 3060", id="GPU-44f08ea2-3abb-7d35-2ce3-07c08f1658a5"
        )
        result = gpus.GPUResult(
            (card, gpus.GPU("amd", "Radeon"), gpus.GPU("nvidia", "RTX 4090"))
        )
        failed = gpus.GPUResult(reason="timeout")
        with (
            patch.object(
                self.route,
                "run_setup",
                side_effect=[
                    GPUUnavailable(failed, "timeout"),
                    GPUChoiceRequired(result),
                    GPUChoiceRequired(result),
                    (self.plan, None),
                ],
            ) as run,
            patch.object(
                gpus,
                "query_gpus",
                side_effect=[gpus.GPUResult(result.cards[1:]), result],
            ),
        ):
            self.start()
            self.route.job[2].exception(timeout=3)
            self.route.tick()
            timed_out = "host-setup:" + next(iter(self.route.offers))
            shown = self.methods("editMessageText")[-1]
            self.assertIn("30 seconds", shown["text"])
            self.assertIn(translations.translate("en", "gpu_retry_hint"), shown["text"])
            self.confirm(timed_out, action="r")
            self.route.job[2].exception(timeout=3)
            self.route.tick()
            prefix = "host-setup:" + next(iter(self.route.offers))
            shown = self.methods("editMessageText")[-1]
            self.assertEqual(len(shown["reply_markup"]["inline_keyboard"]), 4)
            self.assertNotIn(card.id, str(shown))
            self.confirm(prefix, user=8, action="g0")
            self.assertIsNone(self.route.job)
            self.confirm(prefix, action="g2")
            self.route.job[2].exception(timeout=3)
            self.route.tick()
            refreshed = "host-setup:" + next(iter(self.route.offers))
            self.confirm(prefix, action="g0")
            self.assertEqual(
                self.methods("answerCallbackQuery")[-1]["text"],
                translations.translate("en", "setup_expired"),
            )
            self.confirm(refreshed, action="g1")
            self.tick_after_job()
            self.assertEqual(run.call_args.args[0].gpu_card, result.cards[1])
            self.assertIsNone(gpus.read_choice(self.root / "data"))

    def test_gpu_launch_panel_denies_admin_and_keeps_choice_on_backend_mismatch(self):
        group = self.create_group(-101)
        group.initialized = True
        self.groups[-101] = group
        group.record_panel(None, "started", (123,))
        card = gpus.GPU("amd", "Radeon", id="GPU-0102030405060708")
        result = gpus.GPUResult((card, gpus.GPU("nvidia", "RTX 3060")))
        entry = "launch-gpu:-65:open"

        def press(data, user):
            prefix, _, action = data.rpartition(":")
            self.confirm(
                prefix,
                user=user,
                panel=123,
                action=action,
                **{
                    "from": {"id": 42},
                    "reply_markup": {"inline_keyboard": [[{"callback_data": data}]]},
                },
            )

        def finish():
            pending = self.route.gpu_pending[(-101, 123)]
            pending[2].result(timeout=3)
            self.route.tick()

        with (
            patch("platform.system", return_value="Linux"),
            patch.object(state, "EXTERNAL_COMFY", False),
            patch.object(gpus, "query_gpus", return_value=result) as scan,
            patch.object(
                gpu_selection, "installed_backend", return_value="nvidia"
            ) as backend,
            patch.object(group, "edit") as edit,
            patch.object(self.route, "show_offer"),
        ):
            press(entry, 8)
            self.assertEqual(
                self.methods("answerCallbackQuery")[-1]["text"],
                group.tr("group_access_general_owner"),
            )
            scan.assert_not_called()
            start = StartRequest(group, {}, {}, 7, optional=True)
            self.route.job = (start, True, Future())
            press(entry, 7)
            self.assertEqual(
                self.methods("answerCallbackQuery")[-1]["text"],
                group.tr("setup_installing"),
            )
            edit.assert_not_called()
            scan.assert_not_called()
            self.assertFalse(self.route.gpu_pending)
            start.repairing = True
            press(entry, 7)
            self.assertEqual(
                self.methods("answerCallbackQuery")[-1]["text"],
                group.tr("repair_running"),
            )
            edit.assert_not_called()
            self.assertFalse(self.route.gpu_pending)
            start.repairing = False
            check = Future()
            self.route.job = (start, False, check)
            press(entry, 7)
            press(entry, 7)
            edit.assert_called_once_with(123, group.tr("gpu_checking"), [])
            self.assertIsNone(self.route.gpu_pending[(-101, 123)][2])
            self.route.tick()
            scan.assert_not_called()
            check.set_result((plan(), None))
            self.route.tick()
            finish()
            scan.assert_called_once()
            select = edit.call_args.args[2][0][0]["callback_data"]
            press(select, 7)
            finish()
            self.assertIn(group.tr("gpu_reinstall"), edit.call_args.args[1])
            self.assertNotIn(group.tr("gpu_next"), edit.call_args.args[1])
            self.assertIsNone(gpus.read_choice(self.root / "data"))
            press(select, 7)
            self.assertEqual(
                self.methods("answerCallbackQuery")[-1]["text"],
                group.tr("setup_expired"),
            )
            backend.return_value = "amd"
            press(edit.call_args.args[2][0][0]["callback_data"], 7)
            finish()
            self.assertIn(group.tr("gpu_saved"), edit.call_args.args[1])
            self.assertTrue(gpus.read_choice(self.root / "data").matches(card))
            with patch.object(gpus, "write_json", side_effect=PermissionError):
                press(edit.call_args.args[2][0][0]["callback_data"], 7)
                finish()
            self.assertIn(group.tr("gpu_save_failed"), edit.call_args.args[1])
            self.assertNotIn(group.tr("gpu_saved"), edit.call_args.args[1])
            backend.return_value = "nvidia"
            press(edit.call_args.args[2][1][0]["callback_data"], 7)
            finish()
            self.assertIn(group.tr("gpu_no_id"), edit.call_args.args[1])
            self.assertNotIn(group.tr("gpu_saved"), edit.call_args.args[1])
            self.assertNotIn(group.tr("gpu_next"), edit.call_args.args[1])
            self.assertIsNone(gpus.read_choice(self.root / "data"))

            gpus.remember_choice(self.route.gpu_data, result, card)
            (self.root / ".env").write_text("COMFY_LAUNCH_ARGS=--default-device=0\n")
            press(entry, 7)
            finish()
            self.assertIn(group.tr("gpu_overridden"), edit.call_args.args[1])
            self.assertIn(card.label(group.language), edit.call_args.args[1])
            self.assertNotIn(group.tr("gpu_next"), edit.call_args.args[1])
            self.assertEqual(
                [
                    entry["callback_data"].rsplit(":", 1)[-1]
                    for row in edit.call_args.args[2]
                    for entry in row
                ],
                ["r", "menu"],
            )
            self.assertTrue(gpus.read_choice(self.route.gpu_data).matches(card))

            start = StartRequest(group, {}, {}, 7)
            plan_with_override = replace(self.plan, gpu_overridden=True)
            with (
                patch.object(
                    self.route, "run_setup", return_value=(plan_with_override, None)
                ),
                patch.object(self.route, "show") as show,
            ):
                plan_result, _ = self.route.confirm_install_gpu(start, result, 1)
                self.route.show_choice(self.route.offer(start, plan_result), 0)
            self.assertEqual(start.gpu_card, result.cards[1])
            self.assertTrue(gpus.read_choice(self.route.gpu_data).matches(card))
            self.assertIn(group.tr("gpu_overridden"), show.call_args.kwargs["text"])

    def test_waiting_gpu_choice_is_discarded_when_panel_or_host_state_changes(self):
        group = self.create_group(-101)
        group.initialized = True
        group.bot_id = 42
        card = gpus.GPU("amd", "Radeon", id="GPU-0102030405060708")
        result = gpus.GPUResult((card, gpus.GPU("nvidia", "RTX 3060")))
        start = StartRequest(group, {}, {}, 7)
        query = {
            "id": "click",
            "data": "launch-gpu:offer:g0",
            "from": {"id": 7},
            "message": {
                "date": 1,
                "chat": {"id": -101},
                "message_id": 123,
                "from": {"id": 42},
                "reply_markup": {
                    "inline_keyboard": [[{"callback_data": "launch-gpu:offer:g0"}]]
                },
            },
        }
        with (
            patch("platform.system", return_value="Linux"),
            patch.object(state, "EXTERNAL_COMFY", False),
            patch.object(
                state, "COMFY_PROFILE", self.root / "launch-profile.local.json"
            ),
            patch.object(gpus, "query_gpus") as scan,
            patch.object(gpus, "remember_choice") as save,
            patch.object(group, "edit") as edit,
        ):
            for change, notice in (
                ("replaced", None),
                ("installing", "setup_installing"),
                ("owner", "group_access_general_owner"),
            ):
                with self.subTest(change=change):
                    group.record_panel(None, "started", (123,))
                    self.route.gpu_settings["offer"] = (
                        (-101, 123),
                        7,
                        self.clock + 30,
                        result,
                    )
                    self.route.job = (start, False, Future())
                    self.route.handle_gpu_settings(group, query)
                    edit.assert_called_once_with(123, group.tr("gpu_checking"), [])
                    edit.reset_mock()

                    self.route.job = (
                        (start, True, Future()) if change == "installing" else None
                    )
                    if change == "replaced":
                        group.record_panel(None, "started", (124,))
                    with patch.object(
                        self.route, "is_owner", return_value=change != "owner"
                    ):
                        self.route.tick_gpu_settings(
                            self.clock, self.route.gpu_settings_blocker()
                        )

                    self.assertFalse(self.route.gpu_pending)
                    scan.assert_not_called()
                    save.assert_not_called()
                    if notice:
                        edit.assert_called_once()
                        self.assertIn(group.tr(notice), edit.call_args.args[1])
                        self.assertEqual(
                            edit.call_args.args[2],
                            group.launch_view(notice, prefix="started:")[1],
                        )
                    else:
                        edit.assert_not_called()
                    edit.reset_mock()

    def test_initial_language_panel_is_not_replaced_by_start(self):
        group = self.create_group(-101)
        group.initialized = group.start_panel_pending = True
        group.save_rooms()
        original = json.loads(group.rooms_file.read_text(encoding="utf-8"))
        self.calls.clear()
        message = {
            "chat": {"id": group.chat_id},
            "from": {"id": 7},
            "text": "/start",
            "message_id": 12,
            "message_thread_id": 29,
        }

        group.handle_message(message, "/start")
        heading, language_keys = group.language_view()
        self.assertEqual(
            self.methods("sendMessage"),
            [
                {
                    "chat_id": group.chat_id,
                    "message_thread_id": 29,
                    "reply_parameters": {
                        "message_id": 12,
                        "allow_sending_without_reply": True,
                    },
                    "text": heading,
                    "reply_markup": {
                        "inline_keyboard": [*language_keys, [group.launch_entry()]]
                    },
                }
            ],
        )
        self.assertEqual(group.panel_messages, {})
        original["start_panel_pending"] = False
        self.assertEqual(
            json.loads(group.rooms_file.read_text(encoding="utf-8")), original
        )
        initial_id = 1000 + len(self.calls)
        initial = {**message, "message_id": initial_id}
        with self.subTest("GPU eligibility"):
            self.assertTrue(group.accepts_gpu_panel(initial))
            self.assertFalse(
                self.create_group(group.chat_id).accepts_gpu_panel(initial)
            )

        group.handle_message({**message, "message_id": 13}, "/start")
        self.assertEqual(
            self.methods("sendMessage")[1:],
            [
                {
                    "chat_id": group.chat_id,
                    "message_thread_id": 29,
                    "text": group.tr("already_started"),
                    "reply_markup": {
                        "inline_keyboard": [[group.launch_entry("started:")]]
                    },
                }
            ],
        )
        started = group.current_panel(29, "started")
        self.assertEqual(group.panel_messages, {(29, "started"): (started,)})
        original["panel_messages"] = [[29, "started", [started]]]
        self.assertEqual(
            json.loads(group.rooms_file.read_text(encoding="utf-8")), original
        )
        self.assertEqual(
            self.methods("deleteMessages"),
            [{"chat_id": group.chat_id, "message_ids": [13]}],
        )
        self.assertFalse(self.methods("deleteMessage"))
        self.assertFalse(self.methods("editMessageReplyMarkup"))
        self.assertFalse(group.accepts_gpu_panel(initial))
        self.assertTrue(group.accepts_gpu_panel({**message, "message_id": started}))

    def test_gpu_buttons_follow_current_panels_across_topics_and_reload(self):
        group = self.create_group(-101)
        group.initialized = True
        self.groups[-101] = group
        result = gpus.GPUResult(
            (
                gpus.GPU("amd", "Radeon", id="GPU-0102030405060708"),
                gpus.GPU("nvidia", "RTX 3060"),
            )
        )
        open_button = "launch-gpu:-65:open"

        def press(data, message_id, topic, keyboard=None):
            prefix, _, action = data.rpartition(":")
            self.confirm(
                prefix,
                panel=message_id,
                action=action,
                **{
                    "from": {"id": 42},
                    "message_thread_id": topic,
                    "reply_markup": {
                        "inline_keyboard": keyboard or [[{"callback_data": data}]]
                    },
                },
            )
            return self.methods("answerCallbackQuery")[-1].get("text")

        def finish(message_id, prefix="started:"):
            self.route.gpu_pending[(-101, message_id)][2].result(timeout=3)
            self.route.tick()
            shown = self.methods("editMessageText")[-1]
            buttons = self.buttons(shown)
            self.assertEqual(buttons[-1], group.launch_entry(prefix))
            return buttons[0]["callback_data"]

        def start_panel(topic):
            self.start(thread=topic)
            return group.current_panel(topic, "started")

        with (
            patch("platform.system", return_value="Linux"),
            patch.object(state, "EXTERNAL_COMFY", False),
            patch.object(self.route, "offer_options"),
            patch.object(updates, "comfy_configured", return_value=True),
            patch.object(gpus, "query_gpus", return_value=result) as scan,
            patch.object(gpu_selection, "installed_backend", return_value="amd"),
            patch.object(gpus, "remember_choice") as save,
        ):
            group.initial_gpu_panel = (29, 123)
            self.assertIsNone(press(open_button, 123, 29))
            finish(123, "")
            scan.reset_mock()
            first = start_panel(29)
            self.assertIsNone(press(open_button, first, 29))
            pick = finish(first)
            second = start_panel(29)
            self.assertNotEqual(first, second)
            expired = group.tr("setup_expired")
            self.assertEqual(press(open_button, first, 29), expired)
            self.assertEqual(press(pick, first, 29), expired)
            self.assertEqual(press(open_button, first, 30), expired)
            scan.assert_called_once()
            save.assert_not_called()

            self.assertIsNone(press(open_button, second, 29))
            pick = finish(second)
            third = start_panel(30)
            self.assertEqual(press(open_button, second, 29), expired)
            self.assertEqual(press(pick, second, 29), expired)
            self.assertEqual(scan.call_count, 2)
            save.assert_not_called()

            # The live records for different kinds survive the Bot reloading its rooms.
            group.record_panel(31, "status", (third + 1,))
            group.record_panel(32, "settings", (third + 2,))
            self.groups[-101] = self.create_group(-101)
            for message_id, topic in ((third, 30), (third + 1, 31), (third + 2, 32)):
                self.assertIsNone(press(open_button, message_id, topic))
                prefix = "started:" if message_id == third else ""
                pick = finish(message_id, prefix)
                keyboard = self.methods("editMessageText")[-1]["reply_markup"][
                    "inline_keyboard"
                ]
                back = group.launch_entry(prefix)["callback_data"]
                retry = pick.rsplit(":", 1)[0] + ":r"
                before = scan.call_count
                saved_before = save.call_count
                press(back, message_id, topic, keyboard)
                self.assertEqual(press(pick, message_id, topic, keyboard), expired)
                self.assertEqual(press(retry, message_id, topic, keyboard), expired)
                self.assertEqual(scan.call_count, before)
                self.assertEqual(save.call_count, saved_before)
                self.assertFalse(self.route.gpu_pending)

                self.assertIsNone(press(open_button, message_id, topic))
                pick = finish(message_id, prefix)
                self.assertIsNone(press(pick, message_id, topic))
                finish(message_id, prefix)
            self.assertEqual(save.call_count, 3)

    def test_install_gpu_without_id_does_not_stop_setup_when_clear_fails(self):
        group = self.create_group(-101)
        start = StartRequest(group, {}, {}, 7)
        old = gpus.GPU("amd", "Radeon", id="GPU-0102030405060708")
        new = gpus.GPU("nvidia", "RTX 3060")
        result = gpus.GPUResult((old, new))
        gpus.remember_choice(self.route.gpu_data, result, old)
        with (
            patch.object(gpus, "query_gpus", return_value=result),
            patch.object(
                self.route,
                "run_setup",
                return_value=(replace(self.plan, gpu=new), None),
            ),
            patch.object(self.route, "show") as show,
        ):
            self.route.confirm_install_gpu(start, result, 1)
            self.assertIsNone(gpus.read_choice(self.route.gpu_data))
            with patch.object(gpus, "remember_choice", side_effect=PermissionError):
                plan, _ = self.route.confirm_install_gpu(start, result, 1)
            self.route.show_choice(self.route.offer(start, plan), 0)
            self.assertEqual(start.gpu_card, new)
            self.assertIn(group.tr("gpu_no_id"), show.call_args.kwargs["text"])
            self.assertIn(group.tr("gpu_clear_failed"), show.call_args.kwargs["text"])

    def test_gpu_return_revokes_buttons_when_telegram_cannot_confirm_admin(self):
        group = self.create_group(-101)
        group.initialized = True
        self.groups[-101] = group
        group.record_panel(29, "settings", (123,))
        back = group.launch_entry()
        result = gpus.GPUResult(
            (gpus.GPU("nvidia", "RTX 3060"), gpus.GPU("amd", "Radeon"))
        )
        self.route.gpu_settings["offer"] = ((-101, 123), 7, self.clock + 30, result)
        keyboard = [
            [{"callback_data": "launch-gpu:offer:g0"}],
            [{"callback_data": "launch-gpu:offer:r"}],
            [back],
        ]

        def press(prefix, action):
            self.confirm(
                prefix,
                panel=123,
                action=action,
                **{
                    "from": {"id": 42},
                    "message_thread_id": 29,
                    "reply_markup": {"inline_keyboard": keyboard},
                },
            )

        with (
            patch("platform.system", return_value="Linux"),
            patch.object(state, "EXTERNAL_COMFY", False),
            patch.object(gpus, "query_gpus") as scan,
            patch.object(gpus, "remember_choice") as save,
        ):
            with patch.object(group, "admin_status", return_value=False):
                press("launch:-65", "menu")
            self.assertIn("offer", self.route.gpu_settings)
            with patch("app.chat.bot.rooms.telegram_request", side_effect=TimeoutError):
                press("launch:-65", "menu")
            self.assertNotIn("offer", self.route.gpu_settings)
            for action in ("g0", "r"):
                press("launch-gpu:offer", action)
                self.assertEqual(
                    self.methods("answerCallbackQuery")[-1]["text"],
                    group.tr("setup_expired"),
                )
            scan.assert_not_called()
            save.assert_not_called()

    def test_install_options_list_other_cards_below_the_automatic_choice(self):
        group = self.create_group(-101)
        start = StartRequest(group, {}, {}, 7)
        nvidia = gpus.GPU("nvidia", "RTX 3060", 12 * GIB)
        amd = gpus.GPU("amd", "AMD Radeon(TM) 780M", reason="amd_windows")
        long_name = gpus.GPU("intel", "UHD " + "Long " * 20, reason="intel")
        identifier = "GPU-44f08ea2-3abb-7d35-2ce3-07c08f1658a5"
        private = gpus.GPU("nvidia", f"private/path/{identifier}", reason="driver")
        single = replace(self.plan, gpu=nvidia)
        mixed = replace(single, gpu_unavailable=(amd, long_name, private))

        with patch.object(self.route, "show") as show:
            for language in translations.LANGUAGES:
                with self.subTest(language=language):
                    group.language = language
                    self.route.show_choice(self.route.offer(start, mixed), 0)
                    text = show.call_args.kwargs["text"]
                    lines = text.splitlines()
                    selected = "• " + group.tr("gpu_line", name=nvidia.label(language))
                    first = lines.index(selected) + 1
                    expected = [
                        group.tr(
                            "gpu_detected_unavailable",
                            name=label,
                            reason=group.tr("gpu_" + card.reason),
                        )
                        for card, label in (
                            (amd, "AMD Radeon 780M"),
                            (long_name, long_name.label(language, columns=60)),
                            (private, "NVIDIA"),
                        )
                    ]
                    self.assertEqual(lines[first : first + 3], expected)
                    self.assertNotIn("private/path", text)
                    self.assertNotIn(identifier, text)

                    for inventory in (
                        None,
                        gpus.GPUResult((nvidia, gpus.GPU("nvidia", "RTX 4090"), amd)),
                    ):
                        start.gpu_inventory = inventory
                        self.route.show_choice(self.route.offer(start, single), 0)
                        text = show.call_args.kwargs["text"]
                        self.assertIn(selected, text)
                        self.assertTrue(all(line not in text for line in expected))
                    start.gpu_inventory = None

    def test_windows_gpu_names_and_install_confirmation(self):
        group = self.create_group(-101)
        start = StartRequest(group, {}, {}, 7)
        model = "AMD Radeon RX 6800/6800 XT"
        series = "Radeon RX550/550 Series"
        chipset = "Intel G33/G31 Express Chipset Family"
        wddm = " (Microsoft Corporation - WDDM 1.0)"
        cases = (
            # PCI vendor, WMI name, expected cleaned name.
            ("1002", model, model),
            ("1002", f"{model}/6900 XT", f"{model}/6900 XT"),
            (
                "1002",
                "AMD Radeon RX 6600/6600 XT/6600M",
                "AMD Radeon RX 6600/6600 XT/6600M",
            ),
            ("1002", f"{model} / 6900 XT", f"{model} / 6900 XT"),
            (
                "1002",
                "Radeon RX 7900XT /RX 7900 XTX/ 7900 GRE",
                "Radeon RX 7900XT /RX 7900 XTX/ 7900 GRE",
            ),
            ("1002", "AMD Radeon RX 6850M XT/6800 S", "AMD Radeon RX 6850M XT/6800 S"),
            ("1002", series, series),
            ("1002", "AMD Radeon RX560 / 560 Series", "AMD Radeon RX560 / 560 Series"),
            ("8086", "Arc A770/A750", "Arc A770/A750"),
            ("8086", "Intel(R) G33/G31 Express Chipset Family", chipset),
            ("8086", "Intel(R) G33/G31 Express Chipset Family" + wddm, chipset + wddm),
            (
                "8086",
                "Intel G45/G43 Express Chipset Family",
                "Intel G45/G43 Express Chipset Family",
            ),
            ("1002", "AMD Radeon(TM) 780M", "AMD Radeon 780M"),
            ("8086", "Iris Xe Graphics", "Iris Xe Graphics"),
            ("8086", r"Intel drivers\cache", "Intel"),
            ("8086", "Intel drivers/cache/item", "Intel"),
            ("8086", "Intel drivers/shader cache/item", "Intel"),
            ("8086", "Intel drivers/local driver data/shader cache/item", "Intel"),
            ("1002", "synthetic/shader cache/item", "AMD"),
            ("1002", "synthetic/cache", "AMD"),
            ("1002", f"{model}/synthetic/cache", "AMD"),
            ("1002", f"{model} synthetic/cache", "AMD"),
            ("1002", f"synthetic/shader cache/{model}", "AMD"),
            ("1002", f"{model} /synthetic", "AMD"),
            ("1002", f"{model} extra", "AMD"),
            ("1002", f"{series}/synthetic/cache", "AMD"),
            ("1002", "Radeon RX550/cache Series", "AMD"),
            ("1002", "Radeon RX550/550 extra Series", "AMD"),
            ("8086", f"{chipset} extra", "Intel"),
            ("8086", f"{chipset} (synthetic - WDDM 1.0)", "Intel"),
            ("8086", f"{chipset} (Microsoft Corporation - WDDM 1/0)", "Intel"),
            ("8086", f"{chipset}{wddm}/synthetic/cache", "Intel"),
            ("8086", f"{chipset}{wddm} extra", "Intel"),
            ("8086", "Arc A770/A750" + wddm, "Intel"),
            ("8086", series, "Intel"),
            ("1002", "Arc A770/A750", "AMD"),
            ("10de", chipset + wddm, "NVIDIA"),
            ("1002", f"{model} 123456:synthetic_fixture_token", "AMD"),
            ("1002", f"{model} GPU-0102030405060708", "AMD"),
            ("1002", "Radeon RX 6800 GPU-0102030405060708", "AMD"),
            ("10de", "RTX 3060 GPU-44f08ea2-3abb-7d35-2ce3-07c08f1658a5", "NVIDIA"),
            ("8086", "Iris Xe Graphics 123456:synthetic_fixture_token", "Intel"),
        )
        rows = [
            {
                "PNPDeviceID": rf"PCI\VEN_{pci}&DEV_1234",
                "Name": name,
                "Memory": 16 * GIB,
            }
            for pci, name, _ in cases
        ]
        with (
            patch.object(gpus, "program", return_value="powershell.exe"),
            patch.object(gpus, "run_query") as query,
        ):
            query.return_value.returncode = 0
            query.return_value.stdout = json.dumps(rows).encode()
            cards = gpus.windows_cards().cards

        self.assertEqual(len(cards), len(cases))
        for card, (_, raw, expected) in zip(cards, cases):
            with self.subTest(wmi_name=raw):
                self.assertEqual(card.name, expected)
                self.assertEqual(card.memory, 16 * GIB)

        selected = gpus.GPU("nvidia", "RTX 3060")
        offer = replace(
            self.plan,
            gpu=selected,
            # Feed the original names to exercise confirmation's sanitization too.
            gpu_unavailable=tuple(
                replace(card, name=raw) for card, (_, raw, _) in zip(cards, cases)
            ),
        )

        with patch.object(self.route, "show") as show:
            for language in translations.LANGUAGES:
                with self.subTest(language=language):
                    group.language = language
                    self.route.show_choice(self.route.offer(start, offer), 0)
                    text = show.call_args.kwargs["text"]
                    expected_lines = []
                    suffix = group.tr("gpu_memory", name="", gb=16)
                    for card, (_, _, name) in zip(cards, cases):
                        vendor = gpus.LABELS[card.vendor]
                        if name != vendor and not name.startswith(vendor + " "):
                            name = f"{vendor} {name}"
                        expected_lines.append(
                            group.tr(
                                "gpu_detected_unavailable",
                                name=shorten(name, 60 - width(suffix)) + suffix,
                                reason=group.tr("gpu_" + card.reason),
                            )
                        )
                    lines = text.splitlines()
                    selected_line = "• " + group.tr(
                        "gpu_line", name=selected.label(language)
                    )
                    first = lines.index(selected_line) + 1
                    self.assertEqual(lines[first : first + len(cases)], expected_lines)

    def test_installation_layout_in_all_languages(self):
        group = self.create_group(-101)
        start = StartRequest(group, {}, {}, 7)
        tracker = start.installation = Installation()
        tracker.started = 0
        tracker.backend = "nvidia"
        tracker.engine_events = True
        step = InstallProgress("torch", 3, 60, 0, 1_400_000_000, None, None, 60)
        self.clock = 361
        for language, fraction in {
            "en": " (3/5)",
            "ja": "（3/5）",
            "zh-Hant": "（3／5）",
            "zh-Hans": "（3／5）",
        }.items():
            with self.subTest(language=language):
                group.language = language
                tr = group.tr
                text = installation_text(start, step, "setup_installing", {})
                lines = text.splitlines()
                self.assertEqual(
                    lines[0],
                    tr("install_engine", version="ComfyUI v0.50.0") + fraction,
                )
                for line, icon, name in zip(
                    lines[1:6],
                    ("✅", "✅", "⏳", "▫️", "▫️"),
                    ("source", "python", "torch", "packages", "check"),
                ):
                    self.assertTrue(
                        line.startswith(f"{icon} {tr('host_status_install_' + name)}")
                    )
                self.assertIn("1.4 GB", lines[3])
                self.assertIn(tr("install_elapsed", minutes=6), text)
                self.assertIn(tr("install_large", hardware="NVIDIA"), text)
                self.assertTrue(text.endswith(tr("install_stalled", minutes=5)))
                text = installation_text(
                    start, replace(step, downloaded=222_400_000), "setup_installing", {}
                )
                self.assertIn("222 MB", text)
                for size in (None, 0, 999_999, 1_000_000):
                    text = installation_text(
                        start, replace(step, downloaded=size), "setup_installing", {}
                    )
                    active = tr("host_status_install_torch")
                    if size == 1_000_000:
                        active += tr("install_downloaded", size="1 MB")
                    self.assertEqual(text.splitlines()[3], f"⏳ {active}")
                self.assertNotIn(
                    tr("install_stalled", minutes=5),
                    installation_text(
                        start,
                        replace(step, activity=self.clock),
                        "setup_installing",
                        {},
                    ),
                )
                tracker.engine_events = False
                fallback = installation_text(start, None, "setup_installing", {})
                self.assertEqual(len(fallback.splitlines()), 2)
                self.assertNotIn(fraction, fallback)
                self.assertEqual(
                    fallback,
                    installation_text(
                        start,
                        replace(step, step="check", order=5),
                        "setup_installing",
                        {},
                    ),
                )
                tracker.engine_events = True
                tracker.backend = "cpu"
                self.assertIn(
                    tr("install_wait"),
                    installation_text(start, step, "setup_installing", {}),
                )
                tracker.backend = "nvidia"
                tracker.engine_done = True
                model = replace(
                    step,
                    step="model",
                    order=6,
                    model="sd_xl_base_1.0.safetensors",
                    downloaded=6_900_000_000,
                    total=6_900_000_000,
                    activity=self.clock,
                )
                shown = installation_text(start, model, "setup_installing", {})
                self.assertEqual(shown.splitlines()[0], "✅ ComfyUI v0.50.0")
                self.assertIn("▓▓▓▓▓▓▓▓▓░ 99%", shown)
                self.assertIn(
                    "▓▓▓▓▓░░░░░ 48%",
                    installation_text(
                        start,
                        replace(model, downloaded=3_330_000_000),
                        "setup_installing",
                        {},
                    ),
                )
                self.assertNotIn(".safetensors", shown)
                self.assertIn(
                    "100%",
                    installation_text(
                        start, replace(model, complete=True), "setup_installing", {}
                    ),
                )
                self.assertNotIn(
                    "%",
                    installation_text(
                        start, replace(model, total=None), "setup_installing", {}
                    ),
                )
                tracker.engine_done = False
                model_only = installation_text(start, model, "setup_installing", {})
                self.assertEqual(
                    model_only.splitlines()[0],
                    tr("install_downloading_model", name="sd_xl_base_1.0"),
                )
                tiny = installation_text(
                    start, replace(model, downloaded=999_999), "setup_installing", {}
                )
                self.assertEqual(tiny.splitlines()[1], "░░░░░░░░░░ 0%")
                for seconds in (59, 60):
                    failure = installation_failure(
                        start,
                        "setup_failed_download",
                        {},
                        progress=step,
                        stopped=seconds,
                    )
                    expected = (
                        tr(
                            "install_stopped_at",
                            step=tr("host_status_install_torch"),
                            minute=1,
                        )
                        if seconds == 60
                        else tr(
                            "install_stopped_at_step",
                            step=tr("host_status_install_torch"),
                        )
                    )
                    self.assertEqual(failure.splitlines()[1], expected)
                failure = installation_failure(
                    start, "setup_failed_download", {}, True, progress=model
                )
                self.assertIn(
                    tr("install_download_model", name="sd_xl_base_1.0"), failure
                )
                self.assertTrue(failure.endswith(tr("install_network_retry")))
                for reason, values in (
                    ("setup_failed_space", {"missing": "3 GiB"}),
                    (
                        "setup_failed_python",
                        {"environments": ".venv", "needed": "3.10–3.14"},
                    ),
                    ("setup_needs_git", {"command": "telechant setup"}),
                    ("setup_startup_timeout", {}),
                    ("setup_failed_asset", {}),
                    ("setup_denied", {}),
                ):
                    failure = installation_failure(start, reason, values, progress=step)
                    self.assertTrue(failure.startswith(tr("install_failed")))
                    self.assertTrue(failure.endswith(tr(reason, **values)))
                with patch.object(setup_jobs.time, "monotonic", return_value=30):
                    self.assertIn(
                        tr("install_just_started"),
                        installation_text(start, None, "setup_installing", {}),
                    )

    def test_engine_completion_and_configuration_edit_the_same_panel(self):
        group = self.create_group(-101)
        start = StartRequest(group, {}, {}, 7)
        self.route.panels[start.panel] = 123
        tracker = start.installation = Installation()
        tracker.backend = "cpu"
        tracker.engine_events = True
        check = InstallProgress("check", 5, 80, 40, None, None, None, 90)
        self.route.install_text = "setup_startup_check", {}
        self.route.show_installation(start, check)
        tracker.engine_done = True
        self.route.show_installation(start, check)
        messages = self.methods("editMessageText")
        self.assertEqual(len(messages), 2)
        self.assertEqual(
            messages[-1]["text"].splitlines()[:2],
            ["✅ ComfyUI v0.50.0", group.tr("setup_checking")],
        )

        model = replace(
            check,
            step="model",
            order=6,
            started=95,
            downloaded=10**9,
            total=10**9,
            model="sd_xl_base_1.0.safetensors",
        )
        self.route.install_text = "setup_progress", {"item": model.model}
        self.route.show_installation(start, model)
        self.route.install_text = "setup_configuring", {}
        self.route.show_installation(start, replace(model, complete=True))
        messages = self.methods("editMessageText")
        self.assertEqual(len(messages), 4)
        self.assertEqual(
            messages[-1]["text"].splitlines()[:2],
            ["✅ ComfyUI v0.50.0", group.tr("setup_configuring")],
        )
        self.assertEqual({entry["message_id"] for entry in messages}, {123})
        self.assertFalse(self.methods("sendMessage"))

    def test_install_confirmation_fits_button_rows_in_every_language(self):
        token = self.offer().split(":")[1]
        group = self.route.offers[token].start.group
        for language in translations.LANGUAGES:
            with self.subTest(language=language):
                group.language = language
                self.route.show_choice(token, 0)
                shown = self.methods("editMessageText")[-1]
                keyboard = shown["reply_markup"]["inline_keyboard"]
                expected = [1, 1, 1, 1] if language == "ja" else [1, 1, 2]
                self.assertEqual(list(map(len, keyboard)), expected)
                for row in keyboard:
                    if len(row) > 1:
                        self.assertLessEqual(
                            max(width(entry["text"]) for entry in row), 18
                        )

    def test_engine_download_estimate_is_localized_for_every_backend(self):
        token = self.offer().split(":")[1]
        offer = self.route.offers[token]
        group = offer.start.group
        (model,) = offer.plan.base
        localized = {
            "en": (
                "ComfyUI v0.50.0 ({build}): needs about {disk} GiB of disk space. Download: {download}. This may take a while.",
                "about 1 GB",
                "several GB",
            ),
            "ja": (
                "ComfyUI v0.50.0（{build} 版）：空き容量は約 {disk} GiB 必要です。ダウンロードは{download}で、時間がかかることがあります。",
                "約 1 GB",
                "数 GB",
            ),
            "zh-Hant": (
                "ComfyUI v0.50.0（{build} 版）：需要約 {disk} GiB 磁碟空間，下載{download}，可能需要一段時間",
                "約 1 GB",
                "好幾 GB",
            ),
            "zh-Hans": (
                "ComfyUI v0.50.0（{build} 版）：需要约 {disk} GiB 磁盘空间，下载{download}，可能要等一会儿",
                "约 1 GB",
                "好几 GB",
            ),
        }
        for language, (template, small, large) in localized.items():
            group.language = language
            for backend, build, disk, download in (
                ("mac", "Mac", 4, small),
                ("cpu", "CPU", 4, small),
                ("nvidia", "NVIDIA", 12, large),
                ("amd", "AMD", 24, large),
            ):
                with self.subTest(language=language, backend=backend):
                    original = f"ComfyUI v0.50.0 ({backend}; about {disk:.1f} GiB of disk space)"
                    offer.plan = replace(
                        offer.plan,
                        base=(original, model),
                        engine=("0.50.0", backend, disk * GIB),
                    )
                    self.route.show_choice(token, 0)
                    lines = self.methods("editMessageText")[-1]["text"].splitlines()
                    estimate = template.format(
                        build=build, disk=f"{disk:.1f}", download=download
                    )
                    self.assertIn(f"• {estimate}", lines)
                    self.assertIn(f"• {model}", lines)
                    self.assertEqual(offer.plan.base, (original, model))
                    if language != "en":
                        self.assertNotIn(f"• {original}", lines)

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
                patch.object(Bot, "open_rooms") as open_rooms,
                patch.object(Bot, "save_rooms") as save_rooms,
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
                self.assertFalse(group_rooms_file(-101).exists())
                self.assertEqual(self.route.offers, offers)
                self.assertEqual(self.route.panels, panels)
                self.assertFalse(self.route.waiting)
                self.assertIsNone(self.route.job)

        self.start(user=10, **{"from": {"id": 10, "language_code": "ja"}})
        self.assertEqual(
            self.methods("sendMessage")[-1]["text"],
            translations.translate("ja", "group_activation_denied"),
        )
        group_rooms_file(-101).write_text(
            '{"initialized": false, "language": "zh-Hant"}', encoding="utf-8"
        )
        self.start(user=10, **{"from": {"id": 10, "language_code": "ja"}})
        self.assertEqual(
            self.methods("sendMessage")[-1]["text"],
            translations.translate("zh-Hant", "group_activation_denied"),
        )

    def test_non_general_install_keeps_the_same_panel_for_the_result(self):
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
        self.assertFalse(group_rooms_file(-101).exists())
        self.confirm(data)
        self.assertIn("Installing", self.methods("answerCallbackQuery")[-1]["text"])
        self.pending.set()
        self.tick_after_job()
        self.assertEqual(len(self.install_calls), 1)
        self.assertTrue(self.groups[-101].initialized)
        self.assertFalse(self.methods("deleteMessage"))
        self.assertEqual(self.methods("editMessageText")[-1]["message_id"], panel)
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

    def test_unchanged_install_progress_is_skipped_and_steps_bypass_the_interval(self):
        token = self.offer().split(":")[1]
        start = self.route.offers[token].start
        self.route.install_file.parent.mkdir()
        self.route.remember_install(start)
        step = InstallProgress("source", 1, 100, 100, 0, None, None, 100)
        self.route.install_text = "setup_progress", {"item": "ComfyUI"}
        self.route.show_installation(start, step)
        count = len(self.methods("editMessageText"))
        self.route.show_installation(start, replace(step, downloaded=10))
        self.assertEqual(len(self.methods("editMessageText")), count)
        self.route.install_text = "setup_progress", {"item": "ComfyUI v0.50.0"}
        self.route.show_installation(start, step)
        self.assertEqual(len(self.methods("editMessageText")), count)
        self.clock += 1
        self.route.install_text = "setup_startup_check", {}
        self.route.show_installation(
            start, replace(step, step="check", order=5, started=self.clock)
        )
        self.assertEqual(len(self.methods("editMessageText")), count + 1)
        self.assertEqual(
            self.methods("editMessageText")[-1]["text"],
            "⏳ Test startup\nJust started",
        )

    def test_install_progress_timeout_does_not_delay_the_result(self):
        self.route.install_file.parent.mkdir()
        data = self.offer()
        panel = self.route.panels[-101]
        pending = []

        def submit(api, method, fields, timeout):
            future = Future()
            pending.append((method, fields, future))
            return future

        self.route.submit = submit
        self.confirm(data)
        self.assertTrue(self.install_begun.wait(1))
        self.assertLessEqual(self.route.poll_timeout(), 5)
        self.assertEqual(
            json.loads(self.route.install_file.read_text(encoding="utf-8")),
            [
                {
                    "chat_id": -101,
                    "message_id": panel,
                    "panel": "start",
                    "language": "en",
                }
            ],
        )
        self.route.tick()
        self.assertEqual(len(pending), 1)
        pending[0][2].set_exception(TimeoutError())
        self.route.tick()
        self.clock += 59
        self.route.tick()
        self.assertEqual(len(pending), 1)
        self.failure = OSError()
        self.pending.set()
        self.tick_after_job()
        self.assertEqual(len(pending), 2)
        method, result, future = pending[-1]
        self.assertEqual(method, "editMessageText")
        self.assertEqual(
            (result["message_id"], result["text"]),
            (
                panel,
                "❌ Installation did not finish\n"
                + translations.translate("en", "setup_failed"),
            ),
        )
        self.assertTrue(self.route.install_file.exists())
        future.set_result({"ok": True})
        self.route.tick()
        self.assertFalse(self.route.install_file.exists())
        self.assertEqual(self.route.poll_timeout(), 25)

    def test_interrupted_install_reuses_panel_and_discards_invalid_records(self):
        path = self.route.install_file
        path.parent.mkdir()
        path.write_text(
            json.dumps([{"chat_id": -101, "message_id": 123, "panel": "options"}]),
            encoding="utf-8",
        )
        self.assertEqual(
            self.route.restore_interrupted(self.create_group), {(-101, "options")}
        )
        self.assertEqual(self.methods("editMessageText")[-1]["message_id"], 123)
        self.assertEqual(
            self.methods("editMessageText")[-1]["text"],
            translations.translate("en", "install_interrupted"),
        )
        self.assertFalse(path.exists())
        self.assertEqual(self.route.restore_interrupted(self.create_group), set())
        self.assertEqual(len(self.methods("editMessageText")), 1)
        for bad in (
            "{",
            "[" * 2000 + "]" * 2000,
            '[{"chat_id": -101, "message_id": true, "panel": "start"}]',
            '[{"chat_id": -101, "message_id": 2147483648, "panel": "start"}]',
            '[{"chat_id": -4503599627370496, "message_id": 123, "panel": "start"}]',
            '[{"chat_id": '
            + "-"
            + "9" * 5000
            + ', "message_id": 123, "panel": "start"}]',
        ):
            path.write_text(bad, encoding="utf-8")
            self.assertEqual(self.route.restore_interrupted(self.create_group), set())
            self.assertFalse(path.exists())

    def test_restart_notice_uses_the_language_from_installation(self):
        path = self.route.install_file
        path.parent.mkdir()
        for language in translations.LANGUAGES:
            with self.subTest(language=language):
                group = self.create_group(-101)
                group.language = language
                start = StartRequest(group, {}, {}, 7)
                self.route.panels[start.panel] = 123
                self.route.remember_install(start)
                [record] = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(record["language"], language)

                def group_after_restart(chat_id):
                    restored = self.create_group(chat_id)
                    restored.language = "ja" if language == "en" else "en"
                    return restored

                self.assertEqual(
                    self.route.restore_interrupted(group_after_restart), {-101}
                )
                self.assertEqual(
                    self.methods("editMessageText")[-1]["text"],
                    translations.translate(language, "install_interrupted"),
                )
                self.assertFalse(path.exists())
        record["language"] = ["unsupported"]
        path.write_text(json.dumps([record]), encoding="utf-8")
        self.assertEqual(self.route.restore_interrupted(self.create_group), {-101})
        self.assertEqual(
            self.methods("editMessageText")[-1]["text"],
            translations.translate("en", "install_interrupted"),
        )

    def test_model_stall_ignores_install_activity_and_startup_check_has_no_warning(
        self,
    ):
        group = self.create_group(-101)
        start = StartRequest(group, {}, {}, 7)
        tracker = start.installation = Installation()
        tracker.backend = "cpu"
        tracker.engine_events = True
        for stage in ("check", "model"):
            if stage == "model":
                tracker.engine_done = True
                tracker.update(stage, 0, 100, "sd_xl_base_1.0.safetensors")
            else:
                tracker.update(stage)
            now = tracker.current.started + 361
            tracker.engine_activity(now)
            self.assertEqual(tracker.current.activity, tracker.current.started)
            with patch.object(setup_jobs.time, "monotonic", return_value=now):
                text = installation_text(start, tracker.current, "setup_checking", {})
            self.assertEqual(
                group.tr("install_stalled", minutes=6) in text, stage == "model"
            )

    def test_recoverable_result_preserves_setup_text_and_redacts_paths(self):
        paths = (
            "/start/secret",
            "see /Users/me/ComfyUI",
            r"C:\Users\me",
            "~/start/x",
            "/settings/me/x",
            "、/Users/me",
            "a/start/b",
            "/start /Users/me/x",
            "（/home/me/x）",
            r"\\srv\x",
            "/startup/me/x",
            "/start-me/x",
            "file:///start/x",
        )
        samples = {"step": 3, "total": 5, "done": 2, "unit": "GB"}
        formatter = Formatter()
        group = self.create_group(-101)
        for language, catalog in translations.CATALOGS.items():
            group.language = language
            for key, template in catalog.items():
                if not key.startswith(("setup_", "install_", "repair_")):
                    continue
                with self.subTest(language=language, key=key):
                    values = {
                        name: samples.get(name, "X")
                        for _, name, _, _ in formatter.parse(template)
                        if name is not None
                    }
                    text = group.tr(key, **values)
                    self.assertEqual(recoverable_result(group.tr, text, ()), text)
            for path in paths:
                with self.subTest(language=language, path=path):
                    self.assertEqual(recoverable_result(group.tr, path, ()), "…")

    def finish_install_before_admin_check(self, choice=0):
        data = self.offer()
        self.pending.set()
        self.confirm(data, action=f"i{choice}")
        start, _, job = self.route.job
        job.result(timeout=5)
        self.assertTrue(self.ready)
        return start

    def test_successful_install_is_reported_if_admin_check_times_out(self):
        self.route.install_file.parent.mkdir()
        start = self.finish_install_before_admin_check()
        self.fail_progress["getChatMember"] = TimeoutError()
        self.fail_progress["editMessageText"] = OSError("offline")
        self.route.tick()
        original = self.methods("editMessageText")[-1]
        tr = start.group.tr
        self.assertEqual(
            original["text"], f"{tr('install_complete')}\n{tr('setup_try_start_again')}"
        )
        self.assertNotIn(-101, self.groups)
        self.assert_replayed_result(original)

    def test_successful_install_is_reported_if_owner_is_no_longer_admin(self):
        start = self.finish_install_before_admin_check()
        self.admins.remove((-101, 7))
        self.route.tick()
        tr = start.group.tr
        self.assertEqual(
            self.methods("editMessageText")[-1]["text"],
            f"{tr('install_complete')}\n{tr('setup_denied')}",
        )
        self.assertNotIn(-101, self.groups)

    def test_result_with_failed_option_and_admin_explanation_is_replayed_unchanged(
        self,
    ):
        path = self.route.install_file
        path.parent.mkdir()
        self.options = {"Upscaler": SpaceError("/secret", 3 * GIB)}
        start = self.finish_install_before_admin_check(choice=3)
        self.admins.remove((-101, 7))
        self.fail_progress["editMessageText"] = OSError("offline")
        self.route.tick()
        original = self.methods("editMessageText")[-1]
        tr = start.group.tr
        text = original["text"]
        self.assertTrue(text.startswith(tr("setup_result")))
        self.assertIn(tr("setup_upscaler"), text)
        self.assertIn("The host needs at least 3.0 GiB", text)
        self.assertIn(tr("setup_tagger_done"), text)
        self.assertTrue(text.endswith(tr("setup_denied")))
        self.assertEqual(original["reply_markup"]["inline_keyboard"], [])
        self.assert_replayed_result(original)

    def assert_replayed_result(self, original):
        path = self.route.install_file
        [record] = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["result"], original["text"])

        restarted = TelegramSetup(
            "api",
            telegram_api.request,
            self.activate,
            lambda *_: True,
            self.root,
            None,
            lambda _: True,
        )
        self.addCleanup(restarted.executor.shutdown)
        self.assertEqual(restarted.restore_interrupted(self.create_group), {-101})
        replay = self.methods("editMessageText")[-1]
        self.assertEqual(replay, original)
        self.assertFalse(path.exists())

    def test_pending_install_result_is_restored_without_paths_or_retry_buttons(self):
        group = self.create_group(-101)
        start = StartRequest(group, {}, {}, 7)
        path = self.route.install_file
        path.parent.mkdir()
        self.route.panels[start.panel] = 123
        self.route.remember_install(start)
        self.fail_progress["editMessageText"] = OSError("offline")
        self.route.show(
            start,
            text=group.tr("install_failed")
            + "\n/secret/model\n"
            + group.tr("install_network_retry"),
            keyboard=[[{"text": "Retry", "callback_data": "expired"}]],
        )
        expected = (
            group.tr("install_failed") + "\n…\n" + group.tr("install_network_start")
        )
        [record] = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["result"], expected)
        self.assertNotIn("/secret", path.read_text(encoding="utf-8"))

        restarted = TelegramSetup(
            "api",
            telegram_api.request,
            self.activate,
            lambda *_: True,
            self.root,
            None,
            lambda _: True,
        )
        self.addCleanup(restarted.executor.shutdown)
        self.assertEqual(restarted.restore_interrupted(self.create_group), {-101})
        edit = self.methods("editMessageText")[-1]
        self.assertEqual((edit["message_id"], edit["text"]), (123, expected))
        self.assertEqual(edit["reply_markup"]["inline_keyboard"], [])
        self.assertFalse(path.exists())

    def test_host_and_telegram_use_the_same_model_percentage(self):
        from app.host.status_screen import status_lines
        from app.status import Snapshot

        group = self.create_group(-101)
        start = StartRequest(group, {}, {}, 7)
        asset = "sd_xl_base_1.0.safetensors"
        for done, complete, percent in (
            (995, False, 99),
            (1000, False, 99),
            (1000, True, 100),
        ):
            progress = InstallProgress("model", 6, 0, 0, done, 1000, asset, 0, complete)
            snapshot = Snapshot(
                "download", 0, asset, done / 1000, installation=progress
            )
            host, *_ = status_lines("en", snapshot, True, 0, 0, {asset: "SDXL"})
            telegram = installation_text(start, progress, "setup_progress", {})
            self.assertIn(f"{percent}%", host)
            self.assertIn(f"{percent}%", telegram)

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
        self.assertFalse(self.methods("deleteMessage"))
        self.assertEqual(self.methods("editMessageText")[-1]["message_id"], panel)

    def test_existing_ready_host_activates_without_install_access(self):
        self.ready = True
        self.start(user=8)
        self.tick_after_job()
        self.assertTrue(self.groups[-101].initialized)
        self.assertFalse(self.route.offers)
        self.assertFalse(self.install_calls)

        def telegram(url, fields=None, **kwargs):
            response = self.telegram(url, fields, **kwargs)
            if url.endswith("/createForumTopic"):
                return {"result": {"message_thread_id": 50 + len(self.calls)}}
            return response

        def first_panel_error(url, code):
            payload = {"description": "test panel failure"}
            if code == 429:
                payload["parameters"] = {"retry_after": 17}
            return HTTPError(
                url, code, "panel failure", {}, io.BytesIO(json.dumps(payload).encode())
            )

        with (
            patch.object(Bot, "open_rooms", Rooms.open_rooms),
            patch.object(Bot, "status_view", return_value=("Status", [])),
            patch.object(telegram_api, "_active_transport", FakeTransport(telegram)),
        ):
            for chat, code in ((-102, 403), (-103, 429)):
                with self.subTest(code=code):
                    self.admins.add((chat, 8))
                    self.start(chat=chat, user=8)
                    self.fail_progress["sendMessage"] = first_panel_error(
                        "api/sendMessage", code
                    )
                    self.tick_after_job()
                    group = self.groups[chat]
                    self.assertFalse(group.initialized)
                    if code == 403:
                        self.assertIn(
                            group.tr("topic_permission"),
                            [
                                fields["text"]
                                for fields in self.methods("sendMessage")
                                if fields["chat_id"] == chat
                            ],
                        )
                        self.assertNotIn(chat, self.route.activations)
                        continue
                    _, due, attempts = self.route.activations[chat]
                    self.assertEqual((due, attempts), (self.clock + 17, 1))
                    sent = len(self.methods("sendMessage"))
                    self.clock = due - 1
                    self.route.tick()
                    self.assertEqual(len(self.methods("sendMessage")), sent)
                    self.assertFalse(group.initialized)
                    self.clock = due
                    self.route.tick()
                    self.assertTrue(group.initialized)
                    self.assertFalse(group.start_panel_pending)
                    self.assertNotIn(chat, self.route.activations)
                    topic = group.rooms["settings"]["thread"]
                    self.assertIsNotNone(group.current_panel(topic, "settings"))
                    self.assertEqual(
                        [
                            fields["name"]
                            for fields in self.methods("createForumTopic")
                            if fields["chat_id"] == chat
                        ].count("settings"),
                        1,
                    )

            group = self.create_group(-104)
            self.admins.add((-104, 8))
            self.fail_progress["sendMessage"] = first_panel_error(
                "api/sendMessage", 400
            )
            with self.assertRaises(HTTPError) as raised:
                group.open_rooms({"chat": {"id": -104}, "from": {"id": 8}})
            with raised.exception as error:
                self.assertEqual(error.code, 400)
                self.assertEqual(json.load(error)["description"], "test panel failure")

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
        self.assertFalse(self.methods("deleteMessage"))
        self.assertEqual(self.methods("editMessageText")[-1]["message_id"], panel)
        result = self.methods("editMessageText")[-1]
        self.assertNotIn("/secret", str(self.calls))
        self.assertIn(
            "Hires upscaling\n❌ Installation did not finish\nThe host needs at least 3.0 GiB",
            result["text"],
        )
        self.assertIn(
            "Image to tags\n❌ Installation did not finish\nHost setup could not finish",
            result["text"],
        )
        [[retry]] = result["reply_markup"]["inline_keyboard"]
        self.ready_plan = plan()
        data, action = retry["callback_data"].rsplit(":", 1)
        self.confirm(data, panel=panel, action=action)
        self.tick_after_job()
        # What failed is chosen again, and nothing is installed without a press.
        shown = self.methods("editMessageText")[-1]
        self.assertEqual(len(self.install_calls), 1)
        self.assertEqual(self.chosen(shown), 3)
        self.options = {}
        self.confirm(self.data(shown), panel=panel, action="i3")
        self.tick_after_job()
        shown = self.methods("editMessageText")[-1]
        self.assertIn("✅ Hires upscaling", shown["text"])
        self.assertIn("✅ Image to tags", shown["text"])
        self.assertFalse(shown["reply_markup"]["inline_keyboard"])

    def test_worker_failure_categories_do_not_expose_host_details(self):
        from urllib.error import URLError

        from app.setup.assets import CHECKPOINT, install_asset

        self.pending.set()
        target = self.root / "model.safetensors"
        stream = io.BytesIO(b"payload")
        with (
            patch("app.setup.assets.urlopen", return_value=stream),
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
            (interrupted.exception, "Check the computer’s connection"),
            (host_run.HostSetupBusy("/secret/lock"), "Another process"),
            (AssetVerificationError("/secret/model"), "failed verification"),
            (WorkflowAccessError("/secret"), "permissions and links"),
            (RepairChangedError("/secret"), "changed after you confirmed"),
            (RestoreError(Path("/secret/workflow.old-1.json")), "workflow.old-1.json"),
            (URLError("/secret/downloader"), "Check the computer’s connection"),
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
