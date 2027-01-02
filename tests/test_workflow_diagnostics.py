import json
import tempfile
import unittest
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

from app.chat import updates
from app.chat.bot import Bot, jobs, messages
from app.comfy import state
from app.comfy.api import ComfyError
from app.translations import CATALOGS
from app.workflow.settings import workflow_works
from app.workflow.workflow_defaults import find_node, omit_example_hires
from tests.bot_files import agree_to_sdxl
from tests.workflows import EXAMPLES, filled_example


class TelegramWorkflowDiagnosticsTest(unittest.TestCase):
    chat_id = -101

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = filled_example(root)
        agree_to_sdxl(root, 9)
        self.canvas = json.loads(self.path.read_text(encoding="utf-8"))
        stack.enter_context(
            patch.multiple(
                state,
                DATA=root,
                WORKFLOW=self.path,
                ROOMS_FILE=root / "rooms.json",
                TAG_WORKFLOW=EXAMPLES / "image-to-text.json",
            )
        )
        self.group = Bot(
            "https://telegram.invalid/bot", self.chat_id, None, None, SimpleQueue()
        )
        self.group.initialized = True
        self.group.generation_settings = {
            "ckpt_name": "synthetic.safetensors",
            "steps": 20,
        }
        self.send = stack.enter_context(patch.object(messages, "telegram_request"))
        self.queue = stack.enter_context(patch.object(self.group, "queue_job"))

    def write(self, workflow):
        self.path.write_text(json.dumps(workflow), encoding="utf-8")

    def update(self, **event):
        updates.handle_update(
            event, {self.chat_id: self.group}, None, self.group.api, "Bot", 99
        )

    def message(self, **fields):
        return {
            "chat": {"id": self.chat_id, "type": "supergroup", "is_forum": True},
            "message_id": 30,
            "message_thread_id": 42,
            "from": {"id": 9},
            **fields,
        }

    def prompt(self):
        self.update(message=self.message(text="synthetic prompt"))

    def failure_reply(self):
        self.send.assert_called_once()
        _, method, fields = self.send.call_args.args
        self.assertEqual(method, "sendMessage")
        self.assertEqual(fields["message_thread_id"], 42)
        self.assertEqual(fields["reply_parameters"], {"message_id": 30})
        self.assertNotIn("parse_mode", fields)
        self.queue.assert_not_called()
        return fields["text"]

    def test_one_localized_reply_lists_all_confirmed_problems(self):
        workflow = self.canvas
        sampler = find_node(workflow, "KSampler")
        other_sampler = {**deepcopy(sampler), "id": 60}
        for index, slot in enumerate(other_sampler["inputs"]):
            if slot["link"] is not None and slot["name"] != "negative":
                edge = next(
                    link for link in workflow["links"] if link[0] == slot["link"]
                )
                slot["link"] = 1000 + index
                workflow["links"].append([slot["link"], *edge[1:3], 60, index, edge[5]])
        next(slot for slot in other_sampler["inputs"] if slot["name"] == "negative")[
            "link"
        ] = None
        workflow["nodes"].append(other_sampler)
        find_node(workflow, "CheckpointLoaderSimple").update(
            type="UNETLoader", widgets_values=["/synthetic/model.safetensors"]
        )
        workflow["nodes"].append({"id": 40, "type": "DualCLIPLoader"})
        workflow["nodes"].append(
            {
                "id": 43,
                "type": "UnetLoaderGGUF",
                "title": "/synthetic/gguf/title",
                "widgets_values": ["/synthetic/model.gguf"],
            }
        )
        nodes = {node["id"]: node for node in workflow["nodes"]}
        nodes[5].update(type="FluxGuidance", title="/synthetic/host/title")
        nodes[7].update(type="/synthetic/untrusted-class")
        self.write(workflow)

        for language in CATALOGS:
            with self.subTest(language=language):
                self.group.language = language
                self.send.reset_mock()
                self.prompt()
                reply = self.failure_reply()
                tr = self.group.tr
                for line in (
                    tr(
                        "workflow_structure_multiple",
                        kind="KSampler",
                        nodes="KSampler #6, KSampler #60",
                    ),
                    tr(
                        "workflow_structure_alternative",
                        kind="CheckpointLoaderSimple",
                        nodes="UNETLoader #4, DualCLIPLoader #40, #43",
                    ),
                    tr(
                        "workflow_structure_conditioning",
                        side="positive",
                        nodes=", ".join(
                            f"KSampler #{key} ← FluxGuidance #5" for key in (6, 60, 105)
                        ),
                    ),
                    tr(
                        "workflow_structure_conditioning",
                        side="negative",
                        nodes="KSampler #6 ← #7, KSampler #105 ← #7",
                    ),
                    tr(
                        "workflow_structure_unlinked",
                        side="negative",
                        nodes="KSampler #60",
                    ),
                    tr("workflow_structure_flux", nodes="FluxGuidance #5"),
                    tr("workflow_structure_help"),
                ):
                    self.assertIn(line, reply)
                self.assertNotIn("/synthetic", reply)
                self.assertNotIn("UnetLoaderGGUF", reply)
                self.assertNotIn("synthetic prompt", reply)

    def test_broken_prompt_topology_uses_generic_failure(self):
        for problem in (
            "missing inputs",
            "missing slot",
            "missing link",
            "unknown link",
            "invalid link type",
            "missing source",
        ):
            for mixed in (False, True):
                with self.subTest(problem=problem, mixed=mixed):
                    workflow = deepcopy(self.canvas)
                    sampler = find_node(workflow, "KSampler")
                    slots = sampler["inputs"]
                    negative = next(
                        slot for slot in slots if slot["name"] == "negative"
                    )
                    edge = next(
                        link
                        for link in workflow["links"]
                        if link[0] == negative["link"]
                    )
                    if problem == "missing inputs":
                        del sampler["inputs"]
                    elif problem == "missing slot":
                        slots.remove(negative)
                    elif problem == "missing link":
                        del negative["link"]
                    elif problem == "unknown link":
                        negative["link"] = 9999
                    elif problem == "invalid link type":
                        negative["link"] = str(negative["link"])
                    elif problem == "missing source":
                        edge[1] = 9999
                    if mixed:
                        find_node(workflow, "CheckpointLoaderSimple")[
                            "type"
                        ] = "UNETLoader"
                        next(slot for slot in slots if slot["name"] == "positive")[
                            "link"
                        ] = None
                    self.write(workflow)
                    self.send.reset_mock()
                    self.prompt()
                    self.assertEqual(
                        self.failure_reply(), self.group.tr("workflow_failed")
                    )

    def test_stale_prompt_destination_can_queue(self):
        for field, index in (("node", 3), ("slot", 4)):
            with self.subTest(field=field):
                workflow = deepcopy(self.canvas)
                sampler = find_node(workflow, "KSampler")
                positive, negative = (
                    next(slot for slot in sampler["inputs"] if slot["name"] == side)
                    for side in ("positive", "negative")
                )
                edge = next(
                    link for link in workflow["links"] if link[0] == negative["link"]
                )
                edge[index] = 9999
                self.write(workflow)
                self.assertTrue(workflow_works(workflow))
                self.prompt()
                self.queue.assert_called_once()
                self.send.assert_not_called()
                self.queue.reset_mock()

                positive["link"] = None
                self.write(workflow)
                self.prompt()
                self.assertEqual(self.failure_reply(), self.group.tr("workflow_failed"))
                self.send.reset_mock()

    def test_image_scale_diagnostic_follows_effective_size_settings(self):
        omit_example_hires(self.canvas)
        self.canvas["nodes"].remove(find_node(self.canvas, "ImageScale"))
        self.canvas["links"] = [
            link for link in self.canvas["links"] if link[1] != 11 and link[3] != 11
        ] + [[11, 8, 0, 9, 0, "IMAGE"]]
        find_node(self.canvas, "VAEDecode")["outputs"][0]["links"] = [11]
        self.write(self.canvas)
        self.prompt()
        self.queue.assert_called_once()
        self.send.assert_not_called()
        self.queue.reset_mock()

        img2img = deepcopy(self.canvas)
        img2img["nodes"].remove(find_node(img2img, "EmptyLatentImage"))
        img2img["nodes"].extend(
            [
                {
                    "id": 10,
                    "type": "VAEEncode",
                    "inputs": [
                        {"name": "pixels", "link": 30},
                        {"name": "vae", "link": 31},
                    ],
                    "outputs": [{"name": "LATENT", "type": "LATENT", "links": [9]}],
                },
                {
                    "id": 50,
                    "type": "LoadImage",
                    "widgets_values": ["synthetic.png"],
                    "outputs": [{"name": "IMAGE", "type": "IMAGE", "links": [30]}],
                },
            ]
        )
        img2img["links"].extend([[30, 50, 0, 10, 0, "IMAGE"], [31, 4, 2, 10, 1, "VAE"]])
        find_node(img2img, "CheckpointLoaderSimple")["outputs"][2]["links"].append(31)
        self.write(img2img)
        self.prompt()
        self.queue.assert_called_once()
        self.send.assert_not_called()
        self.queue.reset_mock()

        sampler = find_node(self.canvas, "KSampler")
        next(slot for slot in sampler["inputs"] if slot["name"] == "positive")[
            "link"
        ] = None
        self.write(self.canvas)
        for group, topic in (
            ({}, {}),
            ({"size": [512, 512, 768, 768]}, {}),
            ({}, {"resolution": [768, 1024]}),
            ({}, {"scale": 2}),
        ):
            with self.subTest(group=group, topic=topic):
                self.send.reset_mock()
                self.group.generation_settings.pop("size", None)
                self.group.generation_settings.update(group)
                self.group.topic_settings["42"] = {"values": topic}
                self.prompt()
                reply = self.failure_reply()
                self.assertIn(
                    self.group.tr(
                        "workflow_structure_unlinked",
                        side="positive",
                        nodes="KSampler #6",
                    ),
                    reply,
                )
                self.assertEqual(
                    self.group.tr("workflow_structure_missing", kind="ImageScale")
                    in reply,
                    bool(group or topic),
                )

    def test_sd3_and_nonstructural_failures(self):
        find_node(self.canvas, "EmptyLatentImage")["type"] = "EmptySD3LatentImage"
        self.canvas["nodes"].append({"id": 41, "type": "ModelSamplingSD3"})
        self.group.generation_settings["batch_size"] = 1
        self.write(self.canvas)
        self.prompt()
        reply = self.failure_reply()
        self.assertIn("SD3 workflows", reply)
        self.assertIn("EmptySD3LatentImage #10", reply)
        self.assertIn("ModelSamplingSD3 #41", reply)
        self.assertNotIn("Flux workflows", reply)

        self.path.unlink()
        for problem in ("missing", "broken JSON", "bad settings"):
            with self.subTest(problem=problem):
                self.send.reset_mock()
                if problem == "broken JSON":
                    self.path.write_text("{", encoding="utf-8")
                elif problem == "bad settings":
                    self.write(
                        json.loads(
                            (EXAMPLES / "text-to-image-hires.json").read_text(
                                encoding="utf-8"
                            )
                        )
                    )
                    self.group.generation_settings["size"] = [1, 2]
                self.prompt()
                self.assertEqual(self.failure_reply(), self.group.tr("workflow_failed"))

        self.group.generation_settings.pop("size")
        self.send.reset_mock()
        self.prompt()
        self.queue.assert_called_once()
        reply, job, workflow = self.queue.call_args.args
        for error, key in (
            (ComfyError("launch_timeout"), "launch_timeout"),
            (ConnectionError("/synthetic/connection"), "job_failed"),
        ):
            with self.subTest(runtime=key):
                progress = Mock()
                with (
                    patch.object(jobs, "start_comfy", side_effect=error),
                    patch.object(jobs, "status"),
                ):
                    job(reply, workflow, progress)
                text = self.group.tr(key)
                progress.show.assert_called_once_with(
                    f"❌ {text}" if isinstance(error, ComfyError) else text, final=True
                )
                self.send.assert_not_called()

    def test_builtin_and_single_sampler_custom_can_queue(self):
        basic = deepcopy(self.canvas)
        omit_example_hires(basic)
        custom = deepcopy(basic)
        custom["nodes"].append({"id": 42, "type": "UNETLoader"})
        for name, workflow in (
            ("basic", basic),
            ("hires", self.canvas),
            ("custom", custom),
        ):
            with self.subTest(workflow=name):
                self.queue.reset_mock()
                self.group.generation_settings["direct"] = name == "hires"
                self.write(workflow)
                self.prompt()
                self.send.assert_not_called()
                self.queue.assert_called_once()
                queued = self.queue.call_args.args[2]
                self.assertEqual(
                    [
                        node["id"]
                        for node in queued["nodes"]
                        if node["type"] == "KSampler"
                    ],
                    [6, 105] if name == "hires" else [6],
                )

    def test_image_actions_use_their_own_workflows(self):
        self.path.write_text("{", encoding="utf-8")
        self.group.default_negative = "synthetic negative"
        graph = {
            "5": {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": "synthetic prompt"},
            },
            "7": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
            **{
                key: {
                    "class_type": "KSampler",
                    "inputs": {"positive": ["5", 0], "negative": ["7", 0]},
                }
                for key in ("6", "60")
            },
        }
        with (
            patch.object(self.group, "image_file", return_value=self.path),
            patch.object(jobs, "load_graph_with_base", return_value=(graph, {}, False)),
        ):
            self.update(
                callback_query={
                    "id": "again",
                    "from": {"id": 9},
                    "data": "again:synthetic",
                    "message": self.message(
                        reply_markup={
                            "inline_keyboard": [[{"callback_data": "again:synthetic"}]]
                        }
                    ),
                }
            )
        self.queue.assert_called_once()
        self.assertIn("seed", self.queue.call_args.args[2]["60"]["inputs"])
        self.assertEqual(
            [call.args[1] for call in self.send.call_args_list], ["answerCallbackQuery"]
        )
        self.queue.reset_mock()
        self.send.reset_mock()

        self.update(message=self.message(photo=[{"file_id": "synthetic"}]))
        self.queue.assert_called_once()
        self.assertEqual(self.queue.call_args.args[1], self.group.describe_and_reply)
        self.send.assert_not_called()

        with patch.object(self.group.tuning, "open") as tune:
            self.update(message=self.message(text="/tune"))
            tune.assert_called_once()
        self.send.assert_not_called()
