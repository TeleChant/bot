import io
import json
import tempfile
import threading
import unittest
from copy import deepcopy
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch
from urllib.error import HTTPError

from tests.fake_telegram import FakeTransport
from app import translations
from app.chat import updates
from app.chat.bot import Bot
from app.chat.bot.rooms import Rooms, group_rooms_file
from app.comfy import state
from app.host.live import width
from app.messaging import telegram_api
from app.paths import ASSETS
from app.setup.assets import AssetVerificationError
from app.setup.engine import EnvironmentsError
from app.setup.repair import RepairChangedError, RestoreError, WorkflowAccessError
from app.setup.setup_host import OptionPlan, SetupPlan
from app.setup.space import SpaceError
from app.setup.telegram_setup import TelegramSetup, host_run
from app.setup.telegram_setup import jobs as setup_jobs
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
                lambda group: group.rooms.update(settings={"thread": 55}),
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
        self.assertFalse(group_rooms_file(-101).exists())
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
            patch("app.chat.bot.rooms.tag_workflow_configured", return_value=False),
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
            self.fail_progress["sendMessage"] = first_panel_error(
                "api/sendMessage", 400
            )
            with self.assertRaises(HTTPError) as raised:
                group.open_rooms()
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
            (interrupted.exception, "download was interrupted"),
            (host_run.HostSetupBusy("/secret/lock"), "Another process"),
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
