import io
import json
import re
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl

import httpx
from PIL import Image, PngImagePlugin

import bot
import covers
import telegram_api
from telegram_ptb import PtbTransport

API = "https://telegram.test/api"
GROUP, OTHER = -101, -102
ADMIN, MEMBER = 8, 9
SETTINGS, TOPIC, SECOND_TOPIC = 17, 33, 34
REAL_REQUEST = telegram_api._request_json


class SpoilerTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        for name, value in {
            "WORKFLOW": Path(bot.__file__).with_name("examples")
            / "text-to-image-hires.json",
            "TAG_WORKFLOW": None,
            "ROOMS_FILE": self.root / "rooms.json",
            "OUTPUT": self.root,
            "HIRES_MODEL": "upscale.pth",
            "SETUP_CHECKPOINT": None,
            "SETUP_MISSING_CHECKPOINT": None,
            "SETUP_UPSCALER": None,
        }.items():
            stack.enter_context(patch.object(bot, name, value))
        self.sent = []
        requests = stack.enter_context(
            patch.object(bot, "request_json", side_effect=self.request)
        )
        stack.enter_context(patch.object(telegram_api, "_request_json", requests))
        self.queue_job = bot.Bot.queue_job
        self.jobs = stack.enter_context(patch.object(bot.Bot, "queue_job"))
        self.groups = {}
        for chat in (GROUP, OTHER):
            group = self.groups[chat] = self.open_group(chat)
            group.initialized = True
            group.rooms = {bot.SETTINGS: {"thread": SETTINGS}}
            group.save_rooms()
            group.initialize_generation_settings()

    def open_group(self, chat):
        return bot.Bot(API, chat, None, None, SimpleQueue())

    def request(self, url, fields=None, **kwargs):
        if url.endswith("/getChatMember"):
            admin = fields["user_id"] == ADMIN
            return {"result": {"status": "administrator" if admin else "member"}}
        self.sent.append((url.rpartition("/")[2], fields))
        return {"result": {"message_id": 100 + len(self.sent)}}

    def update(self, chat, thread, *, user=ADMIN, data=None, text=None, **fields):
        """Send a prompt, or press a button on a message that the Bot sent."""
        message = {
            "message_id": 7,
            "message_thread_id": thread,
            "chat": {"id": chat, "type": "supergroup", "is_forum": True},
            "from": {"id": user} if data is None else {"id": 42, "is_bot": True},
            **fields,
        }
        if data is None:
            update = {"message": {**message, "text": text}}
        else:
            message["reply_markup"] = {"inline_keyboard": [[{"callback_data": data}]]}
            update = {
                "callback_query": {
                    "id": "tap",
                    "from": {"id": user},
                    "message": message,
                    "data": data,
                }
            }
        bot.handle_update(update, self.groups, self.open_group, API, "TestBot", 42)

    def topic_button(self, chat, thread, prefix):
        view = self.groups[chat].topic_settings_view(thread)
        for page in ("main", "inherit"):
            view = self.groups[chat].topic_settings_view(thread, page)
            for row in view["reply_markup"]["inline_keyboard"]:
                for entry in row:
                    data = entry["callback_data"].split(":", 3)[3]
                    if data.startswith(prefix):
                        return entry["callback_data"]
        self.fail(f"No {prefix} button")

    def generated(self, chat=GROUP, thread=TOPIC, *, text="a cat", **fields):
        """Submit a prompt or press an image button and return the queued states."""
        self.jobs.reset_mock()
        self.update(chat, thread, text=text, **fields)
        self.assertTrue(self.jobs.called)
        return [call.kwargs["spoiler"] for call in self.jobs.call_args_list]

    def test_defaults_are_off_and_scoped_to_their_group_and_topic(self):
        first, second = self.groups.values()
        before = second.rooms_file.read_bytes()
        self.assertEqual(self.generated(), [False])
        self.update(GROUP, SETTINGS, data="spoiler:on", user=MEMBER)
        self.assertEqual(self.generated(), [False])
        self.update(GROUP, SETTINGS, data="spoiler:on")
        self.assertEqual(self.generated(), [True])
        self.assertEqual(self.generated(OTHER), [False])

        member = self.topic_button(GROUP, TOPIC, "spoiler:off")
        self.update(GROUP, TOPIC, data=member, user=MEMBER)
        self.assertEqual(self.generated(), [True])
        self.update(GROUP, TOPIC, data=self.topic_button(GROUP, TOPIC, "spoiler:off"))
        self.assertEqual(self.generated(), [False])
        self.assertEqual(self.generated(thread=SECOND_TOPIC), [True])
        self.assertEqual(second.rooms_file.read_bytes(), before)

        self.groups[GROUP] = first = self.open_group(GROUP)
        self.assertEqual(self.generated(), [False])
        reset = self.topic_button(GROUP, TOPIC, "inherit:spoiler")
        self.update(GROUP, TOPIC, data=reset)
        self.assertEqual(first.topic_overrides(TOPIC), {})
        self.assertEqual(self.generated(), [True])
        self.update(GROUP, SETTINGS, data="spoiler:off")
        self.assertEqual(self.generated(), [False])
        with (
            patch.object(first, "save_rooms", side_effect=PermissionError),
            self.assertLogs(level="WARNING"),
        ):
            self.update(GROUP, SETTINGS, data="spoiler:on")
        self.assertEqual(self.generated(), [False])

    def test_spoiler_formatting_hides_one_job_and_leaves_its_prompt_alone(self):
        def prompt():
            workflow = self.jobs.call_args.args[2]
            node = bot.prompt_node(workflow, "positive")
            return bot.get_widget(node, "text"), workflow["extra"]

        self.assertEqual(self.generated(text="Red Hat, cat"), [False])
        plain = prompt()
        for kind, offset, length, expected in (
            ("spoiler", 0, 12, True),
            ("spoiler", 4, 3, True),
            ("bold", 0, 12, False),
        ):
            with self.subTest(kind=kind, length=length):
                entity = {"type": kind, "offset": offset, "length": length}
                self.assertEqual(
                    self.generated(text="Red Hat, cat", entities=[entity]), [expected]
                )
                self.assertEqual(prompt(), plain)
        self.assertEqual(self.generated(), [False])

    def test_rerenders_keep_a_hidden_source_hidden(self):
        workflow = {
            "4": {
                "class_type": "CheckpointLoaderSimple",
                "inputs": {"ckpt_name": "a.safetensors"},
            },
            "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "cat"}},
            "7": {"class_type": "CLIPTextEncode", "inputs": {"text": "bad"}},
            "6": {
                "class_type": "KSampler",
                "inputs": {
                    "model": ["4", 0],
                    "positive": ["5", 0],
                    "negative": ["7", 0],
                    "latent_image": ["10", 0],
                    "sampler_name": "euler",
                    "scheduler": "normal",
                    "denoise": 1,
                    "steps": 20,
                    "cfg": 5,
                    "seed": 7,
                },
            },
            "8": {
                "class_type": "VAEDecode",
                "inputs": {"samples": ["6", 0], "vae": ["4", 2]},
            },
            "10": {
                "class_type": "EmptyLatentImage",
                "inputs": {"width": 64, "height": 64, "batch_size": 1},
            },
            "11": {
                "class_type": "ImageScale",
                "inputs": {"image": ["8", 0], "width": 64, "height": 64},
            },
            "12": {"class_type": "SaveImage", "inputs": {"images": ["11", 0]}},
        }
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("prompt", json.dumps(workflow))
        Image.new("RGB", (8, 8)).save(self.root / "a.png", pnginfo=metadata)
        for default in (False, True):
            self.groups[GROUP].save_generation_settings(spoiler=default)
            for source in ({}, {"has_media_spoiler": True}):
                for action, count in (("again", 1), ("again4", 4), ("hires", 1)):
                    with self.subTest(default=default, source=source, action=action):
                        self.assertEqual(
                            self.generated(data=f"{action}:a.png", **source),
                            [default or bool(source)] * count,
                        )
                        for call in self.jobs.call_args_list:
                            self.assertEqual(call.kwargs["owner"], ADMIN)

    def test_photos_use_the_state_when_they_are_sent(self):
        paths = []
        for number in range(3):
            path = self.root / f"{number}.png"
            Image.new("RGB", (8, 8)).save(path)
            paths.append((path, None))
        progress = Mock(
            cover=bot.JobState(False), message_id=1, owner=7, hidden_prompts=frozenset()
        )
        uploads = []

        def upload(api, method, fields, *_):
            fields = fields() if callable(fields) else fields
            uploads.append((method, fields.get("has_spoiler")))
            progress.cover.covered = len(uploads) == 1
            return {"result": {"message_id": 1}}

        reply = {"chat_id": GROUP, "reply_parameters": {"message_id": 7}}
        with (
            patch.object(bot, "render", return_value=paths),
            patch.object(bot, "upload", upload),
        ):
            self.groups[GROUP].render_and_reply(reply, {}, progress)
            bot.send_original(API, reply, paths[0][0])
        self.assertEqual(
            uploads,
            [
                ("sendPhoto", None),
                ("sendPhoto", True),
                ("sendPhoto", None),
                ("sendDocument", None),
            ],
        )

    def test_queued_choice_reaches_telegram_after_the_default_changes(self):
        path = self.root / "a.png"
        Image.new("RGB", (8, 8)).save(path)
        group = self.groups[GROUP]
        group.idle = bot.IdleTimer(5)
        started, uploads = threading.Event(), []

        def network(request):
            uploads.append(("ptb", request.content))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})

        def open_url(request, timeout):
            uploads.append(("urllib", request.data))
            return io.BytesIO(b'{"ok": true, "result": {"message_id": 5}}')

        client = PtbTransport(
            api_options={"transport": httpx.MockTransport(network)},
            poll_options={"trust_env": False},
        )
        with (
            client,
            patch.object(bot.Bot, "queue_job", self.queue_job),
            patch.object(bot, "render", return_value=[(path, None)]),
            patch.object(telegram_api, "urlopen", open_url),
        ):
            for transport in (None, client):
                for hidden in (True, False):
                    started.clear()
                    group.generation_settings["spoiler"] = hidden
                    with ThreadPoolExecutor(1) as group.renderer:
                        gate = group.renderer.submit(started.wait, 5)
                        self.update(GROUP, TOPIC, text="a cat")
                        group.generation_settings["spoiler"] = not hidden
                        with (
                            patch.object(telegram_api, "_active_transport", transport),
                            patch.object(bot, "telegram_request", self.telegram),
                        ):
                            started.set()
                            self.assertTrue(gate.result(5), "The job started early")
                            group.idle.jobs[-1].result(5)
                    with self.subTest(ptb=transport is not None, hidden=hidden):
                        route, body = uploads.pop()
                        self.assertEqual(route, "ptb" if transport else "urllib")
                        self.assertEqual(body.count(b'name="photo"'), 1)
                        value = re.search(
                            rb'name="has_spoiler"\r\n(?:[^\r\n]+\r\n)*\r\n([^\r]*)',
                            body,
                        )
                        self.assertEqual(
                            value and value[1], b"true" if hidden else None
                        )
        self.assertEqual(uploads, [])

    def test_both_transports_edit_a_photo_in_place(self):
        message = {
            "message_id": 5,
            "chat": {"id": GROUP},
            "photo": [{"file_id": "small"}, {"file_id": "large"}],
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": "Again", "callback_data": "again:"}],
                    [bot.cover_button(str, False, 7, frozenset({"positive"}))],
                ]
            },
        }
        bodies = []

        def network(request):
            bodies.append((str(request.url), request.headers, request.content))
            return httpx.Response(200, json={"ok": True, "result": {}})

        def open_url(request, timeout):
            headers = {key.lower(): value for key, value in request.header_items()}
            bodies.append((request.full_url, headers, request.data))
            return io.BytesIO(b'{"ok": true, "result": {}}')

        client = PtbTransport(
            api_options={"transport": httpx.MockTransport(network)},
            poll_options={"trust_env": False},
        )
        with (
            client,
            patch.object(telegram_api, "_request_json", REAL_REQUEST),
            patch.object(telegram_api, "urlopen", open_url),
        ):
            for transport in (None, client):
                with (
                    self.subTest(ptb=transport is not None),
                    patch.object(telegram_api, "_active_transport", transport),
                ):
                    updates = covers.CoverUpdates(bot.telegram_request, threaded=False)
                    updates.set_photo(self.groups[GROUP], message, True)
                    self.assertTrue(updates.step())
                    url, headers, body = bodies.pop()
                    self.assertTrue(url.endswith("/editMessageMedia"))
                    if headers["content-type"].startswith("application/json"):
                        fields = json.loads(body)
                    else:
                        fields = {
                            key: json.loads(value)
                            for key, value in parse_qsl(body.decode())
                        }
                    self.assertEqual(fields["message_id"], 5)
                    self.assertEqual(
                        fields["media"],
                        {"type": "photo", "media": "large", "has_spoiler": True},
                    )
                    again, cover = fields["reply_markup"]["inline_keyboard"]
                    self.assertEqual(again[0]["callback_data"], "again:")
                    self.assertEqual(cover[0]["callback_data"], "cover:off:7:p")
        self.assertEqual(bodies, [])

    @staticmethod
    def telegram(api, method, fields=None, **kwargs):
        return {"result": {"message_id": 1}}


if __name__ == "__main__":
    unittest.main()
