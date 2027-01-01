import io
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from pathlib import Path
from queue import SimpleQueue
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from PIL import Image

from tests.fake_telegram import FakeTransport
from tests.patches import patch_comfy_requests, patch_users
from tests.test_setup_choice import Later
from tests.test_telegram_setup import plan
from app import main, status as status_module
from app.chat import photos, progress
from app.chat.bot import Bot
from app.chat.bot import jobs as bot_jobs
from app.comfy import jobs, process, state
from app.comfy.idle import IdleTimer
from app.messaging import telegram_api
from app.setup import assets
from app.setup.telegram_setup import host_run
from app.status import Status

API = "https://telegram.test"
REPLY = {"chat_id": -101, "reply_parameters": {"message_id": 7}}


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.clock = 100
        self.stack.enter_context(
            patch.object(status_module, "monotonic", lambda: self.clock)
        )
        self.status = self.stack.enter_context(
            patch_users(
                (assets, bot_jobs, host_run, main, process, progress),
                "status",
                Status(),
            )
        )
        self.root = Path(
            self.stack.enter_context(tempfile.TemporaryDirectory())
        ).resolve()
        self.stack.enter_context(
            patch.multiple(
                state,
                DATA=self.root,
                OUTPUT=self.root,
                ROOMS_FILE=self.root / "rooms.json",
                WORKFLOW=self.root / "workflow.json",
                COMFY_CLI="fake-comfy",
                COMFY_DIR=self.root,
                COMFY_PROFILE=self.root / "profile.json",
            )
        )
        self.calls = []

        def telegram(url, fields, **kwargs):
            method = url.rsplit("/", 1)[-1]
            self.calls.append((method, fields))
            return {"result": {"message_id": len(self.calls)}}

        self.stack.enter_context(
            patch.object(telegram_api, "_active_transport", FakeTransport(telegram))
        )
        self.renderer = Later()
        self.group = Bot(
            API, REPLY["chat_id"], IdleTimer(5), self.renderer, SimpleQueue()
        )

    def assert_status(self, state, share=None, finished=0):
        shown = self.status.now()
        self.assertEqual(
            (shown.state, shown.share, shown.finished), (state, share, finished)
        )

    def queue(self, workflow):
        self.group.queue_image_reply(REPLY, workflow, self.group.render_and_reply)

    def poll(self, get_updates, sleep):
        handlers = {}

        def stop():
            handlers[main.signal.SIGTERM](None, None)

        def telegram(api, method, fields, **kwargs):
            if method == "getMe":
                return {"result": {"username": "TestBot", "id": 42}}
            if method == "getWebhookInfo":
                return {"result": {"url": ""}}
            if method == "getUpdates":
                return {"result": get_updates(stop)}
            return {"result": True}

        with (
            ExitStack() as workers,
            patch.object(main, "telegram_request", telegram),
            patch.object(main, "comfy_configured", return_value=False),
            patch.object(main, "say"),
            patch.object(main.OwnerRegistration, "open"),
            patch.object(main.time, "sleep", sleep),
            patch.object(main.signal, "signal", side_effect=handlers.__setitem__),
        ):
            main.poll_bot(API, IdleTimer(5), workers)

    def test_install_and_disconnect_take_priority_during_render(self):
        entered, release = threading.Event(), threading.Event()

        def render(workflow, progress):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Test did not release the render")
            raise jobs.Cancelled

        settings = plan()
        data = replace(assets.CHECKPOINT, size=4)
        stream = MagicMock(spec=io.BytesIO)
        stream.__enter__.return_value = stream

        # io.BytesIO's context manager supplies the same interface as urlopen.
        def read(_):
            self.assertEqual(self.status.now().item, data.name)
            if stream.read.call_count == 1:
                self.assert_status("download")
                self.assertEqual(self.status.now().installation.downloaded, 0)
                return b"ab"
            self.assert_status("download", 0.5)
            report = self.status.now().installation
            self.assertEqual(
                (report.model, report.downloaded, report.total), (data.name, 2, 4)
            )
            self.assertTrue(report.stalled(report.activity + 301))
            self.assertFalse(report.stalled(report.activity + 299))
            raise OSError("Interrupted download")

        stream.read.side_effect = read

        def setup(args, root, *, preview=False, progress=None):
            if preview:
                self.assert_status("paint")
                return settings
            self.assert_status("fix")
            try:
                assets.install_asset(data, root / data.name)
            finally:
                self.assert_status("fix")

        with (
            ThreadPoolExecutor(1) as renderer,
            patch.object(bot_jobs, "start_comfy"),
            patch.object(bot_jobs, "render", side_effect=render),
            patch.object(host_run, "setup", side_effect=setup),
            patch.object(host_run, "file_lock", return_value=nullcontext()),
            patch.object(assets, "urlopen", return_value=stream),
        ):
            self.group.renderer = renderer
            self.queue({})
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaisesRegex(OSError, "Interrupted download"):
                    host_run.host_setup(self.root, settings, authorize=lambda: True)
                self.assert_status("paint")

                polls = iter(("short", "recover", "stop"))

                def get_updates(stop):
                    step = next(polls)
                    if step == "short":
                        raise OSError("Offline")
                    if step == "recover":
                        self.assert_status("offline")
                    else:
                        self.assert_status("paint")
                        stop()
                        self.assert_status("stop")
                    return []

                self.poll(get_updates, lambda _: setattr(self, "clock", 110))
            finally:
                release.set()
        self.assert_status("stop")

    def test_render_reports_launch_two_samplers_and_counts_partial_delivery(self):
        running = False
        image = {"filename": "result.png", "subfolder": "", "type": "temp"}
        image_count = 1
        uploads = 0
        picture = io.BytesIO()
        Image.new("RGB", (8, 8), "blue").save(picture, "PNG")

        def fetch(*args, **kwargs):
            resource = io.BytesIO(picture.getvalue())
            resource.headers = {}
            return resource

        def comfy_request(url, **kwargs):
            self.assertTrue(url.endswith("/queue"))
            if not running:
                self.assertIn(self.status.now().state, ("idle", "start"))
                raise OSError("ComfyUI has not started")
            return {"queue_running": [], "queue_pending": []}

        def comfy(*args, progress=None, **kwargs):
            nonlocal running
            if progress is None:
                self.assert_status("start")
                running = True
                return {"ok": True}
            self.assert_status("paint", finished=uploads)
            for node, done, total, stage in (
                ("1", 1, 4, "paint"),
                ("1", 2, 4, "paint"),
                ("2", 3, 4, "detail"),
            ):
                progress.on_event({"type": "executing", "class_type": "KSampler"})
                progress.on_event(
                    {
                        "type": "progress",
                        "node": node,
                        "completed": done,
                        "total": total,
                    }
                )
                self.assert_status(stage, done / total, finished=uploads)
            return {"ok": True, "data": {"images": [(image, None)] * image_count}}

        def upload(api, method, fields, kind, name, data):
            nonlocal uploads
            self.assertEqual(method, "sendPhoto")
            self.assert_status("detail", 0.75, finished=uploads)
            uploads += 1
            if uploads == 3:
                raise HTTPError(API, 400, "Rejected photo", {}, None)
            return {"result": {"message_id": 98 + uploads}}

        self.queue({})
        self.assert_status("idle")
        with (
            patch_comfy_requests(side_effect=comfy_request),
            patch.object(state, "COMFY_RUNNING", False),
            patch_users((process, jobs), "comfy", comfy),
            patch.object(process, "active_process_record", return_value=None),
            patch.object(
                process,
                "select_launch",
                return_value=SimpleNamespace(
                    environment={}, args=(), gpu_environment={}
                ),
            ),
            patch.object(process, "check_ready_comfy"),
            patch.object(process, "use_comfy_folders"),
            patch.object(process, "comfy_settings"),
            patch.object(jobs, "check_comfy_workspace"),
            patch.object(jobs, "post_comfy"),
            patch.object(jobs, "urlopen", side_effect=fetch),
            patch.object(photos, "upload", side_effect=upload),
        ):
            self.renderer.finish()
            self.renderer.started.result()
            self.assert_status("done", finished=1)
            self.clock += 3
            self.assert_status("idle", finished=1)

            image_count = 2
            self.queue({})
            self.renderer.finish()
            self.renderer.started.result()
        self.assert_status("failed", finished=2)
        self.assertEqual(self.status.now().reason, "telegram_failed")
        self.assertEqual(
            self.calls[-1][1]["text"],
            self.group.tr("telegram_partial", sent=1, total=2),
        )

    def test_missing_model_name_stays_in_telegram_and_out_of_status(self):
        private = "private-checkpoint.safetensors"
        workflow = {
            "1": {
                "class_type": "CheckpointLoaderSimple",
                "inputs": {"ckpt_name": private},
            },
            "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0]}},
        }
        self.queue(workflow)
        with (
            patch.object(process, "comfy_queue", return_value=False),
            patch.object(process, "check_ready_comfy"),
            patch.object(process, "use_comfy_folders"),
            patch_comfy_requests(
                return_value={
                    "CheckpointLoaderSimple": {
                        "input": {"required": {"ckpt_name": [[]]}}
                    }
                }
            ),
        ):
            self.renderer.finish()
        self.renderer.started.result()
        self.assert_status("failed")
        self.assertEqual(self.status.now().reason, "job_failed")
        self.assertNotIn(private, repr(self.status.now()))
        self.assertIn(private, self.calls[-1][1]["text"])

    def test_polling_hides_short_outages_and_recovers_after_ten_seconds(self):
        def get_updates(stop):
            if self.clock in (100, 105, 115, 120, 125):
                self.assert_status("offline" if self.clock == 125 else "idle")
                raise OSError("Offline")
            if self.clock == 110:
                self.assert_status("idle")
                raise HTTPError(
                    API,
                    429,
                    "Retry",
                    {},
                    io.BytesIO(b'{"parameters":{"retry_after":5}}'),
                )
            if self.clock == 130:
                self.assert_status("offline")
                return []
            self.assert_status("idle")
            stop()
            return []

        # Use separate recovery polls between the short and sustained outages.
        steps = iter((100, 105, 108, 110, 115, 120, 125, 130, 131))

        def poll_step(stop):
            self.clock = next(steps)
            if self.clock == 108:
                self.assert_status("idle")
                return []
            return get_updates(stop)

        self.poll(poll_step, lambda _: None)
