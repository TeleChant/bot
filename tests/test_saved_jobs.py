"""Restart real polling sessions against fake Telegram and ComfyUI."""

import asyncio
import errno
import hashlib
import io
import json
import logging
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import tests
import psutil
from PIL import Image, PngImagePlugin
from tests.bot_files import agree_to_sdxl
from tests.process_helpers import kill_tree, send_ctrl_c, watch_ctrl_c
from tests.test_tuning import graph as tune_graph

from app import main
from app.chat import saved_jobs
from app.chat.bot import jobs as bot_jobs
from app.chat.bot import Bot
from app.chat.covers import CoverUpdates
from app.chat.delivery import PreparedImage, PreparedReply
from app.chat.delivery import Delivery
from app.chat.panels import STATUS
from app.chat.progress import Progress, SubmissionCheckpointUnavailable
from app.comfy import api as comfy_api, jobs as comfy_jobs, state
from app.comfy.idle import IdleTimer
from app.comfy import process as comfy_process
from app.comfy.process import SavedJobExpired
from app.host.run_log import PrivateFile, run_log
from app.host.status_file import publish_status
from app.host.status_screen import StatusScreen
from app.messaging import telegram_api
from app.messaging.errors import RequestNotSent
from app.messaging.telegram_ptb import PtbTransport, TransportError
from app.status import Status
from app.translations import translate
from app.workflow.canvas import TUNE_PROMPT

GROUP, OTHER = -101, -102
SECRET = "fixture lavender private prompt"
TUNE_GROUP = -1000000000101


def workflow(seed):
    return {
        "1": {"class_type": "KSampler", "inputs": {"seed": seed, "positive": ["2", 0]}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": SECRET}},
        "3": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": f"sample-{seed}", "images": ["1", 0]},
        },
    }


def reply(number, group=GROUP, thread=11):
    return {
        "chat_id": group,
        "message_thread_id": thread,
        "reply_parameters": {"message_id": number},
    }


def error(code, description):
    return HTTPError(
        "https://telegram.test",
        code,
        "",
        {},
        io.BytesIO(json.dumps({"description": description}).encode()),
    )


def wait_for(check):
    until = time.monotonic() + 8
    while not check():
        if time.monotonic() >= until:
            raise AssertionError("Fixture did not reach the expected state")
        time.sleep(0.02)


class Session:
    def __init__(self, root):
        self.root = root
        agree_to_sdxl(root, 7)
        self.store = saved_jobs.SavedJobs(root / "jobs")
        self.output = root / "output"
        (self.output / "TeleChant").mkdir(parents=True, exist_ok=True)
        self.idle = IdleTimer(5)
        self.screen = StatusScreen(data=root, counts=lambda _: (False, 0))
        self.requests, self.receipts, self.renders, self.interrupts = [], [], [], []
        self.next_id = 600
        self.on_poll = lambda fields: []
        self.on_upload = lambda number, index: None
        self.on_render = lambda seed: None
        self.members = {}
        self.deleted = set()
        self.deadline = time.monotonic() + 12

    def settings(self, group, **settings):
        (self.root / f"rooms.{group}.json").write_text(
            json.dumps(
                {
                    "initialized": True,
                    "language": "en",
                    "generation_settings": settings,
                }
            )
        )

    def request(self, api, method, fields, timeout=30, **kwargs):
        self.requests.append((method, fields))
        if method == "getMe":
            return {"result": {"username": "fixture_bot", "id": 42}}
        if method == "getWebhookInfo":
            return {"result": {"url": ""}}
        if method == "getUpdates":
            return {"result": [] if fields.get("limit") else self.on_poll(fields)}
        if method == "getChat":
            return {"result": {"title": "Fixture group name"}}
        if method == "getChatMember":
            return {"result": {"status": self.members.get(fields["chat_id"], "member")}}
        if method == "editMessageReplyMarkup" and fields["message_id"] in self.deleted:
            raise error(400, "message to edit not found")
        if method == "sendMessage" and fields.get("message_thread_id") == 99:
            raise error(400, "message thread not found")
        if method == "sendMessage" and fields.get("parse_mode") == "HTML":
            self.receipt(fields, "tags")
        self.next_id += 1
        return {"result": {"message_id": self.next_id}}

    def receipt(self, fields, index):
        number = fields["reply_parameters"]["message_id"]
        self.receipts.append(
            (
                number,
                index,
                fields["chat_id"],
                fields["message_thread_id"],
                fields.get("has_spoiler", False),
            )
        )
        self.mark("receipt", [number, index])

    def upload(self, api, method, fields, kind, filename, content, **kwargs):
        with Image.open(io.BytesIO(content)) as image:
            index = round(image.getpixel((0, 0))[0] / 100)
        self.on_upload(fields["reply_parameters"]["message_id"], index)
        self.receipt(fields, index)
        self.next_id += 1
        return {"result": {"message_id": self.next_id}}

    def mark(self, name, data):
        with (self.root / f"{name}.jsonl").open("a") as log:
            print(json.dumps(data), file=log)

    def image(self, path, index):
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (8, 8), (index * 100, 0, 0)).save(path)
        return path

    def render(self, graph, progress):
        seed = graph["1"]["inputs"]["seed"]
        self.renders.append(seed)
        self.mark("render", seed)
        progress.on_workflow(graph)
        progress.on_event({"type": "queued", "prompt_id": f"prompt-{seed}"})
        self.on_render(seed)
        prefix = graph["3"]["inputs"]["filename_prefix"]
        images = []
        for index in range(2 if seed == 1 else 1):
            name = f"{prefix}_{index + 1:05d}_.png"
            self.image(self.output / name, index)
            path = Path(name)
            images.append(
                (
                    {
                        "type": "output",
                        "subfolder": path.parent.as_posix(),
                        "filename": path.name,
                    },
                    ("3", index, 2 if seed == 1 else 1),
                )
            )
        return images

    def fetch(self, image, progress):
        return (self.output / image["subfolder"] / image["filename"]).read_bytes()

    def seed(self, number, *, group=GROUP, thread=11, kind="image", **changes):
        job = self.store.create(
            reply(number, group, thread),
            kind,
            workflow(number) if kind == "image" else ("fake-file", 0.45),
            {"detail": True, "can_upscale": True} if kind == "image" else {},
            SimpleNamespace(message_id=number + 100, owner=7, cover=None),
            [],
        )
        job.save(spoiler=False if kind == "image" else None, **changes)
        return job

    def rendered(self, number, *, missing=False, sent=None, **changes):
        job = self.seed(number, **changes)
        path = self.image(self.output / f"saved-{number}.png", 0)
        with patch.object(state, "OUTPUT", self.output):
            job.rendered(
                PreparedReply(
                    total=1,
                    images=[
                        PreparedImage(
                            str(path),
                            ("3", 0, 1),
                            hashlib.sha256(path.read_bytes()).hexdigest(),
                            message_id=sent,
                        )
                    ],
                )
            )
        if missing:
            path.unlink()
        return job

    def poll(
        self,
        dispatch=None,
        *,
        real_signals=False,
        real_cli=False,
        transport=None,
        api="https://telegram.test",
        engine_http=False,
    ):
        status = Status()
        delivery = self.delivery = Delivery(polling=True)
        with ExitStack() as stack:
            stack.enter_context(
                patch.multiple(
                    state,
                    DATA=self.root,
                    OUTPUT=self.output,
                    INPUT=self.root,
                    ROOMS_FILE=self.root / "rooms.json",
                )
            )
            stack.enter_context(
                patch.multiple(
                    main,
                    status=status,
                    Delivery=lambda **_: delivery,
                    telegram_request=(
                        telegram_api.request if transport else self.request
                    ),
                    comfy_configured=lambda: False,
                    say=lambda *_: None,
                )
            )
            stack.enter_context(patch("app.host.status_screen.status", status))
            stack.enter_context(patch.object(main.OwnerRegistration, "open"))
            stack.enter_context(patch("app.chat.delivery.STOP_SECONDS", 0.4))
            stack.enter_context(patch("app.chat.delivery.RETRY_SECONDS", 0.05))
            stack.enter_context(
                patch.object(main, "run_command_updates", lambda *_: None)
            )
            stack.enter_context(
                patch.object(telegram_api, "_active_transport", transport or self)
            )
            stack.enter_context(
                patch.multiple(
                    bot_jobs,
                    render=comfy_jobs.render if real_cli else self.render,
                    fetch_render_image=(
                        comfy_jobs.fetch_render_image if engine_http else self.fetch
                    ),
                    start_comfy=lambda *_: None,
                    download=lambda *_: b"fixture",
                    describe=lambda *args: self.tagged(args),
                )
            )
            if not engine_http:
                stack.enter_context(
                    patch.multiple(
                        comfy_api,
                        request_json=lambda *_a, **_kw: {
                            "queue_running": [],
                            "queue_pending": [],
                        },
                        post_comfy=lambda *args: self.interrupts.append(args),
                    )
                )
            if dispatch:
                stack.enter_context(patch.object(main, "handle_update", dispatch))
            if not real_signals:
                handlers = {}
                stack.enter_context(
                    patch.object(main.signal, "signal", handlers.__setitem__)
                )
                self.stop = lambda: handlers[signal.SIGTERM](
                    signal.SIGTERM, None if engine_http else object()
                )
            stack.enter_context(run_log(self.root / "bot.log"))
            logger = logging.getLogger()
            file = PrivateFile(self.root / "bot.log")
            logger.addHandler(file)
            stack.callback(file.close)
            stack.callback(logger.removeHandler, file)
            stack.enter_context(publish_status(self.root / "status.local", self.screen))
            if real_signals:
                stack.enter_context(
                    patch.multiple(
                        main,
                        own_comfy=lambda **_: None,
                        active_process_record=lambda: None,
                    )
                )
                if not real_cli:
                    stack.enter_context(
                        patch.object(main, "abort_comfy_cli", lambda: False)
                    )

            def run(finish_polling, screen, **options):
                with ExitStack() as workers:
                    try:
                        main.poll_bot(
                            api,
                            self.idle,
                            workers,
                            screen=screen,
                            **options,
                        )
                    finally:
                        finish_polling()

            if real_signals:
                with patch.object(main, "run_bot_session", run):
                    try:
                        main.run_bot(self.screen)
                    except KeyboardInterrupt:
                        raise SystemExit(130) from None
            else:
                run(lambda: None, self.screen)

    def tagged(self, args):
        self.mark("tagged", args[1])
        return "fake tag"

    def finish(self, fields):
        if self.delivery.draining.done():
            self.delivery.draining.result()
        if time.monotonic() > self.deadline:
            raise AssertionError("Polling did not finish")
        if not fields["offset"] and not getattr(self, "polled", False):
            self.polled = True
            return []
        if not self.idle.pending():
            self.stop()
        time.sleep(0.01)
        return []


def four_states_ready(records):
    return (
        [job["stage"] for job in records]
        == ["rendered", "rendered", "running", "queued"]
        and records[0]["result"]["images"][0]["message_id"] is not None
        and records[2]["prompt_id"] == "prompt-3"
    )


def worker(root):
    session = Session(root)
    jobs = []
    ready = root / "jobs-ready"
    session.settings(GROUP)
    session.on_upload = lambda number, index: (
        None
        if number == 1 and index == 0
        else (_ for _ in ()).throw(RequestNotSent("fixture disconnected"))
    )

    def render(seed):
        if seed == 3:
            wait_for(lambda: (root / "release").exists())

    def update(_, groups, *_args):
        for seed in range(1, 5):
            group = groups[GROUP]
            group.queue_image_reply(
                reply(seed), workflow(seed), group.render_and_reply, owner=7
            )
        jobs[:] = sorted(
            (progress.saved for _, progress in group.running.values()),
            key=lambda job: job.path,
        )
        return True

    def saved_states_ready():
        with ExitStack() as locks:
            for job in jobs:
                # SavedJob holds this lock until its write completes.
                if not job.lock.acquire(blocking=False):
                    return False
                locks.callback(job.lock.release)
                if job.done:
                    return False
            return four_states_ready([job.data for job in jobs])

    def poll(fields):
        time.sleep(0.01)
        if not ready.exists() and saved_states_ready():
            # Avoid polling job files while the worker runs. On Windows a read can
            # block the Bot's save, after which it stops saving that job (#92, still open).
            ready.touch()
        return [] if fields["offset"] else [{"update_id": 1}]

    session.on_poll = poll
    session.on_render = render
    session.poll(update, real_signals=True)


