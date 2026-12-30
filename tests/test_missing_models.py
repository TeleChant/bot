import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

from PIL import Image, PngImagePlugin

from tests.fake_telegram import FakeTransport
from tests.patches import patch_comfy_requests, patch_users
from app import main as bot
from app.chat import panels
from app.chat import progress as chat_progress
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
from app.workflow.workflow_defaults import omit_example_hires

EXAMPLE = ASSETS / "examples" / "text-to-image-hires.json"


def node(kind, **inputs):
    return {"class_type": kind, "inputs": inputs}


class MissingModelsTest(unittest.TestCase):
    """The group chose models that ComfyUI may no longer have."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.workflow = root / "workflow.json"
        self.host("host.safetensors", "host.pth")
        self.checkpoints = ["host.safetensors", "group.safetensors"]
        self.upscalers = ["host.pth", "group.pth"]
        self.lookups = []
        self.on_lookup = lambda kind: None
        self.texts = []
        stack.enter_context(
            patch.multiple(
                state,
                WORKFLOW=self.workflow,
                ROOMS_FILE=root / "rooms.json",
                OUTPUT=root,
                TAG_WORKFLOW=root / "no-tagger.json",
            )
        )
        requests = stack.enter_context(patch_comfy_requests(side_effect=self.request))
        stack.enter_context(
            patch.object(telegram_api, "_active_transport", FakeTransport(requests))
        )
        self.group = bot.Bot("api", -101, None, None, SimpleQueue())
        self.group.initialized = True
        self.group.rooms = {panels.SETTINGS: {"thread": 17}}
        self.group.initialize_generation_settings()
        self.group.save_generation_settings(
            ckpt_name="group.safetensors", upscale_model="group.pth"
        )

    def host(self, checkpoint, upscaler):
        workflow = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        loader = workflow_defaults.find_node(workflow, "CheckpointLoaderSimple")
        workflow_defaults.set_widget(loader, "ckpt_name", checkpoint)
        workflow_defaults.set_widget(
            workflow_canvas.hires_node(workflow, 101), "model_name", upscaler
        )
        self.workflow.write_text(json.dumps(workflow), encoding="utf-8")

    def request(self, url, fields=None, **kwargs):
        for kind, name, names in (
            ("CheckpointLoaderSimple", "ckpt_name", self.checkpoints),
            ("UpscaleModelLoader", "model_name", self.upscalers),
        ):
            if url.endswith(f"/{kind}"):
                self.lookups.append(kind)
                self.on_lookup(kind)
                if names is None:
                    raise OSError("ComfyUI is busy")
                return {kind: {"input": {"required": {name: [names]}}}}
        if fields and "text" in fields:
            self.texts.append(fields["text"])
        return {"result": {"message_id": 5}}

    def progress(self):
        return chat_progress.Progress("api", {"chat_id": -101}, "queued", self.group.tr)

    def models(self, workflow):
        loader = workflow_defaults.find_node(workflow, "CheckpointLoaderSimple")
        return workflow_defaults.get_widget(
            loader, "ckpt_name"
        ), workflow_upscale.upscale_names(workflow)

    def run_job(self, workflow):
        """Run a job up to the point where the CLI would start."""
        started = Mock(side_effect=comfy_jobs.Cancelled)
        with (
            patch.object(comfy_process, "ensure_comfy"),
            patch.object(comfy_process, "comfy_queue", return_value=False),
            patch.object(tempfile, "TemporaryDirectory", started),
        ):
            progress = self.progress()
            reply = {"chat_id": -101, "reply_parameters": {"message_id": 1}}
            self.group.finish(
                lambda: comfy_jobs.run_workflow(workflow, progress), reply, progress
            )
        return started.called

    def test_missing_models_are_replaced_for_one_job(self):
        self.group.save_generation_settings(direct=True)
        saved = json.dumps(self.group.generation_settings)
        for gone, expected in (
            (("group.safetensors",), ("host.safetensors", ("group.pth",))),
            (("group.pth",), ("group.safetensors", ("host.pth",))),
            (
                ("group.safetensors", "group.pth"),
                ("host.safetensors", ("host.pth",)),
            ),
        ):
            with self.subTest(gone=gone):
                self.checkpoints = [
                    n
                    for n in ("host.safetensors", "group.safetensors")
                    if n not in gone
                ]
                self.upscalers = [n for n in ("host.pth", "group.pth") if n not in gone]
                self.texts.clear()
                workflow = self.group.generation_workflow(33)
                self.assertTrue(self.run_job(workflow))
                self.assertEqual(self.models(workflow), expected)
                loader = workflow_defaults.find_node(workflow, "CheckpointLoaderSimple")
                named = loader["widgets_values_named"]["ckpt_name"]
                self.assertEqual(named, expected[0])
                # Every later text of this job still tells which model is used.
                for text in self.texts[1:]:
                    for name in gone:
                        self.assertIn(name, text)
                        self.assertIn(name.replace("group", "host"), text)
        self.assertEqual(json.dumps(self.group.generation_settings), saved)
        # A model that comes back is used again.
        self.checkpoints, self.upscalers = ["group.safetensors"], ["group.pth"]
        workflow = self.group.generation_workflow(33)
        self.assertTrue(self.run_job(workflow))
        self.assertEqual(self.models(workflow)[0], "group.safetensors")

    def test_a_job_stops_if_the_host_has_no_usable_model(self):
        self.checkpoints = ["something-else.safetensors"]
        self.assertFalse(self.run_job(self.group.generation_workflow(33)))
        expected = self.group.tr("host_model_missing", model="group.safetensors")
        self.assertEqual(self.texts[-1], f"❌ {expected}")

        # The host's own upscaler can be missing as well.
        self.checkpoints, self.upscalers = ["group.safetensors"], ["other.pth"]
        self.assertFalse(self.run_job(self.group.generation_workflow(33)))
        expected = self.group.tr("host_upscaler_missing", model="group.pth")
        self.assertEqual(self.texts[-1], f"❌ {expected}")

        # So does a workflow that cannot be read any more.
        workflow = self.group.generation_workflow(33)
        self.checkpoints = []
        self.workflow.write_text("{")
        self.assertFalse(self.run_job(workflow))
        self.assertIn("group.safetensors", self.texts[-1])

    def test_images_keep_their_model_or_say_that_it_is_missing(self):
        graph = {
            "4": node("CheckpointLoaderSimple", ckpt_name="gone.safetensors"),
            "6": node("KSampler", model=["4", 0]),
            "8": node("VAEDecode", samples=["6", 0], vae=["4", 2]),
            "12": node("SaveImage", images=["8", 0]),
            "20": node("CheckpointLoaderSimple", ckpt_name="unused.safetensors"),
        }
        before = json.dumps(graph)
        self.assertFalse(self.run_job(graph))
        expected = self.group.tr("source_model_missing", model="gone.safetensors")
        self.assertEqual(self.texts[-1], f"❌ {expected}")
        self.assertEqual(json.dumps(graph), before)
        # A loader that no image uses does not matter.
        self.checkpoints = ["gone.safetensors"]
        self.assertTrue(self.run_job(graph))

    def test_a_failed_upscaler_is_named_as_the_reason(self):
        """The CLI only says that the job failed. ComfyUI's history says why."""
        error = {"node_type": "UpscaleModelLoader", "exception_type": "ValueError"}
        history = {
            "job": {
                "status": {
                    "status_str": "error",
                    "messages": [["execution_error", error]],
                }
            }
        }
        for upscaler, expected in (
            ("group.pth", "upscale_model_load_failed"),
            (None, "generation_failed"),
        ):
            workflow = self.group.generation_workflow(33)
            if upscaler is None:
                omit_example_hires(workflow)
            progress = self.progress()

            def comfy(*_, progress, **__):
                progress.prompt_id = "job"
                return {"ok": False, "error": {"code": "failed"}}

            def request(url, *args, **kwargs):
                if "/history/" in url:
                    return history
                return self.request(url, *args, **kwargs)

            with (
                self.subTest(upscaler=upscaler),
                patch.object(comfy_process, "ensure_comfy"),
                patch.object(comfy_process, "comfy_queue", return_value=False),
                patch.object(comfy_jobs, "watch_history"),
                patch.object(comfy_jobs, "post_comfy"),
                patch.object(comfy_jobs, "comfy", comfy),
                patch_users((comfy_jobs, comfy_models), "request_json", request),
                self.assertLogs(level="ERROR"),
                self.assertRaisesRegex(comfy_api.ComfyError, expected),
            ):
                comfy_jobs.run_workflow(workflow, progress)

    def image(self, upscaler, checkpoint="host.safetensors"):
        """Save a real image that was made with these models."""
        graph = {
            "4": node("CheckpointLoaderSimple", ckpt_name=checkpoint),
            "5": node("CLIPTextEncode", text="cat", clip=["4", 1]),
            "7": node("CLIPTextEncode", text="dog", clip=["4", 1]),
            "6": node(
                "KSampler",
                model=["4", 0],
                positive=["5", 0],
                negative=["7", 0],
                latent_image=["10", 0],
                seed=1,
            ),
            "8": node("VAEDecode", samples=["6", 0], vae=["4", 2]),
            "10": node("EmptyLatentImage", width=64, height=64, batch_size=1),
            "101": node("UpscaleModelLoader", model_name=upscaler),
            "102": node(
                "ImageUpscaleWithModel", upscale_model=["101", 0], image=["8", 0]
            ),
            "12": node("SaveImage", images=["102", 0], filename_prefix="x"),
        }
        path = state.OUTPUT / "image.png"
        meta = PngImagePlugin.PngInfo()
        meta.add_text("prompt", json.dumps(graph))
        Image.new("RGB", (8, 8)).save(path, pnginfo=meta)
        return path


if __name__ == "__main__":
    unittest.main()
