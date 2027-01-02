import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

from PIL import Image, PngImagePlugin

from tests.bot_files import agree_to_sdxl
from tests.fake_telegram import FakeTransport
from tests.patches import patch_comfy_requests
from tests.public_comfy import catalog_server
from app.chat import panels, updates
from app.chat.bot import Bot
from app.comfy import api as comfy_api
from app.comfy import jobs as comfy_jobs
from app.comfy import models as comfy_models
from app.comfy import process as comfy_process
from app.comfy import state
from app.messaging import telegram_api
from app.paths import ASSETS
from app.workflow import canvas as workflow_canvas
from app.workflow import upscale as workflow_upscale
from app.workflow import workflow_defaults


class UpscaleModelsTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.workflow = self.root / "workflow.json"
        agree_to_sdxl(self.root, 9)
        self.template = comfy_models.load_workflow(
            ASSETS / "examples" / "text-to-image-hires.json"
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
        workflow_defaults.set_widget(
            workflow_canvas.hires_node(self.template, 101), "model_name", "native-a.pth"
        )
        self.workflow.write_text(json.dumps(self.template))
        stack.enter_context(
            patch.multiple(
                state,
                DATA=self.root,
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
            patch_comfy_requests(side_effect=self.request)
        )
        stack.enter_context(
            patch.object(
                telegram_api, "_active_transport", FakeTransport(self.requests)
            )
        )
        self.jobs = stack.enter_context(patch.object(Bot, "queue_job"))
        self.groups = {}
        for chat in (-101, -102):
            group = self.groups[chat] = self.load(chat)
            group.initialized = True
            group.rooms = {panels.SETTINGS: {"thread": 17}}
            group.panel_messages[17, "settings"] = (72,)
            group.initialize_generation_settings()
            group.save_rooms()

    def load(self, chat):
        return Bot("https://mock.telegram", chat, None, None, SimpleQueue())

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
        updates.handle_update(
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
        return set(
            workflow_upscale.upscale_names(
                self.groups[chat].generation_workflow(thread)
            )
        )

    def set_models(self):
        self.pick(-101, 17, "um:" + comfy_models.upscaler_id("models/group.pth"))
        self.pick(-101, 40, "um:" + comfy_models.upscaler_id("topic.pth"))
        self.pick(-102, 40, "um:" + comfy_models.upscaler_id("other.pth"))

    def test_admin_lists_group_topic_inheritance_restart_and_cross_scope(self):
        self.pick(-101, 17, "um:" + comfy_models.upscaler_id("other.pth"), owner=10)
        self.pick(-101, 17, "um:" + comfy_models.upscaler_id("other.pth"), sender=15)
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

    def test_direct_and_selected_hires_snapshot_models_before_later_updates(self):
        self.set_models()
        first = self.groups[-101]
        sampling = {"cfg": 8.25, "sampler_name": "heun", "scheduler": "karras"}
        template = comfy_models.load_workflow()
        workflow_defaults.set_widget(
            workflow_defaults.find_node(template, "KSampler"),
            "scheduler",
            sampling["scheduler"],
        )
        state.WORKFLOW.write_text(json.dumps(template))
        first.save_generation_settings(
            direct=True, cfg=sampling["cfg"], sampler_name=sampling["sampler_name"]
        )
        self.update(-101, 40, text="test image")
        direct = self.jobs.call_args.args[2]
        self.assertEqual(workflow_upscale.upscale_names(direct), ("topic.pth",))
        hires_stage = workflow_canvas.hires_node(direct, workflow_canvas.HIRES_SAMPLER)
        self.assertEqual(
            {key: workflow_defaults.get_widget(hires_stage, key) for key in sampling},
            sampling,
        )
        schema = {
            "UpscaleModelLoader": {
                "input": {"required": {"model_name": [self.available]}}
            }
        }
        with catalog_server(self, self.root / "ComfyUI", schema) as calls:
            graph = comfy_process.preview_workflow(first.generation_workflow(41))
        self.assertEqual(calls, [("GET", "/object_info")])
        graph["108"]["inputs"]["switch"] = False
        path = self.root / "selected.png"
        meta = PngImagePlugin.PngInfo()
        meta.add_text("prompt", json.dumps(graph))
        Image.new("RGB", (16, 16)).save(path, pnginfo=meta)
        message = {"message_thread_id": 40, "chat": {"id": -101}, "message_id": 72}
        first.handle_image("hires", message, path, user_id=9)
        selected = self.jobs.call_args.args[2]
        self.assertTrue(selected["108"]["inputs"]["switch"])
        self.assertEqual(workflow_upscale.upscale_names(selected), ("topic.pth",))
        self.pick(-101, 40, "inherit:upscale_model")
        self.assertEqual(workflow_upscale.upscale_names(direct), ("topic.pth",))
        self.assertEqual(workflow_upscale.upscale_names(selected), ("topic.pth",))
        self.assertEqual(self.names(-101, 40), {"models/group.pth"})
        plain = {
            key: node
            for key, node in graph.items()
            if int(key) not in workflow_defaults.HIRES_NODES and key != "201"
        }
        plain["11"]["inputs"]["image"] = ["9", 0]
        plain["6"]["inputs"].update(sampling)
        meta = PngImagePlugin.PngInfo()
        meta.add_text("prompt", json.dumps(plain))
        Image.new("RGB", (16, 16)).save(path, pnginfo=meta)
        first.handle_image("hires", message, path, user_id=9)
        dynamic = self.jobs.call_args.args[2]
        self.assertEqual(dynamic["101"]["inputs"]["model_name"], "models/group.pth")
        self.assertEqual(
            {key: dynamic["105"]["inputs"][key] for key in sampling}, sampling
        )
        self.assertEqual(self.jobs.call_args.args[0]["message_thread_id"], 40)

    def test_runtime_refuses_removed_model_and_reports_load_failure(self):
        self.set_models()
        workflow = self.groups[-101].generation_workflow(40)
        self.available.remove("topic.pth")
        self.available.remove("native-a.pth")  # The host's own model is gone too.
        with (
            patch.object(comfy_process, "ensure_comfy"),
            patch.object(comfy_process, "comfy_queue", return_value=False),
            patch.object(comfy_jobs, "comfy") as cli,
            self.assertRaisesRegex(comfy_api.ComfyError, "host_upscaler_missing"),
        ):
            comfy_jobs.run_workflow(workflow, Mock(tr=lambda key, **values: key))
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
        with self.assertRaisesRegex(comfy_api.ComfyError, "upscale_model_load_failed"):
            comfy_jobs.history_result("job", history)
