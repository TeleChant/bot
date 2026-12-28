import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

from PIL import Image, PngImagePlugin

import bot
import telegram_api
from tests.fake_telegram import FakeTransport


class UpscaleModelsTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.workflow = self.root / "workflow.json"
        self.template = bot.load_workflow(
            Path(bot.__file__).with_name("examples") / "text-to-image-hires.json"
        )
        self.template["nodes"] += [
            {
                "id": 201,
                "type": "UpscaleModelLoader",
                "widgets_values": ["native-b.pth"],
                "widgets_values_named": {"model_name": "native-b.pth"},
                "inputs": [],
            }
        ]
        self.template["links"] = [
            [item[0], 201, *item[2:]] if item[1] == 101 and item[3] == 107 else item
            for item in self.template["links"]
        ]
        bot.set_widget(bot.hires_node(self.template, 101), "model_name", "native-a.pth")
        self.workflow.write_text(json.dumps(self.template))
        stack.enter_context(
            patch.multiple(
                bot,
                WORKFLOW=self.workflow,
                ROOMS_FILE=self.root / "rooms.json",
                OUTPUT=self.root,
                TAG_WORKFLOW=Path("no-tagger.json"),
            )
        )
        self.available = [
            "native-a.pth",
            "native-b.pth",
            "models/group.pth",
            "topic.pth",
            "other.pth",
        ]
        self.requests = stack.enter_context(
            patch.object(bot, "request_json", side_effect=self.request)
        )
        stack.enter_context(
            patch.object(
                telegram_api, "_active_transport", FakeTransport(self.requests)
            )
        )
        self.jobs = stack.enter_context(patch.object(bot.Bot, "queue_job"))
        self.groups = {}
        for chat in (-101, -102):
            group = self.groups[chat] = self.load(chat)
            group.initialized = True
            group.rooms = {bot.SETTINGS: {"thread": 17}}
            group.initialize_generation_settings()
            group.save_rooms()

    def load(self, chat):
        return bot.Bot("https://mock.telegram", chat, None, None, SimpleQueue())

    def request(self, url, fields=None, **kwargs):
        if url.endswith("/UpscaleModelLoader"):
            if self.available is None:
                raise OSError()
            return {
                "UpscaleModelLoader": {
                    "input": {
                        "required": {
                            "model_name": ["COMBO", {"options": self.available}]
                        }
                    }
                }
            }
        if url.endswith("/getChatMember"):
            return {
                "result": {
                    "status": "administrator" if fields["user_id"] == 8 else "member"
                }
            }
        return {"result": {"message_id": 1000}}

    def update(
        self, chat, thread, *, text=None, data=None, keyboard=(), owner=8, sender=9
    ):
        message = {
            "chat": {"id": chat, "type": "supergroup", "is_forum": True},
            "message_id": 72,
            "message_thread_id": thread,
            "from": {"id": sender},
        }
        if data is not None:
            message["reply_markup"] = {"inline_keyboard": keyboard}
            update = {
                "callback_query": {
                    "id": "action",
                    "from": {"id": owner},
                    "message": message,
                    "data": data,
                }
            }
        else:
            update = {"message": {**message, "text": text}}
        bot.handle_update(
            update, self.groups, self.load, "https://mock.telegram", "Bot", 9
        )

    def pick(self, chat, thread, action, *, owner=8, sender=9):
        group = self.groups[chat]
        if thread == 17:
            _, keyboard = group.settings_view("upscale")
        else:
            keyboard = group.topic_settings_view(thread, "upscale")["reply_markup"][
                "inline_keyboard"
            ]
        data = next(
            entry["callback_data"]
            for row in keyboard
            for entry in row
            if entry["callback_data"] == action
            or f":{action}:" in entry["callback_data"]
        )
        self.update(
            chat, thread, data=data, keyboard=keyboard, owner=owner, sender=sender
        )
        return data, keyboard

    def names(self, chat, thread):
        return set(bot.upscale_names(self.groups[chat].generation_workflow(thread)))

    def set_models(self):
        self.pick(-101, 17, "um:" + bot.upscaler_id("models/group.pth"))
        self.pick(-101, 40, "um:" + bot.upscaler_id("topic.pth"))
        self.pick(-102, 40, "um:" + bot.upscaler_id("other.pth"))

    def test_admin_lists_group_topic_inheritance_restart_and_cross_scope(self):
        self.pick(-101, 17, "um:" + bot.upscaler_id("other.pth"), owner=10)
        self.pick(-101, 17, "um:" + bot.upscaler_id("other.pth"), sender=15)
        self.assertNotIn("upscale_model", self.groups[-101].generation_settings)
        self.set_models()
        self.assertTrue(self.groups[-101].initialize_generation_settings())
        self.update(-101, 45, text="/start")
        self.assertEqual(self.names(-101, 40), {"topic.pth"})
        self.assertEqual(self.names(-101, 41), {"models/group.pth"})
        self.assertEqual(self.names(-102, 40), {"other.pth"})
        self.assertEqual(self.names(-102, 41), {"native-a.pth", "native-b.pth"})

        group = self.groups[-101]
        fields = group.topic_settings_view(40, "upscale")
        self.assertIn("Source: Topic", fields["text"])
        fields = group.topic_settings_view(41, "upscale")
        self.assertIn("Source: Group", fields["text"])
        _, buttons = group.settings_view()
        self.assertTrue(
            any(
                "menu:scale" == button["callback_data"]
                for row in buttons
                for button in row
            )
        )
        self.assertTrue(
            any(
                "menu:upscale" == button["callback_data"]
                for row in buttons
                for button in row
            )
        )

        reset, keyboard = self.pick(-101, 40, "inherit:upscale_model")
        self.update(-102, 40, data=reset, keyboard=keyboard)
        self.assertEqual(self.names(-102, 40), {"other.pth"})
        self.assertEqual(self.names(-101, 40), {"models/group.pth"})
        self.pick(-101, 17, "um:inherit")
        self.groups[-101] = self.load(-101)
        self.groups[-102] = self.load(-102)
        self.update(-101, 45, text="/start")
        self.assertEqual(self.names(-101, 40), {"native-a.pth", "native-b.pth"})
        self.assertEqual(self.names(-102, 40), {"other.pth"})
        self.assertEqual(json.loads(self.workflow.read_text()), self.template)

    def test_missing_catalog_and_stale_callback_do_not_replace_selection(self):
        self.set_models()
        group = self.groups[-101]
        fields = group.topic_settings_view(40, "upscale")
        keyboard = fields["reply_markup"]["inline_keyboard"]
        code = bot.upscaler_id("other.pth")
        clicked = next(
            entry["callback_data"]
            for row in keyboard
            for entry in row
            if f":um:{code}:" in entry["callback_data"]
        )
        self.available.remove("other.pth")
        self.update(-101, 40, data=clicked, keyboard=keyboard)
        self.assertIn("missing", self.requests.call_args.args[1]["text"])
        self.assertEqual(self.names(-101, 40), {"topic.pth"})
        self.available.remove("topic.pth")
        fields = group.topic_settings_view(40, "upscale")
        self.assertIn("missing", fields["text"])
        self.available = None
        self.assertIn("Start ComfyUI", group.topic_settings_view(40, "upscale")["text"])
        self.pick(-101, 40, "inherit:upscale_model")
        self.assertEqual(self.names(-101, 40), {"models/group.pth"})

    def test_direct_and_selected_hires_snapshot_models_before_later_updates(self):
        from comfy_cli.workflow_to_api import convert_ui_to_api

        self.set_models()
        first = self.groups[-101]
        self.assertTrue(first.save_generation_settings(direct=True))
        self.update(-101, 40, text="test image")
        direct = self.jobs.call_args.args[2]
        self.assertEqual(bot.upscale_names(direct), ("topic.pth",))
        schema = {
            "UpscaleModelLoader": {
                "input": {"required": {"model_name": [self.available]}}
            }
        }
        graph = convert_ui_to_api(first.generation_workflow(41), schema)
        graph["108"]["inputs"]["switch"] = False
        path = self.root / "selected.png"
        meta = PngImagePlugin.PngInfo()
        meta.add_text("prompt", json.dumps(graph))
        Image.new("RGB", (16, 16)).save(path, pnginfo=meta)
        message = {"message_thread_id": 40, "chat": {"id": -101}, "message_id": 72}
        first.handle_image("hires", message, path)
        selected = self.jobs.call_args.args[2]
        self.assertTrue(selected["108"]["inputs"]["switch"])
        self.assertEqual(bot.upscale_names(selected), ("topic.pth",))
        self.pick(-101, 40, "inherit:upscale_model")
        self.assertEqual(bot.upscale_names(direct), ("topic.pth",))
        self.assertEqual(bot.upscale_names(selected), ("topic.pth",))
        self.assertEqual(self.names(-101, 40), {"models/group.pth"})
        plain = {
            key: node
            for key, node in graph.items()
            if int(key) not in bot.HIRES_NODES and key != "201"
        }
        plain["11"]["inputs"]["image"] = ["9", 0]
        meta = PngImagePlugin.PngInfo()
        meta.add_text("prompt", json.dumps(plain))
        Image.new("RGB", (16, 16)).save(path, pnginfo=meta)
        first.handle_image("hires", message, path)
        dynamic = self.jobs.call_args.args[2]
        self.assertEqual(dynamic["101"]["inputs"]["model_name"], "models/group.pth")
        self.assertEqual(self.jobs.call_args.args[0]["message_thread_id"], 40)

    def test_runtime_refuses_removed_model_and_reports_load_failure(self):
        self.set_models()
        workflow = self.groups[-101].generation_workflow(40)
        self.available.remove("topic.pth")
        self.available.remove("native-a.pth")  # The host's own model is gone too.
        with (
            patch.object(bot, "ensure_comfy"),
            patch.object(bot, "comfy_queue", return_value=False),
            patch.object(bot, "comfy") as cli,
            self.assertRaisesRegex(bot.ComfyError, "host_upscaler_missing"),
        ):
            bot.run_workflow(workflow, Mock(tr=lambda key, **values: key))
        cli.assert_not_called()
        self.available.append("native-a.pth")
        history = {
            "status": {
                "status_str": "error",
                "messages": [
                    [
                        "execution_error",
                        {
                            "node_type": "UpscaleModelLoader",
                            "exception_type": "ValueError",
                        },
                    ]
                ],
            },
        }
        with self.assertRaisesRegex(bot.ComfyError, "upscale_model_load_failed"):
            bot.history_result("job", history)

    def test_hires_from_old_png_uses_current_native_loaders_after_reset(self):
        from comfy_cli.workflow_to_api import convert_ui_to_api

        self.set_models()
        first = self.groups[-101]
        schema = {
            "UpscaleModelLoader": {
                "input": {"required": {"model_name": [self.available]}}
            }
        }
        graph = convert_ui_to_api(first.generation_workflow(40), schema)
        self.assertEqual(
            bot.upscale_assignments(graph), {"101": "topic.pth", "201": "topic.pth"}
        )
        path = self.root / "old-image.png"
        meta = PngImagePlugin.PngInfo()
        meta.add_text("prompt", json.dumps(graph))
        Image.new("RGB", (16, 16)).save(path, pnginfo=meta)

        self.pick(-101, 40, "inherit:upscale_model")
        self.pick(-101, 17, "um:inherit")
        self.available.remove("topic.pth")
        message = {"message_thread_id": 40, "chat": {"id": -101}, "message_id": 72}
        first.handle_image("hires", message, path)
        selected = self.jobs.call_args.args[2]
        self.assertEqual(
            bot.upscale_assignments(selected),
            {"101": "native-a.pth", "201": "native-b.pth"},
        )
        self.assertTrue(set(bot.upscale_names(selected)).issubset(self.available))
        self.assertEqual(selected["6"]["inputs"]["seed"], graph["6"]["inputs"]["seed"])
        self.assertEqual(
            selected["6"]["inputs"]["steps"], graph["6"]["inputs"]["steps"]
        )
        self.assertEqual(self.names(-102, 40), {"other.pth"})
