import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch
from urllib.parse import parse_qsl

import httpx
from PIL import Image, PngImagePlugin

from tests.fake_telegram import FakeTransport
from tests.patches import patch_comfy_requests, patch_users
from tests.workflows import filled_example
from app import main as bot
from app.chat import panels, updates
from app.chat import covers
from app.chat import covers as chat_covers
from app.comfy import jobs as comfy_jobs
from app.comfy import state
from app.comfy import tagger as comfy_tagger
from app.messaging import telegram_api
from app.messaging.telegram_ptb import PtbTransport

API = "https://telegram.test/api"
GROUP, OTHER = -101, -102
ADMIN, MEMBER = 8, 9
SETTINGS, TOPIC, SECOND_TOPIC = 17, 33, 34


class SpoilerTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch_users((bot, comfy_jobs, comfy_tagger), "start_comfy"))
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        for name, value in {
            "WORKFLOW": filled_example(self.root),
            "TAG_WORKFLOW": Path("no-tagger.json"),
            "ROOMS_FILE": self.root / "rooms.json",
            "OUTPUT": self.root,
        }.items():
            stack.enter_context(patch.object(state, name, value))
        self.sent = []
        requests = stack.enter_context(patch_comfy_requests(side_effect=self.request))
        stack.enter_context(
            patch.object(telegram_api, "_active_transport", FakeTransport(requests))
        )
        self.queue_job = bot.Bot.queue_job
        self.jobs = stack.enter_context(patch.object(bot.Bot, "queue_job"))
        self.groups = {}
        for chat in (GROUP, OTHER):
            group = self.groups[chat] = self.open_group(chat)
            group.initialized = True
            group.rooms = {panels.SETTINGS: {"thread": SETTINGS}}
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
        updates.handle_update(update, self.groups, self.open_group, API, "TestBot", 42)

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

    def test_a_photo_is_edited_in_place(self):
        message = {
            "message_id": 5,
            "chat": {"id": GROUP},
            "photo": [{"file_id": "small"}, {"file_id": "large"}],
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": "Again", "callback_data": "again:"}],
                    [chat_covers.cover_button(False, 7)],
                ]
            },
        }
        bodies = []

        def network(request):
            bodies.append((str(request.url), request.content))
            return httpx.Response(200, json={"ok": True, "result": {}})

        client = PtbTransport(
            api_options={"transport": httpx.MockTransport(network)},
            poll_options={"trust_env": False},
        )
        with client, patch.object(telegram_api, "_active_transport", client):
            updates = covers.CoverUpdates(telegram_api.request, threaded=False)
            updates.set_photo(self.groups[GROUP], message, True)
            self.assertTrue(updates.step())
        url, body = bodies.pop()
        self.assertTrue(url.endswith("/editMessageMedia"))
        fields = {key: json.loads(value) for key, value in parse_qsl(body.decode())}
        self.assertEqual(fields["message_id"], 5)
        self.assertEqual(
            fields["media"],
            {"type": "photo", "media": "large", "has_spoiler": True},
        )
        again, cover = fields["reply_markup"]["inline_keyboard"]
        self.assertEqual(again[0]["callback_data"], "again:")
        self.assertEqual(cover[0]["callback_data"], "cover:off:7")
        self.assertEqual(bodies, [])

    @staticmethod
    def telegram(api, method, fields=None, **kwargs):
        return {"result": {"message_id": 1}}


if __name__ == "__main__":
    unittest.main()
