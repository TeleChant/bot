import io
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import tests
from PIL import Image

from app import main
from app.chat import delivery, progress
from app.chat.bot import Bot, jobs as bot_jobs, panels
from app.chat.covers import CoverUpdates
from app.comfy import jobs, state, tagger
from app.comfy.idle import IdleTimer
from app.host import status_screen
from app.messaging import telegram_api
from app.messaging.errors import RequestNotSent
from app.messaging.telegram_ptb import TransportError
from app.status import Status
from app.storage.output_folders import ROOT

API, GROUP, OTHER = "https://telegram.test", -101, -102


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.output = self.root / "output"
        (self.output / ROOT).mkdir(parents=True)
        stack.enter_context(
            patch.multiple(
                state,
                DATA=self.root,
                OUTPUT=self.output,
                INPUT=self.root,
                ROOMS_FILE=self.root / "rooms.json",
            )
        )
        self.post = stack.enter_context(patch.object(jobs, "post_comfy"))
        self.work, self.fetched, self.messages = [], [], []
        self.attempted, self.sent = [], []
        self.offline = threading.Event()
        self.next_id = 200
        self.in_batch = 1
        self.interrupt = None
        self.status = Status()
        for module in (bot_jobs, delivery, progress):
            stack.enter_context(patch.object(module, "status", self.status))
        self.start_render = stack.enter_context(patch.object(bot_jobs, "start_comfy"))
        for module in (jobs, tagger):
            stack.enter_context(patch.object(module, "start_comfy"))
        stack.enter_context(patch.object(jobs, "comfy", side_effect=self.render))
        stack.enter_context(patch.object(jobs, "urlopen", side_effect=self.view))
        stack.enter_context(patch.object(jobs, "check_comfy_workspace"))
        stack.enter_context(patch.object(delivery, "RETRY_SECONDS", 0.08))
        stack.enter_context(patch.object(delivery, "STOP_SECONDS", 0.4))
        stack.enter_context(patch.object(telegram_api, "_active_transport", self))
        self.idle = IdleTimer(5)

    def render(self, *args, **kwargs):
        self.work.append(threading.get_ident())
        images = []
        for index in range(self.in_batch):
            name = f"{len(self.work)}-{index}.png"
            image = {"filename": name, "subfolder": "", "type": "output"}
            Image.new("RGB", (8, 8), (40 * len(self.work), 40 * index, 0)).save(
                self.output / name
            )
            images.append((image, ("12", index, self.in_batch)))
        return {"ok": True, "data": {"images": images}}

    def view(self, url, **_):
        name = parse_qs(urlsplit(url).query)["filename"][0]
        self.fetched.append(name)
        resource = io.BytesIO((self.output / name).read_bytes())
        resource.headers = {}
        return resource

    def request(self, api, method, fields, timeout, **_):
        if method == "sendMessage" and fields.get("parse_mode") == "HTML":
            self.deliver(fields, "tags")
        if method == "editMessageText" and self.offline.is_set():
            raise RequestNotSent("offline")
        self.messages.append((method, fields))
        self.next_id += 1
        return {"result": {"message_id": self.next_id}}

    def upload(self, api, method, fields, kind, filename, content, **_):
        with Image.open(io.BytesIO(content)) as image:
            red, green, _ = image.getpixel((0, 0))
        self.deliver(fields, (round(red / 40), round(green / 40)))
        self.next_id += 1
        return {"result": {"message_id": self.next_id}}

    def deliver(self, fields, item):
        self.attempted.append((item, bool(fields.get("has_spoiler"))))
        if self.interrupt is not None:
            self.interrupt(fields, item)
        if self.offline.is_set():
            raise RequestNotSent("offline")
        self.sent.append(self.attempted[-1])

    def open_workers(self):
        self.covers = CoverUpdates(telegram_api.request, threaded=False)
        self.delivery = self.stack.enter_context(delivery.Delivery())
        self.renderer = self.stack.enter_context(ThreadPoolExecutor(1))

    def group(self, chat=GROUP):
        return Bot(
            API,
            chat,
            self.idle,
            self.renderer,
            SimpleQueue(),
            covers=self.covers,
            delivery=self.delivery,
        )

    @staticmethod
    def submit(group, message_id=10):
        group.queue_image_reply(
            {"chat_id": group.chat_id, "reply_parameters": {"message_id": message_id}},
            {},
            group.render_and_reply,
            owner=7,
        )
        return group.running[max(group.running)]

    def until(self, condition):
        deadline = time.monotonic() + 2
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(condition())

    def waiting(self, progress):
        return any(
            job.progress is progress and job.offline and not progress.sending
            for job in self.delivery.pending
        )

    def test_renders_next_job_offline_then_delivers_in_order_and_defers_only_limited_chat(
        self,
    ):
        self.open_workers()
        first, second = self.group(), self.group(OTHER)
        self.offline.set()
        a, a_progress = self.submit(first)
        self.until(lambda: self.waiting(a_progress))
        b, _ = self.submit(second)
        self.until(
            lambda: len(self.fetched) == 2
            and len(self.delivery.pending) == 2
            and self.idle.pending_render() == 0
        )
        self.assertEqual(self.idle.pending_render(), 0)
        self.assertEqual(self.idle.pending(), 2)
        self.assertFalse(a.done())
        self.assertFalse(first.is_owner(7))
        self.assertEqual(self.start_render.call_count, 2)
        self.assertEqual(self.post.call_count, 2)
        self.assertTrue(
            all(
                job.result.images[0].path and job.result.images[0].content is None
                for job in self.delivery.pending
            )
        )
        self.offline.clear()
        a.result(2)
        b.result(2)
        self.assertEqual(self.sent, [((1, 0), False), ((2, 0), False)])
        self.assertEqual(self.fetched, ["1-0.png", "2-0.png"])
        self.assertTrue(
            any(
                method == "editMessageText"
                and fields.get("text") == first.tr("delivery_waiting")
                for method, fields in self.messages
            )
        )

        limited = threading.Event()

        def rate_limit(fields, item):
            if fields["chat_id"] == GROUP and not limited.is_set():
                limited.set()
                raise HTTPError(
                    API, 429, "", {}, io.BytesIO(b'{"parameters":{"retry_after":1}}')
                )

        self.interrupt = rate_limit
        c, _ = self.submit(first)
        self.assertTrue(limited.wait(2))
        d, _ = self.submit(second)
        d.result(2)
        self.assertFalse(c.done())
        c.result(2)
        self.assertEqual(self.sent[-2:], [((4, 0), False), ((3, 0), False)])

    def test_partial_batch_resumes_unsent_only_and_tag_reply_uses_same_delivery(self):
        self.open_workers()
        group = self.group()
        self.in_batch = 3

        def disconnect(fields, item):
            if item == (1, 1):
                self.offline.set()
                self.interrupt = None

        self.interrupt = disconnect
        picture, picture_progress = self.submit(group)
        self.until(lambda: self.waiting(picture_progress))
        self.assertEqual(self.status.now().finished, 1)
        self.assertIsNotNone(self.delivery.pending[0].result.images[0].message_id)
        with (
            patch.object(bot_jobs, "download", return_value=b"downloaded"),
            patch.object(tagger, "tag_image", return_value="a & b") as describe,
        ):
            group.queue_job(
                {"chat_id": GROUP, "reply_parameters": {"message_id": 11}},
                group.describe_and_reply,
                ("file", 0.5),
                owner=7,
            )
            text, _ = group.running[max(group.running)]
            self.until(lambda: len(self.delivery.pending) == 2)

        def uncertain(fields, item):
            if item == (1, 2):
                raise TransportError("response lost")

        self.interrupt = uncertain
        self.offline.clear()
        picture.result(2)
        text.result(2)
        self.assertEqual(self.sent, [((1, 0), False), ((1, 1), False), ("tags", False)])
        self.assertEqual(self.attempted.count(((1, 0), False)), 1)
        self.assertEqual(self.attempted.count(((1, 2), False)), 2)
        self.assertEqual(len(self.work), 1)
        self.assertEqual(describe.call_count, 1)
        self.assertEqual(self.status.now().finished, 2)
        self.assertTrue(
            any(
                "<code>a &amp; b</code>" in fields.get("text", "")
                for _, fields in self.messages
            )
        )

    def test_uncertain_upload_retries_once_and_reports_the_remaining_images(self):
        self.open_workers()
        group = self.group()
        self.in_batch = 3
        notice = group.tr("telegram_partial_uncertain", sent=2, total=3)
        missed_edit = threading.Event()
        request = self.request

        def offline_edit(api, method, fields, timeout, **kwargs):
            if method == "editMessageText" and fields.get("text") == notice:
                if not missed_edit.is_set():
                    missed_edit.set()
                    raise RequestNotSent("offline")
            return request(api, method, fields, timeout, **kwargs)

        def interrupt(fields, item):
            tries = self.attempted.count((item, False))
            if item == (1, 0) and tries == 2:
                raise RequestNotSent("offline before retry")
            if (item == (1, 0) and tries == 1) or item == (1, 1):
                raise TransportError("response lost")

        self.interrupt = interrupt
        with patch.object(self, "request", side_effect=offline_edit):
            pending, _ = self.submit(group)
            pending.result(2)
            self.assertTrue(missed_edit.is_set())
            self.assertNotIn(
                notice, [fields.get("text") for _, fields in self.messages]
            )
            edit = self.delivery.poll_done(*self.delivery.poll_start())
            self.assertIsNotNone(edit)
            edit()
            self.until(
                lambda: any(
                    method == "editMessageText" and fields["text"] == notice
                    for method, fields in self.messages
                )
            )
        self.assertEqual(
            self.attempted,
            [
                ((1, 0), False),
                ((1, 0), False),
                ((1, 0), False),
                ((1, 1), False),
                ((1, 1), False),
                ((1, 2), False),
            ],
        )
        self.assertEqual(self.sent, [((1, 0), False), ((1, 2), False)])
        self.assertEqual(self.status.now().finished, 2)

    def test_cancel_and_spoiler_during_waiting(self):
        handlers = {}
        jobs = []
        allow_failure = threading.Event()
        self.interrupt = lambda *_: self.assertTrue(allow_failure.wait(2))
        group = None
        dispatch = main.handle_update

        def update(item, groups, create_group, *args):
            nonlocal group
            if item["update_id"] == 1:
                group = groups[GROUP] = create_group(GROUP)
                group.initialized = True
                jobs.extend((self.submit(group), self.submit(group)))
                return
            return dispatch(item, groups, create_group, *args)

        def callback(number, action, progress):
            return {
                "update_id": number,
                "callback_query": {
                    "id": str(number),
                    "data": action,
                    "from": {"id": 7},
                    "message": {
                        "message_id": progress.message_id,
                        "message_thread_id": progress.thread_id,
                        "chat": {"id": GROUP, "type": "supergroup", "is_forum": True},
                    },
                },
            }

        self.offline.set()

        def telegram(api, method, fields, **kwargs):
            if method == "getMe":
                return {"result": {"username": "TestBot", "id": 42}}
            if method == "getWebhookInfo":
                return {"result": {"url": ""}}
            if method != "getUpdates" or fields.get("limit") == 1:
                return {"result": True}
            offset = fields["offset"]
            if not offset:
                return {"result": [{"update_id": 1}]}
            if offset == 2 and self.offline.is_set():
                allow_failure.set()
                self.until(lambda: group.delivery.retry_at is not None)
                self.offline.clear()
                time.sleep(0.18)
                self.assertEqual(self.sent, [])
                return {"result": [{"update_id": 2}]}
            if offset == 3:
                self.assertLessEqual(fields["timeout"], 2)
                return {"result": [{"update_id": n} for n in range(3, 103)]}
            if offset == 103:
                time.sleep(0.18)
                self.assertEqual(self.sent, [])
                return {
                    "result": [
                        callback(103, "cancel:", jobs[0][1]),
                        callback(104, "cover:on:7", jobs[1][1]),
                    ]
                }
            for future, _ in jobs:
                future.result(2)
            handlers[main.signal.SIGTERM](main.signal.SIGTERM, object())

        with (
            patch.object(main, "telegram_request", telegram),
            patch.object(main, "handle_update", side_effect=update),
            patch.object(main, "comfy_configured", return_value=False),
            patch.object(main, "say"),
            patch.object(main.OwnerRegistration, "open"),
            patch.object(main.signal, "signal", side_effect=handlers.__setitem__),
            ExitStack() as workers,
        ):
            main.poll_bot(API, self.idle, workers)
        self.assertEqual(self.sent, [((2, 0), True)])
        self.assertEqual(len(self.work), 2)

    def test_screen_and_power_count_rendering_and_waiting_delivery_separately(self):
        release_upload, release_render = threading.Event(), threading.Event()
        rendering = threading.Event()
        handlers, counts = {}, []
        group = screen = None
        stop_notes = []

        def open_screen(registration, username):
            nonlocal screen
            screen, _ = registration.running_screen(username, "en")

        def render(*args, **kwargs):
            if len(self.work) == 2:
                rendering.set()
                self.assertTrue(release_render.wait(3))
            return self.render(*args, **kwargs)

        def upload(_, item):
            if item == (1, 0):
                if not stop_notes:
                    self.assertTrue(release_upload.wait(3))
                    self.until(lambda: group.delivery.ending)
                    stop_notes.append(screen.sample().snapshot.reason)
                    raise RequestNotSent("offline during shutdown")
                screen.watch()
                stop_notes.append(screen.text(time.monotonic())[:2])
            elif item == (2, 0):
                screen.watch()
                stop_notes.append(screen.text(time.monotonic())[:2])

        self.interrupt = upload

        def update(_, groups, create_group, *args):
            nonlocal group
            group = groups[GROUP] = create_group(GROUP)
            try:
                for _ in range(3):
                    self.submit(group)
                self.until(lambda: rendering.is_set() and bool(self.attempted))
                counts.append((screen.counts("paint")[1], group.status_view()[0]))
                group.handle_power("off")
                release_render.set()
                self.until(lambda: self.idle.pending_render() == 0)
                counts.append((screen.counts("send")[1], group.status_view()[0]))
                group.handle_power("off")
            finally:
                release_render.set()
                release_upload.set()
            handlers[main.signal.SIGTERM]()
            return False

        def telegram(api, method, fields, **kwargs):
            if method == "getMe":
                return {"result": {"username": "TestBot", "id": 42}}
            if method == "getWebhookInfo":
                return {"result": {"url": ""}}
            if method == "getUpdates":
                return {"result": [] if fields["offset"] else [{"update_id": 1}]}
            return {"result": True}

        with (
            patch.object(main, "telegram_request", telegram),
            patch.object(main, "status", self.status),
            patch.object(status_screen, "status", self.status),
            patch.object(main, "handle_update", side_effect=update),
            patch.object(main, "comfy_configured", return_value=False),
            patch.object(main, "interactive_terminal", return_value=True),
            patch.object(main, "can_draw", return_value=True),
            patch.object(main, "say"),
            patch.object(main.OwnerRegistration, "open", open_screen),
            patch.object(main.signal, "signal", side_effect=handlers.__setitem__),
            patch.object(jobs, "comfy", side_effect=render),
            patch.object(panels, "comfy_queue", return_value=False),
            patch.object(panels, "stop_comfy") as stop_comfy,
            ExitStack() as workers,
        ):
            main.poll_bot(API, self.idle, workers)
        self.assertEqual(
            stop_notes,
            [
                None,
                (
                    "Stopping · 1 jobs left · 2 will resume after restart",
                    "Waiting to connect to Telegram, up to 15 more seconds.",
                ),
            ],
        )
        self.assertIsNone(screen.sample().snapshot.reason)
        self.assertEqual(
            counts, [(1, group.tr("busy", jobs=1)), (2, group.tr("external"))]
        )
        self.assertEqual(
            [call.args for call in stop_comfy.call_args_list], [(1,), (False,)]
        )

    def test_progress_timeout_tracks_delivery_connectivity(self):
        queue = delivery.Delivery()
        timeouts = []

        def request(api, method, fields, timeout):
            timeouts.append(timeout)
            if timeout < 30:
                raise RequestNotSent("offline" if queue.waiting_for_poll else "slow")
            return {"result": {"message_id": 1}}

        with patch.object(progress, "telegram_request", side_effect=request):
            message = progress.Progress(API, {"chat_id": GROUP}, "Queued", str)
            message.edit_timeout = queue.edit_timeout
            message.defer_final = queue.defer_final
            message.show("Rendering")
            self.assertEqual(message.shown, "Rendering")
            queue.waiting_for_poll = True
            message.show("Uploading")
            self.assertEqual(timeouts, [30, 30])
            message.show("Finished", final=True)
            self.assertEqual(timeouts, [30, 30, 5])
            queue.poll_done(*queue.poll_start())()
            self.assertEqual(timeouts, [30, 30, 5, 30])

    def test_stop_releases_last_reply_abandoned_during_waiting_edit(self):
        queue = delivery.Delivery(polling=True)
        group = Bot(API, GROUP, self.idle, None, SimpleQueue(), delivery=queue)
        message = progress.Progress(API, {"chat_id": GROUP}, "Queued", group.tr)
        future = Future()

        def stop_during_edit(*args, **kwargs):
            queue.end_polling()
            queue.stopping = True

        queue.add(group, {}, message, delivery.PreparedReply(text="Tags"), future)
        with (
            patch.object(group, "deliver", side_effect=RequestNotSent("offline")),
            patch.object(message, "show", side_effect=stop_during_edit),
            patch.object(
                queue.changed,
                "wait",
                side_effect=AssertionError("Worker waited after stopping"),
            ),
        ):
            queue.work()

        self.assertTrue(future.done())
        self.assertEqual(queue.pending, [])

    def test_sigterm_saves_the_active_render_without_waiting_when_already_offline(self):
        handlers = {}
        group, future = None, None
        self.offline.set()
        stop_at = None
        rendering = threading.Event()

        def render(*args, **kwargs):
            if self.work:
                rendering.set()
                self.until(lambda: group.delivery.ending)
            return self.render(*args, **kwargs)

        def update(_, groups, create_group, *args):
            nonlocal group, future
            group = create_group(GROUP)
            self.submit(group)
            future, _ = self.submit(group, message_id=11)
            return True

        def telegram(api, method, fields, **kwargs):
            nonlocal stop_at
            if method == "getMe":
                return {"result": {"username": "TestBot", "id": 42}}
            if method == "getWebhookInfo":
                return {"result": {"url": ""}}
            if method == "getUpdates":
                self.assertNotIn("limit", fields)
                if group is None:
                    return {"result": [{"update_id": 1}]}
                if stop_at is not None:
                    raise RequestNotSent("offline")
                self.until(lambda: group.delivery.retry_at is not None)
                self.assertTrue(rendering.wait(2))
                stop_at = time.monotonic()
                handlers[main.signal.SIGTERM](main.signal.SIGTERM, object())
            return {"result": True}

        def bounded_sleep(seconds):
            if stop_at is not None and time.monotonic() - stop_at >= 2:
                self.fail("Polling shutdown is stuck waiting for offline deliveries")
            time.sleep(seconds)

        with (
            patch.object(main, "time", wraps=time) as poll_clock,
            patch.object(main, "telegram_request", telegram),
            patch.object(main, "handle_update", side_effect=update),
            patch.object(main, "comfy_configured", return_value=False),
            patch.object(main, "say"),
            patch.object(main.OwnerRegistration, "open"),
            patch.object(main.signal, "signal", side_effect=handlers.__setitem__),
            patch.object(jobs, "comfy", side_effect=render),
            patch.object(delivery, "STOP_SECONDS", 10),
            self.assertLogs(level="INFO") as logs,
            ExitStack() as workers,
        ):
            poll_clock.sleep.side_effect = bounded_sleep
            main.poll_bot(API, self.idle, workers)
        elapsed = time.monotonic() - stop_at
        self.assertLess(elapsed, 1)
        self.assertTrue(future.done())
        self.assertTrue(any("2 jobs were left" in line for line in logs.output))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.attempted, [((1, 0), False)])
        self.assertEqual(len(self.work), 2)
        self.assertTrue((self.output / "2-0.png").is_file())
        self.assertEqual(
            [entry.data["stage"] for entry in group.saved_jobs.read()],
            ["rendered", "rendered"],
        )
        self.assertEqual(
            sum("1 images were not sent" in line for line in logs.output), 1
        )