def cli_worker(root):
    session = Session(root)
    script = root / ("comfy.py" if os.name == "nt" else "comfy")
    script.write_text(
        ("" if os.name == "nt" else f"#!{sys.executable}\n") + "import os, time\n"
        "from pathlib import Path\n"
        "parent = os.getppid()\n"
        "Path('cli-pid').write_text(str(os.getpid()))\n"
        "Path('cli-ready').touch()\n"
        "while os.getppid() == parent:\n"
        "    time.sleep(0.02)\n"
    )
    script.chmod(0o700)
    cli = Path(sys._base_executable) if os.name == "nt" else script
    popen = subprocess.Popen

    def launch_fixture(argv, *args, **kwargs):
        if argv[0] == cli:
            argv = [cli, script, *argv[1:]]
        return popen(argv, *args, **kwargs)

    launch = (
        patch.object(subprocess, "Popen", side_effect=launch_fixture)
        if os.name == "nt"
        else nullcontext()
    )
    session.settings(GROUP)
    session.on_poll = lambda fields: [] if fields["offset"] else [{"update_id": 1}]
    request, close = session.request, main.close_terminal_comfy

    def record_request(api, method, fields, *args, **kwargs):
        if method == "editMessageText":
            session.mark("progress", fields["text"])
        return request(api, method, fields, *args, **kwargs)

    def close_and_observe(*, force=False):
        close(force=force)
        if force:
            wait_for(lambda: not session.idle.pending_render())
            (root / "render-ended").touch()

    def submit(update, groups, *_):
        group = groups[GROUP]
        group.queue_image_reply(
            reply(61), workflow(61), group.render_and_reply, owner=7
        )

    session.request = record_request
    with (
        launch,
        patch.dict(os.environ, {"GIT_PYTHON_GIT_EXECUTABLE": str(root / "no-git")}),
        patch.multiple(state, COMFY_CLI=cli, COMFY_DIR=root),
        patch.multiple(
            comfy_jobs,
            start_comfy=lambda *_: None,
            check_comfy_workspace=lambda: None,
            post_comfy=lambda *_: None,
            request_json=lambda *_a, **_kw: {},
        ),
        patch.object(main, "close_terminal_comfy", close_and_observe),
    ):
        session.poll(submit, real_signals=True, real_cli=True)


def review_worker(root):
    session = Session(root)
    tag_workflow = root / "tagger.json"
    tag_workflow.touch()

    def crash(*_):
        session.mark("review", "started")
        os._exit(71)

    session.on_poll = session.finish
    with (
        patch.object(state, "TAG_WORKFLOW", tag_workflow),
        patch.object(bot_jobs, "tag_image", crash),
    ):
        session.poll()


def stop_worker(root, where):
    session = Session(root)
    session.settings(GROUP)
    if where != "future":

        class SilentTelegram(PtbTransport):
            async def request_result(self, api, method, fields, *_):
                if method == where:
                    (root / "waiting").touch()
                    await asyncio.sleep(15)
                return session.request(api, method, fields)

        with SilentTelegram() as transport:
            session.poll(real_signals=True, transport=transport)
        return

    future = Future()
    session.idle.jobs.append(future)

    def forget(_):
        # Reproduce the window between acquiring Future's lock and establishing
        # the cleanup that releases it.
        future._condition.acquire()
        signal.raise_signal(signal.SIGINT)
        future._condition.release()
        future.set_result(None)
        (root / "unlocked").touch()

    with patch.object(Bot, "forget_jobs", forget):
        session.poll(real_signals=True)


def callback(update_id, action, message_id, *, chat_id=GROUP, thread=None, **message):
    if thread is not None:
        message["message_thread_id"] = thread
    return {
        "update_id": update_id,
        "callback_query": {
            "id": str(update_id),
            "data": action,
            "from": {"id": 7},
            "message": {
                "message_id": message_id,
                "chat": {"id": chat_id, "type": "supergroup", "is_forum": True},
                **message,
            },
        },
    }


def update_worker(root, mode):
    session = Session(root)
    session.settings(TUNE_GROUP if mode == "tuning" else GROUP)
    panel = None
    applied_covers = []
    if mode == "tuning":
        info = PngImagePlugin.PngInfo()
        source = tune_graph()
        for node in source.values():
            if node["class_type"] == "CLIPTextEncode":
                node["_meta"] = {TUNE_PROMPT: node["inputs"]["text"]}
        info.add_text("prompt", json.dumps(source))
        Image.new("RGB", (8, 8)).save(session.output / "source.png", pnginfo=info)
    if mode == "refresh":
        config = root / f"rooms.{GROUP}.json"
        data = json.loads(config.read_text())
        data["rooms"] = {STATUS: {"thread": 12, "panel": 990}}
        config.write_text(json.dumps(data))

    def cover_update(offset):
        index = offset // 100
        action = ("cover:on:7", "cover:off:7", "cover:on:7")[index]
        update = callback(index * 100 + 1, action, 162)
        return [
            update,
            *({"update_id": i} for i in range(index * 100 + 2, (index + 1) * 100 + 1)),
        ]

    class Telegram(PtbTransport):
        async def request_result(self, api, method, fields, *_):
            nonlocal panel
            if method == "getUpdates":
                offset = fields["offset"]
                if fields.get("limit") == 1:
                    session.mark("ack", offset)
                    return {"result": []}
                if mode == "covers":
                    if offset < 301:
                        while len(applied_covers) < min(offset // 100, 2):
                            await asyncio.sleep(0.01)
                        return {"result": cover_update(offset)}
                elif not offset:
                    if mode == "cancel":
                        return {"result": [callback(81, "cancel:", 161, thread=11)]}
                    if mode == "refresh":
                        return {"result": [{"update_id": 80}]}
                    return {
                        "result": [
                            callback(
                                80,
                                "tune:12:0:1",
                                37,
                                chat_id=TUNE_GROUP,
                                thread=11,
                                **{
                                    "from": {"id": 42},
                                    "photo": [{"file_id": "preview"}],
                                    "reply_markup": {
                                        "inline_keyboard": [
                                            [
                                                {
                                                    "text": "Original",
                                                    "callback_data": "original:source.png",
                                                },
                                                {
                                                    "text": "Tune",
                                                    "callback_data": "tune:12:0:1",
                                                },
                                            ]
                                        ]
                                    },
                                },
                            )
                        ]
                    }
                elif mode == "tuning" and offset == 81:
                    message_id, markup = panel
                    data = next(
                        button["callback_data"]
                        for row in markup["inline_keyboard"]
                        for button in row
                        if button.get("callback_data", "").endswith(":submit")
                    )
                    return {
                        "result": [
                            callback(
                                81,
                                data,
                                message_id,
                                chat_id=TUNE_GROUP,
                                thread=301,
                                **{"from": {"id": 42}, "reply_markup": markup},
                            )
                        ]
                    }
                if mode == "covers":
                    (root / "waiting").touch()
                if os.name == "nt" and mode == "covers":
                    while not (root / "release").exists():
                        await asyncio.sleep(0.01)
                else:
                    await asyncio.sleep(20)
                return {"result": []}
            if method == "getChatMember" and mode == "tuning":
                return {
                    "result": {
                        "status": "administrator",
                        "can_manage_topics": True,
                        "can_delete_messages": True,
                    }
                }
            if method == "createForumTopic":
                return {"result": {"message_thread_id": 301}}
            if method == "editMessageMedia" and mode == "covers":
                if len(applied_covers) == 2:
                    raise error(429, "fixture leaves the final edit pending")
                applied_covers.append(fields["media"]["has_spoiler"])
                session.mark("cover-applied", applied_covers[-1])
            response = session.request(api, method, fields)
            if method == "sendMessage" and fields.get("message_thread_id") == 301:
                panel = response["result"]["message_id"], fields["reply_markup"]
            if (
                mode == "cancel"
                and method == "answerCallbackQuery"
                or mode == "refresh"
                and method == "editMessageText"
                and fields["message_id"] == 990
                or mode == "tuning"
                and method == "editMessageText"
                and fields["text"] == translate("en", "tune_submitted")
            ):
                session.mark("applied", method)
                (root / "waiting").touch()
                while not (root / "release").exists():
                    await asyncio.sleep(0.01)
            return response

        def upload(self, *args, **kwargs):
            return session.upload(*args, **kwargs)

    def dispatch(update, *args):
        if mode == "refresh":
            session.mark("processed", update["update_id"])
        elif "callback_query" in update:
            return handle(update, *args)

    handle = main.handle_update
    forget = Bot.forget_jobs

    def refresh(group):
        forget(group)
        if mode == "refresh" and (root / "processed.jsonl").exists():
            group.refresh_status()

    with (
        patch.object(Bot, "forget_jobs", refresh),
        patch.object(Bot, "status_view", return_value=("fixture status", [])),
        patch("app.chat.covers.STOP_SECONDS", 0.2),
        Telegram() as transport,
    ):
        session.poll(dispatch, real_signals=True, transport=transport)


class SavedJobSavingTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        leaving = patch.object(saved_jobs.SavedJob, "leaving", False)
        leaving.start()
        self.addCleanup(leaving.stop)
        self.store = saved_jobs.SavedJobs(Path(folder.name).resolve() / "jobs")
        self.job = self.store.create(
            reply(1),
            "tags",
            ["fixture", 0.45],
            {},
            SimpleNamespace(message_id=1, owner=7, cover=None),
            [],
        )

    def read_saved_data(self):
        self.assertEqual(list(self.store.folder.iterdir()), [self.job.path])
        (record,) = saved_jobs.SavedJobs(self.store.folder).read()
        self.assertEqual(record.path, self.job.path)
        return record.data

    def test_windows_lock_retry_and_later_save(self):
        before = self.job.path.read_bytes()
        replace = Path.replace
        error = PermissionError("fixture lock")
        error.winerror = 32
        locked = True

        def replace_job(temp, target):
            self.assertEqual(target, self.job.path)
            if locked:
                raise error
            return replace(temp, target)

        with (
            patch.object(
                Path, "replace", autospec=True, side_effect=replace_job
            ) as write,
            patch.object(saved_jobs, "WINDOWS", True),
            patch.object(saved_jobs, "windows_delete_probe") as probe,
            patch.object(saved_jobs.time, "sleep") as sleep,
            self.assertLogs(level="WARNING"),
        ):
            self.job.begin_attempt()
            self.assertEqual(write.call_count, 4)
            self.assertEqual(
                [call.args[0] for call in sleep.call_args_list], [0.02, 0.04, 0.08]
            )
            self.assertFalse(self.job.done)
            self.assertEqual(self.job.path.read_bytes(), before)
            self.assertEqual(self.read_saved_data()["stage"], "queued")

            write.reset_mock()
            sleep.reset_mock()
            error.winerror = 33

            def release_reader(_):
                nonlocal locked
                locked = False

            sleep.side_effect = release_reader
            self.job.save(prompt_id="fixture-prompt")
            self.assertEqual(write.call_count, 2)
            sleep.assert_called_once_with(0.02)

        probe.assert_not_called()
        self.assertEqual(self.read_saved_data(), self.job.data)
        self.assertEqual(self.job.data["stage"], "running")
        self.assertEqual(self.job.data["prompt_id"], "fixture-prompt")
        self.assertEqual(self.job.data["interruptions"], 1)
        self.job.remove()
        self.job.save(prompt_id="late")
        self.assertFalse(self.job.path.exists())

    def test_forced_exit_during_retry_preserves_last_record(self):
        self.job.save(interruptions=1)
        before = self.job.path.read_bytes()
        error = PermissionError("fixture sharing violation")
        error.winerror = 32

        def force_exit(_):
            saved_jobs.SavedJob.leaving = True

        with (
            patch.object(Path, "replace", side_effect=error) as replace,
            patch.object(saved_jobs.time, "sleep", side_effect=force_exit) as sleep,
        ):
            self.job.begin_attempt()
            replace.assert_called_once()
            sleep.assert_called_once_with(0.02)
        self.job.undo_interruption()
        self.job.save(prompt_id="late")
        self.assertEqual(self.job.path.read_bytes(), before)
        self.assertEqual(self.read_saved_data()["interruptions"], 1)

        (restored,) = self.store.read()
        restored.begin_attempt()
        restored.undo_interruption()
        self.assertEqual(self.job.path.read_bytes(), before)

    def test_windows_access_denied_preserves_running_without_retry(self):
        self.job.begin_attempt()
        before = self.job.path.read_bytes()
        with (
            patch.object(saved_jobs, "WINDOWS", True),
            patch.object(saved_jobs, "windows_delete_probe", return_value=5) as probe,
            patch.object(Path, "replace", side_effect=self.deny_replace) as replace,
            patch.object(saved_jobs.time, "sleep") as sleep,
            self.assertLogs(level="WARNING"),
        ):
            self.job.save(prompt_id="fixture-prompt")
        replace.assert_called_once()
        probe.assert_called_once_with(self.job.path)
        sleep.assert_not_called()
        self.assertFalse(self.job.done)
        self.assertEqual(self.job.path.read_bytes(), before)
        self.assertIsNone(self.read_saved_data()["prompt_id"])

    @staticmethod
    def deny_replace(target):
        error = PermissionError("fixture access denied")
        error.winerror = 5
        error.filename2 = str(target)
        raise error

    def test_windows_access_denied_retries_only_with_confirmed_reader(self):
        before = self.job.path.read_bytes()
        with (
            patch.object(saved_jobs, "WINDOWS", True),
            patch.object(saved_jobs, "windows_delete_probe", return_value=32) as probe,
            patch.object(Path, "replace", side_effect=self.deny_replace) as replace,
            patch.object(saved_jobs.time, "sleep") as sleep,
            self.assertLogs(level="WARNING"),
        ):
            self.job.save(stage="running")
        self.assertEqual(probe.call_count, 4)
        self.assertEqual(replace.call_count, 4)
        self.assertEqual(sleep.call_count, 3)
        self.assertFalse(self.job.done)
        self.assertEqual(self.job.path.read_bytes(), before)
        self.job.save(prompt_id="fixture-prompt")
        self.assertEqual(self.read_saved_data()["stage"], "running")

    def assert_reader_release_preserves_checkpoint(self, replace_file, probe_file):
        path = self.job.path
        before = path.read_bytes()

        def observe_denial(temp, target):
            self.assertEqual(target, path)
            self.assertFalse(reader.closed)
            with self.assertRaises(OSError) as denied:
                replace_file(temp, target)
            self.assertEqual(denied.exception.winerror, 5)
            self.assertEqual(denied.exception.filename2, str(path))
            raise denied.exception

        def release_at_probe(target):
            replace.assert_called_once()
            self.assertFalse(reader.closed)
            self.assertEqual(reader.read(), before)
            reader.close()
            return probe_file(target)

        # On Windows this CRT reader holds the destination without FILE_SHARE_DELETE.
        with (
            path.open("rb") as reader,
            patch.object(saved_jobs, "WINDOWS", True),
            patch.object(
                Path, "replace", autospec=True, side_effect=observe_denial
            ) as replace,
            patch.object(
                saved_jobs, "windows_delete_probe", side_effect=release_at_probe
            ) as probe,
            patch.object(saved_jobs.time, "sleep") as sleep,
            self.assertLogs(level="WARNING"),
        ):
            self.job.begin_attempt()
            replace.assert_called_once()
            probe.assert_called_once_with(path)
            sleep.assert_not_called()
            self.assertTrue(reader.closed)

        self.assertFalse(self.job.done)
        self.assertTrue(self.job.unsaved_changes)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.read_saved_data()["stage"], "queued")

        self.job.save(prompt_id="fixture-prompt")
        self.assertFalse(self.job.unsaved_changes)
        data = self.read_saved_data()
        self.assertEqual(data, self.job.data)
        self.assertEqual(data["stage"], "running")
        self.assertEqual(data["prompt_id"], "fixture-prompt")
        self.assertEqual(data["interruptions"], 1)

    def test_windows_reader_released_before_probe(self):
        self.assert_reader_release_preserves_checkpoint(
            lambda _, target: self.deny_replace(target), lambda _: 0
        )

    @unittest.skipUnless(os.name == "nt", "requires Windows file sharing")
    def test_real_windows_reader_released_before_probe(self):
        self.assert_reader_release_preserves_checkpoint(
            Path.replace, saved_jobs.windows_delete_probe
        )

    @unittest.skipUnless(os.name == "nt", "requires Windows file sharing")
    def test_real_windows_reader(self):
        path = self.job.path
        before = path.read_bytes()
        replace = Path.replace
        errors = []

        def observe_replace(temp, target):
            try:
                return replace(temp, target)
            except OSError as error:
                self.assertEqual(error.filename2, str(path))
                errors.append(error.winerror)
                raise

        # The Windows CRT opens this reader without FILE_SHARE_DELETE.
        with (
            path.open("rb") as reader,
            patch.object(Path, "replace", autospec=True, side_effect=observe_replace),
            patch.object(
                saved_jobs,
                "windows_delete_probe",
                wraps=saved_jobs.windows_delete_probe,
            ) as probe,
        ):
            with (
                patch.object(saved_jobs.time, "sleep", wraps=time.sleep) as sleep,
                self.assertLogs(level="WARNING"),
            ):
                self.job.save(stage="running")
            self.assertEqual(len(errors), 4)
            self.assertTrue(set(errors) <= {5, 32, 33}, errors)
            self.assertEqual(probe.call_count, errors.count(5))
            self.assertEqual(
                [call.args[0] for call in sleep.call_args_list], [0.02, 0.04, 0.08]
            )
            self.assertFalse(self.job.done)
            self.assertEqual(reader.read(), before)
            self.assertEqual(path.read_bytes(), before)

        with patch.object(saved_jobs.time, "sleep") as sleep:
            self.job.save(prompt_id="fixture-prompt")
        sleep.assert_not_called()

        self.assertEqual(self.read_saved_data(), self.job.data)
        self.assertEqual(self.job.data["stage"], "running")
        self.assertEqual(self.job.data["prompt_id"], "fixture-prompt")

    @unittest.skipUnless(os.name == "nt", "requires Windows read-only attributes")
    def test_real_windows_read_only_file_without_reader(self):
        self.job.begin_attempt()
        path = self.job.path
        before = path.read_bytes()
        path.chmod(stat.S_IREAD)
        try:
            with self.assertRaises(OSError) as denied:
                saved_jobs.write_json(path, self.job.data)
            self.assertEqual(denied.exception.winerror, 5)
            with (
                patch.object(saved_jobs, "windows_delete_probe") as probe,
                patch.object(saved_jobs.time, "sleep") as sleep,
                self.assertLogs(level="WARNING"),
            ):
                self.job.save(prompt_id="fixture-prompt")
            probe.assert_not_called()
            sleep.assert_not_called()
            self.assertFalse(self.job.done)
            self.assertEqual(path.read_bytes(), before)
        finally:
            path.chmod(stat.S_IWRITE)

    def test_failed_optional_queued_writes_keep_last_record(self):
        self.job.save(spoiler=False)
        before = self.job.path.read_bytes()
        group = bot_jobs.Jobs()
        group.api = "https://telegram.test"
        group.tr = lambda key: key
        group.running = {}
        group.covers = CoverUpdates(lambda *_: None, threaded=False)

        def request(method, fields):
            if method == "editMessageReplyMarkup":
                raise error(400, "message to edit not found")
            self.assertEqual(method, "sendMessage")
            return {"message_id": 20}

        def register(reply, job, argument, progress, *, restored):
            self.assertTrue(restored)
            group.running[progress.message_id] = Future(), progress

        with (
            patch.object(group, "submit_job", side_effect=register),
            patch.object(
                Path, "replace", side_effect=PermissionError("fixture")
            ) as replace,
            self.assertLogs(level="WARNING"),
        ):
            saved_jobs.restore_job(
                self.job, group, request, 42, {GROUP: True}, group.tr
            )
            _, progress = group.running[20]
            group.covers.set_job(group, progress, True)

        self.assertEqual(replace.call_count, 2)
        self.assertFalse(self.job.done)
        self.assertEqual(self.job.path.read_bytes(), before)
        self.assertEqual(self.read_saved_data()["progress_id"], 1)
        self.assertTrue(progress.cover.covered)
        progress.on_workflow({})
        data = self.read_saved_data()
        self.assertEqual(
            (data["stage"], data["progress_id"], data["spoiler"]), ("running", 20, True)
        )
        self.assertEqual(data["argument"], ["fixture", 0.45])
        self.assertFalse(data["fixed_models"])

    def test_resolved_workflow_and_running_stage_share_one_replace(self):
        for failure in (
            None,
            PermissionError("fixture denial"),
            OSError(errno.EIO, "fixture I/O"),
        ):
            with self.subTest(failure=failure):
                self.job.remove()
                self.job = self.store.create(
                    reply(1),
                    "image",
                    workflow(10),
                    {},
                    SimpleNamespace(message_id=1, owner=7, cover=None),
                    [],
                )
                before = self.job.path.read_bytes()
                progress = Progress(
                    "https://telegram.test",
                    reply(1),
                    "pending",
                    lambda key: key,
                    restored=self.job,
                )
                resolved = workflow(11)
                replace = Path.replace
                attempts = []

                def replace_job(temp, target):
                    attempts.append(json.loads(temp.read_text(encoding="utf-8")))
                    if failure is not None or len(attempts) > 1:
                        raise failure or PermissionError("fixture second replace")
                    return replace(temp, target)

                def submit_workflow(*_, **__):
                    self.assertEqual(self.read_saved_data(), attempts[0])
                    return {"ok": True, "data": {}}

                with (
                    patch.object(
                        Path, "replace", autospec=True, side_effect=replace_job
                    ),
                    patch.multiple(
                        comfy_jobs,
                        start_comfy=lambda *_: None,
                        use_available_models=lambda *_: None,
                        check_comfy_workspace=lambda: None,
                        post_comfy=lambda *_: None,
                    ),
                    patch.object(progress, "show"),
                    patch.object(
                        comfy_jobs, "comfy", side_effect=submit_workflow
                    ) as submit,
                ):
                    if failure is None:
                        comfy_jobs.run_workflow(resolved, progress)
                        submit.assert_called_once()
                    else:
                        with (
                            self.assertLogs(level="WARNING"),
                            self.assertRaises(SubmissionCheckpointUnavailable),
                        ):
                            comfy_jobs.run_workflow(resolved, progress)
                        submit.assert_not_called()
                self.assertEqual(len(attempts), 1)
                self.assertEqual(attempts[0]["stage"], "running")
                self.assertEqual(attempts[0]["argument"], resolved)
                self.assertTrue(attempts[0]["fixed_models"])
                self.assertEqual(progress.submission_started, failure is None)
                if failure is None:
                    self.assertEqual(self.read_saved_data(), attempts[0])
                    progress.on_event({"type": "queued", "prompt_id": "fixture-image"})
                    progress.reviewing_output = True
                    with patch.object(Path, "replace") as review_write:
                        progress.on_workflow(workflow(12))
                        progress.on_event(
                            {"type": "queued", "prompt_id": "fixture-review"}
                        )
                    review_write.assert_not_called()
                    self.assertEqual(progress.original_prompt_id, "fixture-image")
                    self.assertEqual(
                        self.read_saved_data()["prompt_id"], "fixture-image"
                    )
                else:
                    self.job.undo_interruption()
                    self.assertEqual(self.job.path.read_bytes(), before)
                    self.assertEqual(self.read_saved_data(), self.job.data)
                    self.job.save(spoiler=True)
                    self.assertEqual(
                        self.read_saved_data() | {"spoiler": None}, json.loads(before)
                    )

    def deliver(self, result, **options):
        group = bot_jobs.Jobs()
        group.api = "https://telegram.test"
        group.tr = lambda key: key
        group.delivery = None
        group.covers = SimpleNamespace(add_photo=lambda *_: None)
        progress = Progress(group.api, reply(1), "ready", group.tr, restored=self.job)
        with patch.object(bot_jobs, "status", Status()), patch.object(progress, "show"):
            group.deliver(reply(1), progress, result, **options)

    def test_forced_exit_saves_confirmed_text_receipt(self):
        result = PreparedReply(text="fixture tags")
        self.job.rendered(result)

        def send(*_, **__):
            saved_jobs.SavedJob.leaving = True
            return {"result": {"message_id": 301}}

        with patch.object(bot_jobs, "telegram_request", side_effect=send):
            self.deliver(result)
        (record,) = self.store.read()
        self.assertEqual(record.result().message_id, 301)

    def test_forced_exit_saves_confirmed_photo_receipt(self):
        self.job.save(kind="image", argument={})
        content = io.BytesIO()
        Image.new("RGB", (8, 8)).save(content, format="PNG")
        result = PreparedReply(
            images=[PreparedImage(None, None, content=content.getvalue())], total=1
        )
        self.job.rendered(result)

        def upload(api, method, fields, *_):
            self.assertEqual(method, "sendPhoto")
            saved_jobs.SavedJob.leaving = True
            return {
                "result": {
                    "message_id": 302,
                    "photo": [{"file_id": "fixture-photo"}],
                    "reply_markup": fields()["reply_markup"],
                }
            }

        with patch("app.chat.photos.upload", side_effect=upload):
            self.deliver(result)
        (record,) = self.store.read()
        image = record.result().images[0]
        self.assertEqual(image.message_id, 302)
        self.assertEqual(image.telegram_photo["photo"], [{"file_id": "fixture-photo"}])

    def test_forced_exit_does_not_retry_locked_receipt(self):
        result = PreparedReply(text="fixture tags")
        self.job.rendered(result)
        before = self.job.path.read_bytes()

        def send(*_, **__):
            saved_jobs.SavedJob.leaving = True
            return {"result": {"message_id": 303}}

        with (
            patch.object(bot_jobs, "telegram_request", side_effect=send),
            patch.object(saved_jobs, "WINDOWS", True),
            patch.object(Path, "replace", side_effect=self.deny_replace) as replace,
            patch.object(saved_jobs, "windows_delete_probe") as probe,
            patch.object(saved_jobs.time, "sleep") as sleep,
        ):
            self.deliver(result)
        replace.assert_called_once()
        probe.assert_not_called()
        sleep.assert_not_called()
        self.assertFalse(self.job.done)
        self.assertEqual(self.job.path.read_bytes(), before)
        self.assertIsNone(self.read_saved_data()["result"]["message_id"])

    def test_forced_exit_skips_uncertain_delivery_checkpoint(self):
        result = PreparedReply(text="fixture tags")
        self.job.rendered(result)

        def send(*_, **__):
            saved_jobs.SavedJob.leaving = True
            raise TransportError("fixture response lost")

        with (
            patch.object(bot_jobs, "telegram_request", side_effect=send),
            patch.object(Path, "replace") as replace,
            self.assertRaises(RequestNotSent),
        ):
            self.deliver(result, connect_limit=1)
        replace.assert_not_called()
        self.assertEqual(result.uncertain_attempts, 1)
        (record,) = self.store.read()
        self.assertIsNone(record.result().message_id)
        self.assertEqual(record.result().uncertain_attempts, 0)


class SavedJobsTest(unittest.TestCase):
    def setUp(self):
        leaving = patch.object(saved_jobs.SavedJob, "leaving", False, create=True)
        leaving.start()
        self.addCleanup(leaving.stop)

    def session(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        session = Session(Path(folder.name).resolve())
        session.settings(GROUP)
        session.on_poll = session.finish
        return session

    def stop_update_worker(self, session, mode):
        root = session.root
        with subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tests.test_saved_jobs",
                str(root),
                f"update:{mode}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        ) as child:
            try:
                wait_for(lambda: (root / "waiting").exists())
                send_ctrl_c(child, root)
                status = root / "status.local"
                # Windows reports stopping after the blocked Telegram request returns.
                if os.name != "nt":
                    wait_for(
                        lambda: status.exists()
                        and json.loads(status.read_text())["state"] == "stop"
                    )
                (root / "release").touch()
                _, errors = child.communicate(timeout=8)
                self.assertEqual(child.returncode, 130, errors.decode())
            finally:
                if child.poll() is None:
                    kill_tree(child)

    def test_delivered_update_survives_stop_before_acknowledgement(self):
        for final_ack in (False, True):
            with self.subTest(final_ack=final_ack):
                session = self.session()
                update = {"update_id": 910}
                dispatched = []
                receipt_ids = []

                def dispatch(item, groups, *_):
                    dispatched.append(item["update_id"])
                    group = groups[GROUP]
                    group.queue_job(
                        reply(81), group.render_and_reply, workflow(81), owner=7
                    )
                    return True

                upload = session.upload

                def record_upload(*args, **kwargs):
                    receipt = upload(*args, **kwargs)
                    receipt_ids.append(receipt["result"]["message_id"])
                    return receipt

                def stop_before_ack(fields):
                    if not fields["offset"]:
                        return [update]
                    self.assertEqual(fields["offset"], 911)
                    wait_for(lambda: not session.idle.pending())
                    raise main.StopPolling

                session.upload = record_upload
                session.on_poll = stop_before_ack
                session.poll(dispatch)
                (saved,) = session.store.read()
                self.assertEqual(saved.data["update_id"], 910)
                self.assertEqual(saved.data["version"], 1)
                self.assertEqual(receipt_ids, [saved.result().images[0].message_id])
                for image in session.output.rglob("*.png"):
                    image.unlink()
                session.requests.clear()
                acknowledged = []
                empty_poll = False

                def resume(fields):
                    nonlocal empty_poll
                    if not fields["offset"]:
                        self.assertTrue(saved.path.exists())
                        if not empty_poll:
                            empty_poll = True
                            return []
                        return [update]
                    self.assertEqual(fields["offset"], 911)
                    if final_ack:
                        session.stop()
                        raise main.StopPolling
                    if not acknowledged:
                        self.assertTrue(saved.path.exists())
                        acknowledged.append(fields["offset"])
                        return []
                    self.assertFalse(saved.path.exists())
                    return session.finish(fields)

                request = session.request

                def track_final_ack(api, method, fields, *args, **kwargs):
                    if method == "getUpdates" and fields.get("limit"):
                        if final_ack:
                            self.assertEqual(acknowledged, [])
                            self.assertTrue(saved.path.exists())
                            acknowledged.append(fields["offset"])
                    return request(api, method, fields, *args, **kwargs)

                session.request = track_final_ack
                session.on_poll = resume
                with patch.object(
                    session, "fetch", side_effect=AssertionError
                ) as fetch:
                    session.poll(dispatch)
                fetch.assert_not_called()
                self.assertEqual(dispatched, [910])
                self.assertEqual(session.renders, [81])
                self.assertEqual(len(receipt_ids), 1)
                self.assertEqual(acknowledged, [911])
                self.assertFalse(saved.path.exists())

    def test_replayed_original_is_confirmed_before_cancellation(self):
        for clean_stop in (False, True):
            with self.subTest(clean_stop=clean_stop):
                session = self.session()
                session.settings(OTHER)
                saved = session.rendered(1, update_id=910)
                job_id = saved.path.stem.partition("-")[2]
                cancellation = callback(911, f"cancel:{job_id}", 101, thread=11)
                updates = [
                    {"update_id": 909},
                    {"update_id": 910},
                    cancellation,
                    {"update_id": 912},
                ]
                confirmed = 0
                offsets, dispatched, final_offsets = [], [], []
                standard = main.handle_update

                def dispatch(update, groups, *args):
                    update_id = update["update_id"]
                    dispatched.append(update_id)
                    if update_id == 911:
                        self.assertEqual(confirmed, 911)
                        return standard(update, groups, *args)
                    group = groups[GROUP if update_id == 910 else OTHER]
                    number = {909: 81, 910: 1, 912: 82}[update_id]
                    group.queue_job(
                        reply(number, group.chat_id),
                        group.render_and_reply,
                        workflow(number),
                    )
                    return True

                def telegram_queue(offset):
                    nonlocal confirmed
                    confirmed = max(confirmed, offset)
                    return [u for u in updates if u["update_id"] >= confirmed]

                def poll(fields):
                    offset = fields["offset"]
                    offsets.append(offset)
                    if offset == 911:
                        self.assertTrue(session.delivery.restoring)
                        self.assertTrue(saved.path.exists())
                        self.assertEqual(dispatched, [909])
                        self.assertEqual(session.receipts, [])
                        self.assertEqual(fields["timeout"], 0)
                        if offsets.count(911) == 1:
                            if clean_stop:
                                session.stop()
                                raise main.StopPolling
                            raise error(503, "fixture confirmation failed")
                        self.assertTrue(session.delivery.waiting_for_poll)
                    if offset == 913:
                        self.assertFalse(saved.path.exists())
                        wait_for(lambda: not session.idle.pending())
                        raise main.StopPolling
                    return telegram_queue(offset)

                request = session.request

                def track_final_ack(api, method, fields, *args, **kwargs):
                    if method == "getUpdates" and fields.get("limit"):
                        offset = fields["offset"]
                        final_offsets.append(offset)
                        self.assertEqual(offset, 911)
                        self.assertTrue(saved.path.exists())
                        return {"result": telegram_queue(offset)[: fields["limit"]]}
                    return request(api, method, fields, *args, **kwargs)

                session.request = track_final_ack
                session.on_poll = poll
                session.poll(dispatch)
                if clean_stop:
                    self.assertEqual(offsets, [0, 911])
                    self.assertEqual(final_offsets, [911])
                    self.assertTrue(saved.path.exists())
                    session.poll(dispatch)
                    self.assertEqual(offsets, [0, 911, 0, 913])
                else:
                    self.assertEqual(offsets, [0, 911, 911, 913])
                    self.assertEqual(final_offsets, [])

                self.assertEqual(confirmed, 911)
                self.assertEqual(dispatched, [909, 911, 912])
                self.assertFalse(saved.path.exists())
                self.assertEqual(session.renders, [81, 82])
                self.assertEqual(
                    session.receipts,
                    [(81, 0, OTHER, 11, False), (82, 0, OTHER, 11, False)],
                )

    def test_cancel_with_replaced_progress_message_after_two_restarts(self):
        for deny_save in (False, True):
            with self.subTest(deny_save=deny_save):
                session = self.session()
                session.settings(OTHER)
                dispatched = []
                standard = main.handle_update

                def dispatch(update, groups, *args):
                    if "callback_query" in update:
                        self.assertTrue(session.delivery.restoring)
                        self.assertEqual(session.receipts, [(1, 0, GROUP, 11, False)])
                        return standard(update, groups, *args)
                    dispatched.append(update["update_id"])
                    group = groups[GROUP]
                    group.queue_image_reply(
                        reply(1), workflow(1), group.render_and_reply, owner=7
                    )
                    return True

                def initial_poll(fields):
                    if not fields["offset"]:
                        return [{"update_id": 910}]
                    wait_for(lambda: not session.idle.pending())
                    raise main.StopPolling

                def reject_second_photo(_, index):
                    if index == 1:
                        raise error(400, "fixture photo rejected")

                session.on_poll = initial_poll
                session.on_upload = reject_second_photo
                session.poll(dispatch)
                (saved,) = session.store.read()
                self.assertEqual(saved.result().sent_count, 1)
                original = saved.data["progress_id"]
                action = f"cancel:{saved.path.stem.partition('-')[2]}"
                session.deleted.add(original)

                pending = []
                if not deny_save:
                    pending.append(callback(918, action, original, thread=11, date=1))
                request = session.request
                replacements = []

                def capture_replacement(api, method, fields, *args, **kwargs):
                    response = request(api, method, fields, *args, **kwargs)
                    if method == "sendMessage" and fields.get("reply_markup"):
                        button = fields["reply_markup"]["inline_keyboard"][0][-1]
                        self.assertEqual(button["callback_data"], action)
                        replacement = response["result"]["message_id"]
                        replacements.append(replacement)
                        if deny_save:
                            pending.append(
                                callback(918, action, replacement, thread=11, date=1)
                            )
                    return response

                def stop_before_poll(fields):
                    self.assertEqual(fields["offset"], 0)
                    self.assertTrue(pending)
                    raise main.StopPolling

                def reject_progress_checkpoint(path, data):
                    self.assertEqual(path, saved.path)
                    self.assertEqual(data["progress_id"], replacements[0])
                    raise PermissionError(errno.EACCES, "fixture checkpoint rejected")

                session.request = capture_replacement
                session.on_poll = stop_before_poll
                session.on_upload = lambda *_: None
                checkpoint = (
                    patch.object(saved_jobs, "write_json", reject_progress_checkpoint)
                    if deny_save
                    else nullcontext()
                )
                with checkpoint:
                    session.poll(dispatch)
                (replacement,) = replacements
                (restored,) = session.store.read()
                self.assertEqual(restored.path, saved.path)
                self.assertEqual(restored.data["result"], saved.data["result"])
                self.assertEqual(
                    restored.data["progress_id"], original if deny_save else replacement
                )

                session.request = request
                concurrent = session.rendered(2)
                stale = replacement if deny_save else original
                unauthorized = callback(916, action, stale, thread=11, date=1)
                unauthorized["callback_query"]["from"]["id"] = 8
                pending[:0] = [
                    callback(911, action, stale, thread=11, date=0),
                    callback(912, action[:-1], stale, thread=11, date=1),
                    callback(913, "cancel:", stale, thread=11, date=1),
                    callback(914, action, stale, chat_id=OTHER, thread=11, date=1),
                    callback(915, action, stale, thread=12, date=1),
                    unauthorized,
                    callback(
                        917, action, concurrent.data["progress_id"], thread=11, date=1
                    ),
                ]

                def drain(fields):
                    offset = fields["offset"]
                    updates = [{"update_id": 910}, *pending]
                    return [u for u in updates if u["update_id"] >= offset] or (
                        session.finish(fields)
                    )

                session.on_poll = drain
                session.poll(dispatch)
                self.assertEqual(dispatched, [910])
                self.assertEqual(session.renders, [1])
                self.assertEqual(session.interrupts, [])
                self.assertEqual(
                    session.receipts,
                    [(1, 0, GROUP, 11, False), (2, 0, GROUP, 11, False)],
                )
                self.assertEqual(
                    [
                        fields
                        for method, fields in session.requests
                        if method == "answerCallbackQuery"
                    ],
                    [
                        {
                            "callback_query_id": str(number),
                            "text": translate(
                                "en", "cancel_denied" if number == 916 else "finished"
                            ),
                        }
                        for number in range(911, 918)
                    ]
                    + [{"callback_query_id": "918"}],
                )
                self.assertEqual(list(session.store.read()), [])

    def test_rendered_update_replays_without_a_new_submission(self):
        cases = (
            # Confirmed images, last output, replay uploads, needs recovery.
            (0, "original", [0, 1], False),
            (1, "original", [1], False),
            (2, "original", [], False),
            (0, "missing", [], True),
            (1, "missing", [], True),
            (2, "missing", [], False),
            (0, "mismatched", [], True),
            (1, "mismatched", [], True),
        )
        for confirmed, output, replay_uploads, needs_recovery in cases:
            with self.subTest(confirmed=confirmed, output=output):
                session = self.session()
                update = {"update_id": 910}
                dispatched = []
                attempts = []
                receipt_ids = {}
                replaying = False

                def dispatch(item, groups, *_):
                    dispatched.append(item["update_id"])
                    group = groups[GROUP]
                    group.queue_image_reply(
                        reply(1), workflow(1), group.render_and_reply, owner=7
                    )
                    return True

                def reject_initial_upload(_, index):
                    attempts.append(index)
                    if not replaying and index >= confirmed:
                        raise error(400, "photo rejected")

                upload = session.upload

                def record_upload(*args, **kwargs):
                    response = upload(*args, **kwargs)
                    receipt_ids[attempts[-1]] = response["result"]["message_id"]
                    return response

                def stop_before_ack(fields):
                    if not fields["offset"]:
                        return [update]
                    self.assertEqual(fields["offset"], 911)
                    wait_for(lambda: not session.idle.pending())
                    raise main.StopPolling

                session.on_upload = reject_initial_upload
                session.upload = record_upload
                session.on_poll = stop_before_ack
                session.poll(dispatch)
                (saved,) = session.store.read()
                self.assertEqual(saved.data["version"], 1)
                self.assertEqual(saved.data["update_id"], 910)
                self.assertEqual(saved.data["stage"], "rendered")
                self.assertIsNone(saved.data["prompt_id"])
                self.assertEqual(attempts, [0, 1])
                result = saved.result()
                self.assertEqual(result.sent_count, confirmed)
                self.assertEqual(
                    [image.message_id for image in result.images],
                    [receipt_ids.get(index) for index in range(2)],
                )
                self.assertEqual(saved.confirmed_delivery(), confirmed == 2)
                _, last = sorted(session.output.rglob("*.png"))
                if output == "missing":
                    last.unlink()
                elif output == "mismatched":
                    session.image(last, 0)

                replaying = True
                session.requests.clear()
                acknowledged = []

                def replay(fields):
                    if not fields["offset"]:
                        return [update]
                    self.assertEqual(fields["offset"], 911)
                    if not acknowledged:
                        acknowledged.append(fields["offset"])
                        return []
                    wait_for(lambda: not session.idle.pending())
                    raise main.StopPolling

                session.on_poll = replay
                session.poll(dispatch)
                self.assertEqual(
                    (
                        session.renders,
                        attempts,
                        [receipt[1] for receipt in session.receipts],
                    ),
                    (
                        [1],
                        [0, 1] + replay_uploads,
                        list(range(confirmed)) + replay_uploads,
                    ),
                )
                self.assertEqual(dispatched, [910])
                self.assertEqual(acknowledged, [911])
                self.assertEqual(
                    [saved.data for saved in session.store.read()],
                    [saved.data] if needs_recovery else [],
                )
                self.assertEqual(
                    any(
                        method == "editMessageText"
                        and fields["text"] == translate("en", "job_needs_recovery")
                        for method, fields in session.requests
                    ),
                    needs_recovery,
                )

    def test_denied_second_receipt_replays_only_the_unrecorded_image(self):
        session = self.session()
        update = {"update_id": 940}
        dispatched, denied = [], []
        replace = Path.replace

        def dispatch(item, groups, *_):
            dispatched.append(item["update_id"])
            group = groups[GROUP]
            group.queue_image_reply(reply(1), workflow(1), group.render_and_reply)
            return True

        def stop_before_ack(fields):
            if not fields["offset"]:
                return [update]
            self.assertEqual(fields["offset"], 941)
            wait_for(lambda: not session.idle.pending())
            raise main.StopPolling

        def deny_second_receipt(temp, target):
            if target.parent == session.store.folder:
                result = json.loads(temp.read_bytes())["result"]
                if result and all(
                    image["message_id"] is not None for image in result["images"]
                ):
                    denied.append(target.read_bytes())
                    raise PermissionError(errno.EACCES, "fixture denial")
            return replace(temp, target)

        session.on_poll = stop_before_ack
        with patch.object(
            Path, "replace", autospec=True, side_effect=deny_second_receipt
        ):
            session.poll(dispatch)
        (saved,) = session.store.read()
        self.assertEqual(denied, [saved.path.read_bytes()])
        first, second = saved.result().images
        self.assertIsNotNone(first.message_id)
        self.assertIsNone(second.message_id)
        self.assertEqual([receipt[1] for receipt in session.receipts], [0, 1])

        acknowledged = False
        restored_records = []
        remove = saved_jobs.SavedJob.remove

        def replay(fields):
            nonlocal acknowledged
            if not fields["offset"]:
                return [update]
            self.assertEqual(fields["offset"], 941)
            if not acknowledged:
                self.assertTrue(saved.path.exists())
                acknowledged = True
                return []
            return session.finish(fields)

        def record_before_remove(record):
            if record.path == saved.path:
                restored_records.extend(session.store.read())
            return remove(record)

        session.on_poll = replay
        with patch.object(saved_jobs.SavedJob, "remove", record_before_remove):
            session.poll(dispatch)
        (restored,) = restored_records
        self.assertEqual(restored.result().images[0].message_id, first.message_id)
        self.assertTrue(restored.confirmed_delivery())
        self.assertFalse(saved.path.exists())
        self.assertEqual(dispatched, [940])
        self.assertEqual(session.renders, [1])
        self.assertEqual([receipt[1] for receipt in session.receipts], [0, 1, 1])

    def test_completed_zero_receipt_record_expires_without_acknowledgement(self):
        session = self.session()
        now = time.time()
        saved = session.rendered(81, update_id=910, queued_at=now)
        with patch.object(saved_jobs.time, "time", return_value=now) as clock:
            saved.complete()
            self.assertTrue(saved.path.exists())
            session.store.acknowledge(910)
            self.assertTrue(saved.path.exists())
            clock.return_value = now + saved_jobs.MAX_AGE
            session.store.expire_completed()
        self.assertFalse(saved.path.exists())

    def test_denied_optional_write_preserves_each_durable_checkpoint(self):
        cases = (
            ("queued", None, None),
            ("running", None, None),
            ("running", "fixture-prompt", None),
            ("rendered", None, 0),
            ("rendered", None, 1),
            ("rendered", None, 2),
        )
        for stage, prompt_id, receipts in cases:
            with self.subTest(stage=stage, prompt_id=prompt_id, receipts=receipts):
                session = self.session()
                saved = session.seed(1, stage=stage, prompt_id=prompt_id)
                if receipts is not None:
                    saved.rendered(
                        PreparedReply(
                            total=2,
                            images=[
                                PreparedImage(
                                    None,
                                    ("3", index, 2),
                                    message_id=(
                                        777 + index if index < receipts else None
                                    ),
                                )
                                for index in range(2)
                            ],
                        )
                    )
                before = saved.path.read_bytes()
                with (
                    patch.object(
                        Path,
                        "replace",
                        side_effect=PermissionError(errno.EACCES, "fixture denial"),
                    ) as replace,
                    patch.object(saved_jobs.time, "sleep") as sleep,
                    self.assertLogs(level="WARNING"),
                ):
                    saved.cover(777, True)
                replace.assert_called_once_with(saved.path)
                sleep.assert_not_called()
                self.assertFalse(saved.done)
                self.assertEqual(saved.path.read_bytes(), before)
                (restored,) = session.store.read()
                self.assertEqual(restored.data["stage"], stage)
                self.assertEqual(restored.data["prompt_id"], prompt_id)
                if receipts is not None:
                    self.assertEqual(restored.result().sent_count, receipts)

    def test_completion_uses_the_last_successful_checkpoint(self):
        for stage in (None, "running", "rendered"):
            with self.subTest(stage=stage):
                session = self.session()
                session.store.update_id = 910
                result = PreparedReply(text="fixture")
                denied = PermissionError(errno.EACCES, "fixture denial")
                if stage is None:
                    with (
                        patch.object(Path, "replace", side_effect=denied),
                        self.assertLogs(level="WARNING"),
                    ):
                        saved = session.seed(81, kind="tags")
                else:
                    saved = session.seed(81, kind="tags", stage="running")
                    if stage == "rendered":
                        saved.rendered(result)
                if stage is None:
                    self.assertTrue(saved.checkpoint_submission(["fixture", 0.45]))
                    saved.rendered(result)
                    saved.complete()
                    self.assertFalse(saved.path.exists())
                    continue
                before = saved.path.read_bytes()
                result.message_id = 777
                with (
                    patch.object(Path, "replace", side_effect=denied),
                    self.assertLogs(level="WARNING"),
                ):
                    saved.rendered(result, receipt=True)
                self.assertEqual(saved.result().message_id, 777)
                saved.complete()
                session.store.acknowledge(910)
                self.assertEqual(saved.path.read_bytes(), before)
                (restored,) = session.store.read()
                self.assertEqual(restored.data["stage"], stage)
                session.store.acknowledge(911)
                self.assertFalse(saved.path.exists())

    def test_acknowledgement_before_failed_delivery_cleans_up_on_completion(self):
        session = self.session()
        uploading, release = threading.Event(), threading.Event()
        acknowledged = []

        def dispatch(_, groups, *_args):
            group = groups[GROUP]
            group.queue_job(reply(81), group.render_and_reply, workflow(81), owner=7)
            return True

        def upload(*_):
            uploading.set()
            self.assertTrue(release.wait(5))
            raise error(400, "photo rejected")

        def poll(fields):
            if not fields["offset"]:
                return [{"update_id": 910}]
            self.assertEqual(fields["offset"], 911)
            if not acknowledged:
                self.assertTrue(uploading.wait(5))
                self.assertEqual(len(list(session.store.folder.glob("*.json"))), 1)
                acknowledged.append(fields["offset"])
                return []
            release.set()
            wait_for(lambda: not session.idle.pending())
            self.assertEqual(list(session.store.read()), [])
            raise main.StopPolling

        session.on_upload = upload
        session.on_poll = poll
        session.poll(dispatch)
        self.assertEqual(acknowledged, [911])
        self.assertEqual(session.renders, [81])
        self.assertEqual(session.receipts, [])
        self.assertEqual(list(session.store.read()), [])

    def test_confirmed_records_expire_without_offset_advancing(self):
        session = self.session()
        now = time.time()
        deadline = now + 10
        expired = session.rendered(
            91, sent=777, update_id=930, queued_at=now - saved_jobs.MAX_AGE
        )
        retained = session.rendered(
            92, sent=778, update_id=931, queued_at=deadline - saved_jobs.MAX_AGE
        )
        offsets = []

        def poll(fields):
            offsets.append(fields["offset"])
            self.assertFalse(expired.path.exists())
            if len(offsets) == 1:
                self.assertTrue(retained.path.exists())
                clock.return_value = deadline
                return []
            self.assertFalse(retained.path.exists())
            raise main.StopPolling

        session.on_poll = poll
        with patch.object(saved_jobs, "time", wraps=time) as fake_time:
            clock = fake_time.time
            clock.return_value = now
            session.poll()

        self.assertEqual(offsets, [0, 0])
        self.assertEqual(session.renders, [])
        self.assertEqual(session.receipts, [])

    def test_recovered_jobs_expire_while_offline_updates_drain(self):
        session = self.session()
        now = time.time()
        expired_at = now - saved_jobs.MAX_AGE + 10
        session.seed(82, queued_at=expired_at)
        expiring = session.rendered(83, queued_at=expired_at)
        session.seed(84, queued_at=now)
        session.rendered(85, queued_at=now)
        clock = [now]

        def poll(fields):
            if session.delivery.restoring and not fields["offset"]:
                self.assertEqual(session.renders, [])
                self.assertEqual(session.receipts, [])
                clock[0] = now + 20
                return [
                    callback(
                        910,
                        f"cancel:{expiring.path.stem.partition('-')[2]}",
                        983,
                        thread=11,
                        date=1,
                    )
                ]
            return session.finish(fields)

        session.on_poll = poll
        with patch.object(time, "time", side_effect=lambda: clock[0]):
            session.poll()
        self.assertEqual(clock[0], now + 20)
        self.assertEqual(
            [
                fields
                for method, fields in session.requests
                if method == "answerCallbackQuery"
            ],
            [{"callback_query_id": "910", "text": translate("en", "finished")}],
        )
        self.assertEqual(session.renders, [84])
        self.assertCountEqual(
            session.receipts, [(84, 0, GROUP, 11, False), (85, 0, GROUP, 11, False)]
        )
        self.assertCountEqual(
            [
                fields["message_id"]
                for method, fields in session.requests
                if method == "editMessageText"
                and fields["text"] == translate("en", "saved_job_expired")
            ],
            [182, 183],
        )
        self.assertEqual(list(session.store.read()), [])

    def test_recovered_job_expires_at_engine_launch(self):
        session = self.session()
        now = time.time()
        saved = session.seed(82, queued_at=now - saved_jobs.MAX_AGE + 10)
        progress = Progress("fixture", reply(82), "ready", str, restored=saved)
        progress.expires_at = now + 10
        clock = [now]

        def acquire_launch_lock():
            clock[0] = now + 20

        with (
            patch.object(time, "time", side_effect=lambda: clock[0]),
            patch.object(progress, "show"),
            patch.multiple(
                comfy_jobs,
                start_comfy=lambda _: None,
                use_available_models=lambda *_: None,
                check_comfy_workspace=lambda: None,
            ),
            patch.multiple(state, COMFY_CLI="fixture-cli", DATA=session.root),
            patch.object(comfy_process, "comfy_cli_environment", return_value={}),
            patch.object(comfy_process, "_cli_lock") as launch_lock,
            patch.object(comfy_process.subprocess, "Popen") as submit,
            patch.object(comfy_jobs, "post_comfy") as engine_request,
        ):
            launch_lock.__enter__.side_effect = acquire_launch_lock
            with self.assertRaises(SavedJobExpired):
                comfy_jobs.run_workflow(workflow(82), progress)
        submit.assert_not_called()
        engine_request.assert_not_called()

    def test_recovered_photo_expires_during_uploading_edit(self):
        session = self.session()
        now = time.time()
        clock = [now]
        session.rendered(83, queued_at=now - saved_jobs.MAX_AGE + 10)
        session.rendered(84, queued_at=now)
        request = session.request

        def advance_clock(api, method, fields, *args, **kwargs):
            if (
                method == "editMessageText"
                and fields["message_id"] == 183
                and fields["text"] == translate("en", "uploading")
            ):
                clock[0] = now + 20
            return request(api, method, fields, *args, **kwargs)

        session.request = advance_clock
        with patch.object(time, "time", side_effect=lambda: clock[0]):
            session.poll()
        self.assertEqual(clock[0], now + 20)
        self.assertEqual(session.renders, [])
        self.assertEqual(session.receipts, [(84, 0, GROUP, 11, False)])
        self.assertIn(
            (183, translate("en", "saved_job_expired")),
            [
                (fields["message_id"], fields["text"])
                for method, fields in session.requests
                if method == "editMessageText"
            ],
        )
        self.assertEqual(list(session.store.read()), [])

    def test_cancel_at_photo_upload_boundary_stops_only_undispatched_work(self):
        for dispatched in (False, True):
            with self.subTest(dispatched=dispatched):
                session = self.session()
                cancelled = session.rendered(83, update_id=909)
                session.rendered(84)
                waiting, release = threading.Event(), threading.Event()
                request = session.request
                answered = []

                def hold():
                    waiting.set()
                    self.assertTrue(release.wait(5))

                def hold_edit(api, method, fields, *args, **kwargs):
                    if (
                        not dispatched
                        and method == "editMessageText"
                        and fields["message_id"] == 183
                        and fields["text"] == translate("en", "uploading")
                    ):
                        hold()
                    result = request(api, method, fields, *args, **kwargs)
                    if method == "answerCallbackQuery":
                        answered.append(fields)
                        release.set()
                    return result

                def hold_upload(number, _index):
                    if dispatched and number == 83:
                        hold()

                def poll(fields):
                    if not fields["offset"]:
                        if session.delivery.restoring:
                            return []
                        self.assertTrue(waiting.wait(5))
                        return [callback(910, "cancel", 183, thread=11)]
                    return session.finish(fields)

                session.request = hold_edit
                session.on_upload = hold_upload
                session.on_poll = poll
                session.poll()
                self.assertEqual(answered, [{"callback_query_id": "910"}])
                self.assertEqual(session.renders, [])
                self.assertEqual(
                    session.receipts,
                    [(83, 0, GROUP, 11, False)] * dispatched
                    + [(84, 0, GROUP, 11, False)],
                )
                self.assertFalse(cancelled.path.exists())
                self.assertEqual(list(session.store.read()), [])

    def test_first_ctrl_c_during_cancel_answer_still_cancels(self):
        session = self.session()
        job = session.rendered(61)
        self.stop_update_worker(session, "cancel")
        self.assertFalse(job.path.exists(), "the cancelled job survived shutdown")
        self.assertFalse((session.root / "receipt.jsonl").exists())
        session.poll()
        self.assertEqual(session.receipts, [])

    def test_first_ctrl_c_during_tuning_confirmation_saves_the_job(self):
        session = self.session()
        self.stop_update_worker(session, "tuning")
        self.assertEqual(
            (session.root / "applied.jsonl").read_text().splitlines(),
            ['"editMessageText"'],
        )
        records = list(session.store.read())
        self.assertEqual(
            len(records), 1, "Telegram displayed submission without a saved job"
        )
        self.assertEqual(records[0].data["reply"]["reply_parameters"]["message_id"], 37)
        self.assertEqual(records[0].data["argument"]["6"]["inputs"]["seed"], 21)
        self.assertTrue(records[0].data["options"]["detail"])
        render = session.render
        session.render = lambda graph, progress: render(
            workflow(graph["6"]["inputs"]["seed"]), progress
        )
        session.on_poll = lambda fields: (
            session.finish(fields) if fields["offset"] else [{"update_id": 82}]
        )
        session.poll()
        self.assertEqual(session.receipts, [(37, 0, TUNE_GROUP, 11, False)])
        self.assertEqual(list(session.store.folder.iterdir()), [])

    def test_first_ctrl_c_during_status_refresh_acknowledges_processed_update(self):
        session = self.session()
        self.stop_update_worker(session, "refresh")
        root = session.root
        self.assertEqual(json.loads((root / "processed.jsonl").read_text()), 80)
        ack = root / "ack.jsonl"
        acknowledged = json.loads(ack.read_text()) if ack.exists() else None
        replayed = []
        pending = [] if acknowledged == 81 else [{"update_id": 80}]

        def poll(fields):
            if pending:
                return [pending.pop()]
            return session.finish(fields)

        session.on_poll = poll
        session.poll(lambda update, *_: replayed.append(update["update_id"]))
        self.assertEqual((acknowledged, replayed), (81, []))

    def test_first_ctrl_c_does_not_interrupt_a_locked_future(self):
        root = self.session().root
        result = subprocess.run(
            [sys.executable, "-m", "tests.test_saved_jobs", str(root), "stop:future"],
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertTrue((root / "unlocked").exists())

    def test_first_ctrl_c_interrupts_unresponsive_telegram_startup(self):
        for method in ("getMe", "getWebhookInfo"):
            with self.subTest(method=method):
                root = self.session().root
                with subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "tests.test_saved_jobs",
                        str(root),
                        f"stop:{method}",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ) as child:
                    try:
                        wait_for(lambda: (root / "waiting").exists())
                        send_ctrl_c(child, root)
                        self.assertEqual(child.wait(2), 130)
                    finally:
                        if child.poll() is None:
                            kill_tree(child)

    def test_forced_terminal_exit_preserves_failed_cli_render_for_restart(self):
        signals = [signal.SIGINT]
        if hasattr(signal, "SIGHUP"):
            signals.append(signal.SIGHUP)
        for signum in signals:
            with self.subTest(signum=signum):
                session = self.session()
                root = session.root
                with subprocess.Popen(
                    [sys.executable, "-m", "tests.test_saved_jobs", str(root), "cli"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ) as child:
                    try:
                        wait_for(lambda: (root / "cli-ready").exists())
                        cli_pid = int((root / "cli-pid").read_text())
                        if signum == signal.SIGINT:
                            send_ctrl_c(child, root)
                            wait_for(
                                lambda: json.loads((root / "status.local").read_text())[
                                    "state"
                                ]
                                == "stop"
                            )
                            send_ctrl_c(child, root)
                        else:
                            child.send_signal(signum)
                        self.assertEqual(child.wait(8), 128 + signum)
                        wait_for(lambda: not psutil.pid_exists(cli_pid))
                    finally:
                        if child.poll() is None:
                            kill_tree(child)
                        if (root / "cli-ready").exists():
                            try:
                                fixture = psutil.Process(
                                    int((root / "cli-pid").read_text())
                                )
                                fixture.kill()
                                fixture.wait(timeout=5)
                            except psutil.NoSuchProcess:
                                pass
                self.assertTrue((root / "render-ended").exists())
                self.assertIn(
                    "comfy CLI returned no output", (root / "bot.log").read_text()
                )
                progress = [
                    json.loads(line)
                    for line in (root / "progress.jsonl").read_text().splitlines()
                ]
                records = list(session.store.read())
                self.assertEqual(
                    (
                        len(records),
                        [item for item in progress if item.startswith("❌")],
                    ),
                    (1, []),
                )
                self.assertEqual(records[0].data["interruptions"], 0)
                session.poll()
                self.assertEqual(session.renders, [])
                self.assertEqual(session.receipts, [])
                self.assertTrue(records[0].path.exists())

    def test_real_sigterm_and_sigkill_resume_all_four_states(self):
        if os.name == "nt":
            # Windows cannot catch SIGTERM or receive SIGHUP. Terminate the tree directly.
            cases = (("kill", None, 1), ("interrupt", signal.SIGINT, 130))
        else:
            cases = (
                ("terminate", signal.SIGTERM, 0),
                ("kill", signal.SIGKILL, -9),
                ("hangup", signal.SIGHUP, 129),
                ("interrupt", signal.SIGINT, 130),
            )
        for mode, signum, exit_code in cases:
            with self.subTest(signum=signum):
                session = self.session()
                root = session.root
                terminal = root / "terminal.log"
                with (
                    terminal.open("w") as stream,
                    subprocess.Popen(
                        [sys.executable, "-m", "tests.test_saved_jobs", str(root)],
                        stdout=stream,
                        stderr=subprocess.STDOUT,
                    ) as child,
                ):
                    try:

                        wait_for((root / "jobs-ready").exists)
                        records = [
                            json.loads(path.read_text(encoding="utf-8"))
                            for path in sorted(session.store.folder.glob("*.json"))
                        ]
                        self.assertTrue(four_states_ready(records))
                        if signum is None:
                            kill_tree(child)
                        elif signum == signal.SIGINT:
                            send_ctrl_c(child, root)
                        else:
                            child.send_signal(signum)
                        if mode in ("terminate", "interrupt"):
                            wait_for(
                                lambda: '"state": "stop"'
                                in (root / "status.local").read_text()
                            )
                            if mode == "terminate":
                                (root / "release").touch()
                            else:
                                send_ctrl_c(child, root)
                        self.assertEqual(child.wait(8), exit_code)
                    finally:
                        if child.poll() is None:
                            kill_tree(child)
                records = list(session.store.read())
                if os.name != "nt":
                    self.assertEqual(stat_mode(session.store.folder), 0o700)
                    self.assertTrue(
                        all(stat_mode(item.path) == 0o600 for item in records)
                    )
                self.assertNotIn("Fixture group name", records[0].path.read_text())
                self.assertIn(SECRET, records[0].path.read_text())
                self.assertTrue(records[0].result().images[0].message_id)
                self.assertEqual(records[2].data["interruptions"], int(mode == "kill"))
                self.assertEqual(records[2].data["argument"]["1"]["inputs"]["seed"], 3)
                session.on_poll = lambda fields: (
                    session.finish(fields) if fields["offset"] else [{"update_id": 2}]
                )
                session.poll()
                self.assertEqual(session.renders, [4])
                self.assertEqual(session.interrupts, [])
                self.assertEqual(
                    [item[:2] for item in session.receipts],
                    [
                        (1, 1),
                        (2, 0),
                        *([(3, 0)] if mode == "terminate" else []),
                        (4, 0),
                    ],
                )
                remaining = list(session.store.read())
                self.assertEqual(
                    [item.data["prompt_id"] for item in remaining],
                    [] if mode == "terminate" else ["prompt-3"],
                )
                for filename in ("terminal.log", "bot.log", "status.local"):
                    self.assertNotIn(SECRET, (root / filename).read_text())

    def test_groups_threads_frozen_options_and_tagging(self):
        session = self.session()
        session.settings(OTHER)
        tuned = workflow(12)
        tuned["1"]["_meta"] = {"telecomfy_tuned": True}
        session.seed(12, group=OTHER, thread=31).save(argument=tuned)
        session.seed(13, thread=41, kind="tags")
        hires = workflow(14)
        hires["103"] = {
            "class_type": "ImageScale",
            "inputs": {"width": 512, "height": 512},
        }
        hires["106"] = {
            "class_type": "UpscaleModelLoader",
            "inputs": {"model_name": "fake-upscaler"},
        }
        session.seed(14, thread=42).save(argument=hires)
        image = session.rendered(15, thread=43)
        image.data["result"]["images"][0]["future_metadata"] = {"example": True}
        image.save()
        session.rendered(16, thread=44)
        graphs = []
        render = session.render

        def inspect(graph, progress):
            graphs.append(graph)
            self.assertTrue(progress.saved.data["options"]["detail"])
            self.assertTrue(progress.saved.data["options"]["can_upscale"])
            return render(graph, progress)

        session.render = inspect
        session.poll()
        self.assertEqual(session.renders, [12, 14])
        self.assertEqual(
            session.receipts,
            [
                (12, 0, OTHER, 31, False),
                (13, "tags", GROUP, 41, False),
                (14, 0, GROUP, 42, False),
                (15, 0, GROUP, 43, False),
                (16, 0, GROUP, 44, False),
            ],
        )
        self.assertEqual((session.root / "tagged.jsonl").read_text().strip(), "0.45")
        self.assertEqual(graphs[0]["1"]["_meta"], tuned["1"]["_meta"])
        self.assertEqual(graphs[1]["106"], hires["106"])
        self.assertEqual(list(session.store.folder.iterdir()), [])

    def test_pending_batch_and_individual_spoiler_edits_resume(self):
        for individual in (False, True):
            with self.subTest(individual=individual):
                session = self.session()
                job = session.rendered(62)
                result = job.result()
                message = {
                    "message_id": 902,
                    "chat": {"id": GROUP, "type": "supergroup", "is_forum": True},
                    "from": {"id": 42, "is_bot": True},
                    "photo": [{"file_id": "fake-photo"}],
                    "reply_markup": {
                        "inline_keyboard": [
                            [{"text": "Cover", "callback_data": "cover:on:7"}]
                        ]
                    },
                    "has_media_spoiler": False,
                }
                result.images.insert(
                    0,
                    PreparedImage(
                        None, ("3", 0, 2), message_id=902, telegram_photo=message
                    ),
                )
                result.total = 2
                job.rendered(result)
                callback = {
                    "update_id": 1,
                    "callback_query": {
                        "id": "cover",
                        "data": "cover:on:7",
                        "from": {"id": 7},
                        "message": (
                            message
                            if individual
                            else {
                                "message_id": 162,
                                "chat": message["chat"],
                            }
                        ),
                    },
                }

                def poll(fields):
                    if fields["offset"]:
                        session.stop()
                    return [callback, *({"update_id": i} for i in range(2, 101))]

                session.on_poll = poll
                dispatch = main.handle_update
                with patch.object(
                    main,
                    "CoverUpdates",
                    lambda request: CoverUpdates(request, threaded=False),
                ):
                    session.poll(
                        lambda item, *args: (
                            dispatch(item, *args) if "callback_query" in item else False
                        )
                    )
                self.assertEqual(session.receipts, [])
                self.assertFalse(
                    any(method == "editMessageMedia" for method, _ in session.requests)
                )
                session.on_poll = session.finish
                session.poll()
                self.assertEqual(session.receipts, [(62, 0, GROUP, 11, not individual)])
                self.assertEqual(
                    [
                        (fields["message_id"], fields["media"]["has_spoiler"])
                        for method, fields in session.requests
                        if method == "editMessageMedia"
                    ],
                    [(902, True)],
                )

        session = self.session()
        job = session.rendered(62)
        result = job.result()
        result.images.insert(
            0,
            PreparedImage(
                None,
                ("3", 0, 2),
                message_id=902,
                telegram_photo={
                    "photo": [{"file_id": "fixture-photo"}],
                    "reply_markup": {
                        "inline_keyboard": [
                            [{"text": "Cover", "callback_data": "cover:off:7"}]
                        ]
                    },
                    "has_media_spoiler": True,
                },
            ),
        )
        result.total = 2
        job.rendered(result)
        self.stop_update_worker(session, "covers")
        applied = (session.root / "cover-applied.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line) for line in applied], [True, False])
        (pending,) = session.store.read()
        self.assertTrue(pending.data["covers"]["902"])
        session.poll()
        self.assertEqual(
            [
                (fields["message_id"], fields["media"]["has_spoiler"])
                for method, fields in session.requests
                if method == "editMessageMedia"
            ],
            [(902, True)],
        )

    def test_recovered_output_review_counts_crashes_and_resets_after_success(self):
        session = self.session()
        session.settings(
            GROUP,
            content_filter_output_enabled=True,
            content_filter_terms=["blocked"],
            tag_threshold=0.5,
        )
        job = session.rendered(63)
        graph = workflow(63)
        graph["1"]["inputs"]["latent_image"] = ["4", 0]
        graph["4"] = {"class_type": "EmptyLatentImage", "inputs": {}}
        job.save(argument=graph)
        counts = []
        for _ in range(2):
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "tests.test_saved_jobs",
                    str(session.root),
                    "review",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 71, result.stderr)
            counts.append(json.loads(job.path.read_text())["interruptions"])

        accepted = session.rendered(64, interruptions=1)
        accepted.save(argument=graph, interruptions=1)
        successful_counts = []
        reviews = []

        def approve(name, *_):
            reviews.append(name)
            return "allowed"

        def upload(number, index):
            if number == 64:
                successful_counts.append(
                    json.loads(accepted.path.read_text())["interruptions"]
                )

        session.on_upload = upload
        with (
            patch.object(state, "TAG_WORKFLOW", session.root / "tagger.json"),
            patch.object(bot_jobs, "tag_image", approve),
        ):
            session.poll()
        self.assertEqual(
            (counts, reviews, successful_counts, session.receipts),
            ([1, 2], ["saved-64.png [output]"], [0], [(64, 0, GROUP, 11, False)]),
        )
        self.assertTrue(
            any(
                method == "editMessageText"
                and fields["message_id"] == 163
                and fields["text"] == translate("en", "saved_job_interrupted")
                for method, fields in session.requests
            )
        )
        self.assertEqual(list(session.store.folder.iterdir()), [])

    def test_callbacks_from_second_batch_run_before_recovered_upload(self):
        session = self.session()
        session.rendered(10)
        job = session.rendered(11)
        batch = job.result()
        batch.total += 1
        batch.images.insert(
            0,
            PreparedImage(
                None,
                ("3", 1, 2),
                message_id=901,
                telegram_photo={
                    "photo": [{"file_id": "fixture-photo"}],
                    "reply_markup": {
                        "inline_keyboard": [
                            [{"text": "Cover", "callback_data": "cover:on:7"}]
                        ]
                    },
                    "has_media_spoiler": False,
                },
            ),
        )
        job.rendered(batch)
        session.deleted.add(111)
        calls = 0
        replacement_attempts = 0
        wait_times = []
        request = session.request

        def limited(api, method, fields, *args, **kwargs):
            nonlocal replacement_attempts
            if method == "editMessageReplyMarkup" and fields["message_id"] == 110:
                session.requests.append((method, fields))
                raise error(429, "buttons limited")
            if (
                method == "sendMessage"
                and fields.get("reply_parameters", {}).get("message_id") == 11
                and fields.get("disable_notification")
            ):
                replacement_attempts += 1
                if replacement_attempts == 1:
                    raise error(429, "replacement limited")
            return request(api, method, fields, *args, **kwargs)

        def callback(number, action, progress):
            return {
                "update_id": number,
                "callback_query": {
                    "id": str(number),
                    "data": action,
                    "from": {"id": 7},
                    "message": {
                        "message_id": progress,
                        "message_thread_id": 11,
                        "chat": {
                            "id": GROUP,
                            "type": "supergroup",
                            "is_forum": True,
                        },
                    },
                },
            }

        def poll(fields):
            nonlocal calls
            calls += 1
            if calls == 1:
                return [{"update_id": i, "fixture": True} for i in range(1, 101)]
            if calls == 2:
                self.assertEqual(session.receipts, [])
                return [callback(101, "cancel:", 110), callback(102, "cover:on:7", 111)]
            return session.finish(fields)

        dispatch = main.handle_update
        session.on_poll = poll
        session.request = limited
        with patch.object(main, "time", SimpleNamespace(sleep=wait_times.append)):
            session.poll(
                lambda item, *args: (
                    False if item.get("fixture") else dispatch(item, *args)
                )
            )
        self.assertEqual(len(wait_times), 1)
        self.assertEqual(replacement_attempts, 2)
        self.assertEqual(
            sum(
                method == "editMessageReplyMarkup" and fields["message_id"] == 110
                for method, fields in session.requests
            ),
            1,
        )
        self.assertEqual(session.renders, [])
        self.assertEqual(session.receipts, [(11, 0, GROUP, 11, True)])
        self.assertTrue(
            any(
                method == "editMessageMedia"
                and fields["message_id"] == 901
                and fields["media"]["has_spoiler"]
                for method, fields in session.requests
            )
        )
        self.assertEqual(list(session.store.folder.iterdir()), [])

    def test_outage_past_observation_deadline_monitors_active_original(self):
        session = self.session()
        records = {
            number: session.seed(number, stage="running", prompt_id=f"prompt-{number}")
            for number in range(70, 74)
        }
        records[72].save(queued_at=time.time() - saved_jobs.MAX_AGE + 30)
        session.seed(
            74,
            stage="running",
            prompt_id="prompt-74",
            queued_at=time.time() - saved_jobs.MAX_AGE - 1,
        )
        session.image(session.output / "recovered.png", 0)
        initial, after = [], []
        calls = clock_shift = 0
        scan_done = threading.Event()
        running = {}
        local_deadline = 1.5

        def engine(route, *, timeout):
            self.assertGreater(timeout, 0)
            if route == "queue":
                queued = [70] if session.delivery.drained_outage else records
                return {
                    "queue_running": [[0, f"prompt-{n}"] for n in queued],
                    "queue_pending": [],
                }
            prompt_id = route.removeprefix("history/")
            if not session.delivery.drained_outage:
                initial.append(prompt_id)
                wait_for(lambda: session.delivery.waiting_for_poll)
                return {}
            after.append(prompt_id)
            self.assertTrue(scan_done.wait(3))
            if prompt_id != "prompt-70":
                return {}
            future, progress = running[170]
            self.assertFalse(future.done())
            self.assertTrue(progress.cover.covered)
            self.assertEqual(progress.original_prompt_id, "prompt-70")
            if after.count(prompt_id) == 1:
                return {}
            return {
                prompt_id: {
                    "status": {"status_str": "success", "completed": True},
                    "outputs": {
                        "3": {
                            "images": [
                                {
                                    "filename": "recovered.png",
                                    "subfolder": "",
                                    "type": "output",
                                }
                            ]
                        }
                    },
                }
            }

        def poll(fields):
            nonlocal calls
            calls += 1
            if calls == 1:
                return []
            if calls == 2:
                wait_for(lambda: len(initial) >= len(records))
                raise OSError("fixture Telegram outage")
            if calls == 3:
                return [{"update_id": i, "fixture": True} for i in range(1, 101)]
            if calls == 4:
                self.assertEqual(after, [])
                return [
                    callback(101, "cancel:", 171, thread=11, date=1),
                    callback(102, "cover:on:7", 170, thread=11, date=1),
                ]
            return session.finish(fields)

        def offline_wait(_):
            nonlocal clock_shift
            clock_shift = 60
            time.sleep(local_deadline + 0.15)

        handle = main.handle_update
        retry = Bot.retry_recoveries

        def dispatch(update, groups, *args):
            if update.get("fixture"):
                return False
            if not running:
                running.update(groups[GROUP].running)
            return handle(update, groups, *args)

        def retry_after_drain(group):
            retry(group)
            if not scan_done.is_set():
                self.assertEqual(group.running[170], running[170])
                scan_done.set()

        session.on_poll = poll
        with (
            patch.object(state, "TIMEOUT", local_deadline),
            patch.object(comfy_jobs, "comfy_json", side_effect=engine),
            patch("app.comfy.idle.comfy_queue", return_value=False),
            patch("app.chat.progress.cancel_job") as cancel_job,
            patch.object(main, "time", SimpleNamespace(sleep=offline_wait)),
            patch.object(
                bot_jobs,
                "time",
                SimpleNamespace(
                    monotonic=time.monotonic, time=lambda: time.time() + clock_shift
                ),
            ),
            patch.object(Bot, "retry_recoveries", retry_after_drain),
        ):
            session.poll(dispatch)

        self.assertCountEqual(
            initial, ["prompt-70", "prompt-71", "prompt-72", "prompt-73"]
        )
        self.assertCountEqual(
            after, ["prompt-70", "prompt-70", "prompt-73", "prompt-73"]
        )
        self.assertTrue(scan_done.is_set())
        self.assertEqual(session.renders, [])
        self.assertEqual(session.receipts, [(70, 0, GROUP, 11, True)])
        cancel_job.assert_called_once_with("prompt-71")
        self.assertTrue(running[171][1].cancelled)
        self.assertFalse(records[71].path.exists())

    def test_expired_filtered_missing_group_topic_and_twice_interrupted(self):
        session = self.session()
        session.settings(
            GROUP,
            content_filter_enabled=True,
            content_filter_terms=["lavender"],
            content_filter_output_enabled=False,
        )
        session.settings(OTHER)
        session.members[OTHER] = "kicked"
        session.seed(20, queued_at=time.time() - 24 * 3600 - 1)
        session.seed(21)
        session.seed(22, group=OTHER)
        session.seed(23, group=-103)
        session.seed(24, interruptions=2, stage="running")
        session.seed(25, thread=99, kind="tags")
        session.deleted.add(125)
        session.poll()
        reasons = {
            fields["message_id"]: fields["text"]
            for method, fields in session.requests
            if method == "editMessageText"
        }
        self.assertEqual(
            reasons,
            {
                120: translate("en", "saved_job_expired"),
                121: translate("en", "filter_prompt_blocked"),
                122: translate("en", "saved_job_group"),
                123: translate("en", "saved_job_group"),
                124: translate("en", "saved_job_interrupted"),
                125: translate("en", "saved_job_topic"),
            },
        )
        self.assertEqual(session.renders, [])
        self.assertEqual(list(session.store.folder.iterdir()), [])

    def test_corrupt_unwritable_and_changed_or_missing_images(self):
        session = self.session()
        session.rendered(31, missing=True)
        session.rendered(32)
        changed = session.output / "saved-32.png"
        session.image(changed, 1)
        before = changed.read_bytes()
        corrupt = session.seed(33)
        corrupt.path.write_text(SECRET)
        session.poll()
        self.assertEqual(session.renders, [])
        self.assertEqual(changed.read_bytes(), before)
        self.assertEqual(
            [
                job.data["reply"]["reply_parameters"]["message_id"]
                for job in session.store.read()
            ],
            [31, 32],
        )

        fresh = self.session()
        seen = False

        def update(_, groups, *_args):
            nonlocal seen
            if not seen:
                seen = True
                group = groups[GROUP]
                group.queue_image_reply(reply(34), workflow(34), group.render_and_reply)
            return True

        fresh.on_poll = lambda fields: (
            fresh.finish(fields) if seen else [{"update_id": 1}]
        )
        with patch.object(
            saved_jobs, "write_json", side_effect=PermissionError(SECRET)
        ):
            fresh.poll(update)
        self.assertEqual(fresh.renders, [34])
        self.assertEqual(fresh.receipts, [(34, 0, GROUP, 11, False)])
        self.assertEqual(list(fresh.store.folder.iterdir()), [])

    def test_uncertain_send_during_stop_gets_one_retry_after_restart(self):
        session = self.session()
        session.rendered(41)
        started = threading.Event()

        def upload(*_):
            started.set()
            wait_for(lambda: session.delivery.ending)
            raise TransportError("fixture response lost")

        def poll(fields):
            if started.is_set():
                session.stop()
            return session.finish(fields)

        session.on_poll = poll
        session.on_upload = upload
        session.poll()
        (job,) = session.store.read()
        self.assertEqual(job.result().images[0].uncertain_attempts, 1)
        self.assertEqual(job.data["interruptions"], 0)
        session.on_poll = session.finish
        session.on_upload = lambda *_: None
        session.poll()
        self.assertEqual(session.renders, [])
        self.assertEqual(session.receipts, [(41, 0, GROUP, 11, False)])
        self.assertEqual(list(session.store.folder.iterdir()), [])

    def test_temporary_membership_error_keeps_record_and_retries(self):
        session = self.session()
        job = session.rendered(51)
        request = session.request
        attempts = 0

        def flaky(api, method, fields, *args, **kwargs):
            nonlocal attempts
            if method == "getChatMember":
                attempts += 1
                self.assertTrue(job.path.is_file())
                if attempts == 1:
                    raise RequestNotSent("fixture Telegram temporarily unavailable")
            return request(api, method, fields, *args, **kwargs)

        session.request = flaky
        with patch.object(
            main, "time", SimpleNamespace(sleep=lambda _: time.sleep(0.01))
        ):
            session.poll()
        self.assertEqual(attempts, 2)
        self.assertEqual(session.receipts, [(51, 0, GROUP, 11, False)])
        self.assertFalse(job.path.exists())


def stat_mode(path):
    return path.stat().st_mode & 0o777


if __name__ == "__main__":
    modes = {"cli": cli_worker, "review": review_worker}
    mode = sys.argv[2] if len(sys.argv) > 2 else ""
    watch_ctrl_c(Path(sys.argv[1]))
    if mode.startswith("stop:"):
        stop_worker(Path(sys.argv[1]), mode.partition(":")[2])
    elif mode.startswith("update:"):
        update_worker(Path(sys.argv[1]), mode.partition(":")[2])
    else:
        modes.get(mode, worker)(Path(sys.argv[1]))
