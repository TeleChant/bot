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
from workflow_defaults import omit_example_hires

EXAMPLE = Path(bot.__file__).with_name("examples") / "text-to-image-hires.json"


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
                bot,
                WORKFLOW=self.workflow,
                ROOMS_FILE=root / "rooms.json",
                OUTPUT=root,
                TAG_WORKFLOW=root / "no-tagger.json",
            )
        )
        requests = stack.enter_context(
            patch.object(bot, "request_json", side_effect=self.request)
        )
        stack.enter_context(
            patch.object(telegram_api, "_active_transport", FakeTransport(requests))
        )
        self.group = bot.Bot("api", -101, None, None, SimpleQueue())
        self.group.initialized = True
        self.group.rooms = {bot.SETTINGS: {"thread": 17}}
        self.group.initialize_generation_settings()
        self.group.save_generation_settings(
            ckpt_name="group.safetensors", upscale_model="group.pth"
        )

    def host(self, checkpoint, upscaler):
        workflow = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        loader = bot.find_node(workflow, "CheckpointLoaderSimple")
        bot.set_widget(loader, "ckpt_name", checkpoint)
        bot.set_widget(bot.hires_node(workflow, 101), "model_name", upscaler)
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
        return bot.Progress("api", {"chat_id": -101}, "queued", self.group.tr)

    def models(self, workflow):
        loader = bot.find_node(workflow, "CheckpointLoaderSimple")
        return bot.get_widget(loader, "ckpt_name"), bot.upscale_names(workflow)

    def run_job(self, workflow):
        """Run a job up to the point where the CLI would start."""
        started = Mock(side_effect=bot.Cancelled)
        with (
            patch.object(bot, "ensure_comfy"),
            patch.object(bot, "comfy_queue", return_value=False),
            patch.object(bot.tempfile, "TemporaryDirectory", started),
        ):
            progress = self.progress()
            reply = {"chat_id": -101, "reply_parameters": {"message_id": 1}}
            self.group.finish(
                lambda: bot.run_workflow(workflow, progress), reply, progress
            )
        return started.called

    def test_available_models_are_used_without_a_note(self):
        workflow = self.group.generation_workflow(33)
        self.assertTrue(self.run_job(workflow))
        self.assertEqual(self.models(workflow), ("group.safetensors", ("group.pth",)))
        self.assertNotIn("host", "".join(self.texts))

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
                loader = bot.find_node(workflow, "CheckpointLoaderSimple")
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

    def test_an_unknown_list_changes_nothing(self):
        self.checkpoints = self.upscalers = None
        workflow = self.group.generation_workflow(33)
        self.assertTrue(self.run_job(workflow))
        self.assertEqual(self.models(workflow), ("group.safetensors", ("group.pth",)))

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

    def test_a_model_chosen_while_tuning_is_not_replaced(self):
        workflow = self.group.generation_workflow(33)
        workflow["extra"] = {bot.TUNE_RESULT: True}
        self.checkpoints = ["host.safetensors"]
        self.assertFalse(self.run_job(workflow))
        expected = self.group.tr("source_model_missing", model="group.safetensors")
        self.assertEqual(self.texts[-1], f"❌ {expected}")
        self.assertEqual(self.models(workflow)[0], "group.safetensors")

    def test_an_images_missing_upscaler_is_not_replaced(self):
        """Rerolls use the upscaler from the settings, so the text points there."""
        graph = {
            "4": node("CheckpointLoaderSimple", ckpt_name="group.safetensors"),
            "8": node("VAEDecode", samples=["4", 0], vae=["4", 2]),
            "101": node("UpscaleModelLoader", model_name="gone.pth"),
            "102": node(
                "ImageUpscaleWithModel", upscale_model=["101", 0], image=["8", 0]
            ),
            "12": node("SaveImage", images=["102", 0]),
        }
        before = json.dumps(graph)
        self.assertFalse(self.run_job(graph))
        expected = self.group.tr("upscale_model_missing")
        self.assertEqual(self.texts[-1], f"❌ {expected}")
        self.assertEqual(json.dumps(graph), before)

    def test_a_replaced_upscaler_is_mentioned_even_if_it_is_switched_off(self):
        self.group.save_generation_settings(direct=False)
        self.upscalers = ["host.pth"]
        workflow = self.group.generation_workflow(33)
        self.assertTrue(self.run_job(workflow))
        note = self.group.tr("upscaler_replaced", old="group.pth", new="host.pth")
        self.assertIn(note, self.texts[-1])
        self.assertEqual(self.models(workflow)[1], ("host.pth",))

    def test_checking_the_finished_image_keeps_the_note(self):
        """The output filter runs a second job with the same progress message."""
        self.checkpoints = ["host.safetensors"]
        progress = self.progress()
        tagging = {"1": node("LoadImage", image="a.png")}
        for workflow in (self.group.generation_workflow(33), tagging):
            with (
                patch.object(bot, "ensure_comfy"),
                patch.object(bot, "comfy_queue", return_value=False),
                patch.object(bot.tempfile, "TemporaryDirectory", side_effect=OSError),
                self.assertRaises(OSError),
            ):
                bot.run_workflow(workflow, progress)
        progress.show("done", final=True)
        note = self.group.tr(
            "model_replaced", old="group.safetensors", new="host.safetensors"
        )
        self.assertEqual(self.texts[-1], f"{note}\n\ndone")

    def test_a_cancel_while_the_text_changes_stops_the_job(self):
        progress = self.progress()
        show = progress.show

        def cancel(text, **options):
            show(text, **options)
            progress.cancelled = True

        progress.show = cancel
        with (
            patch.object(bot, "ensure_comfy"),
            patch.object(bot, "comfy_queue", return_value=False),
            patch.object(bot, "comfy") as cli,
            self.assertRaises(bot.Cancelled),
        ):
            bot.run_workflow(self.group.generation_workflow(33), progress)
        cli.assert_not_called()

    def test_a_reroll_asks_for_a_choice_if_the_workflow_has_several_upscalers(self):
        self.group.generation_settings.pop("upscale_model")
        path = self.image("own.pth")
        workflow = json.loads(self.workflow.read_text())
        # Two models, and neither belongs to the node of the image.
        first = bot.hires_node(workflow, 101)
        second = json.loads(json.dumps(first))
        first["id"], second["id"] = 301, 302
        bot.set_widget(second, "model_name", "second.pth")
        workflow["nodes"].append(second)
        links = [link for link in workflow["links"] if link[1] == 101]
        for link, source in zip(links, (301, 302)):
            link[1] = source
        self.workflow.write_text(json.dumps(workflow))
        self.assertEqual(len(bot.upscale_names(workflow)), 2)
        message = {"message_thread_id": 33, "chat": {"id": -101}, "message_id": 7}
        for action in ("again", "again4", "hires"):
            with (
                self.subTest(action=action),
                patch.object(bot.Bot, "queue_job") as queue,
            ):
                self.texts.clear()
                self.group.handle_image(action, message, path)
                queue.assert_not_called()
                if action != "hires":  # This image has no switch to redraw with.
                    self.assertEqual(
                        self.texts, [self.group.tr("upscale_model_choose")]
                    )

    def test_a_placeholder_is_never_used_as_the_upscaler(self):
        workflow = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        omit_example_hires(workflow)
        workflow["extra"][bot.HIRES_UPSCALER] = bot.UPSCALER_PLACEHOLDER
        self.assertIsNone(bot.dynamic_upscaler(workflow))

    def test_one_answer_decides_both_replacing_and_refusing(self):
        """A second lookup could answer differently."""
        workflow = self.group.generation_workflow(33)

        def fail_once(kind):
            if self.lookups.count(kind) == 1:
                raise OSError("busy")

        self.on_lookup = fail_once
        self.upscalers = ["host.pth"]
        self.assertTrue(self.run_job(workflow))
        self.assertEqual(
            sorted(self.lookups), ["CheckpointLoaderSimple", "UpscaleModelLoader"]
        )

    def test_cancelling_during_the_lookup_comes_before_a_missing_model(self):
        self.checkpoints = []
        progress = self.progress()

        def cancel(_kind):
            progress.cancelled = True

        self.on_lookup = cancel
        with (
            patch.object(bot, "ensure_comfy"),
            patch.object(bot, "comfy_queue", return_value=False),
            self.assertRaises(bot.Cancelled),
        ):
            bot.run_workflow(self.group.generation_workflow(33), progress)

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
                patch.object(bot, "ensure_comfy"),
                patch.object(bot, "comfy_queue", return_value=False),
                patch.object(bot, "watch_history"),
                patch.object(bot, "post_comfy"),
                patch.object(bot, "comfy", comfy),
                patch.object(bot, "request_json", request),
                self.assertLogs(level="ERROR"),
                self.assertRaisesRegex(bot.ComfyError, expected),
            ):
                bot.run_workflow(workflow, progress)

    def test_long_names_leave_room_for_the_status(self):
        name = "a" * 3000 + ".safetensors"
        self.group.save_generation_settings(ckpt_name=name, upscale_model="b" * 3000)
        self.group.save_generation_settings(direct=True)
        self.assertTrue(self.run_job(self.group.generation_workflow(33)))
        self.assertLess(max(map(len, self.texts)), 2000)
        self.assertIn(self.group.tr("cancelled"), self.texts[-1])
        self.checkpoints = []
        self.assertFalse(self.run_job(self.group.generation_workflow(33)))
        self.assertLess(len(self.texts[-1]), 2000)

    def test_tagging_does_not_ask_for_models(self):
        graph = {
            "1": node("LoadImage", image="a.png"),
            "2": node("WDTagger", image=["1", 0], threshold=0.3),
            "3": node("PreviewAny", source=["2", 0]),
        }
        self.assertTrue(self.run_job(graph))
        self.assertEqual(self.lookups, [])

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
        path = bot.OUTPUT / "image.png"
        meta = PngImagePlugin.PngInfo()
        meta.add_text("prompt", json.dumps(graph))
        Image.new("RGB", (8, 8)).save(path, pnginfo=meta)
        return path

    def reroll(self, path):
        message = {"message_thread_id": 33, "chat": {"id": -101}, "message_id": 7}
        with patch.object(bot.Bot, "queue_job") as queue:
            self.group.handle_image("again", message, path)
        return queue.call_args.args[2]

    def test_a_reroll_uses_the_upscaler_of_the_current_settings(self):
        path = self.image("gone.pth")
        for setting, topic, expected in (
            ("group.pth", None, "group.pth"),
            ("group.pth", "topic.pth", "topic.pth"),
            (None, None, "host.pth"),  # Both inherit, so the workflow decides.
        ):
            with self.subTest(setting=setting, topic=topic):
                self.group.generation_settings.pop("upscale_model", None)
                if setting:
                    self.group.save_generation_settings(upscale_model=setting)
                self.group.save_topic_settings(
                    33, {"upscale_model": topic} if topic else {}
                )
                self.upscalers = ["host.pth", "group.pth", "topic.pth"]
                graph = self.reroll(path)
                self.assertEqual(bot.upscale_names(graph), (expected,))
                self.assertTrue(self.run_job(graph))
                # If the current one is missing, the text points to the settings.
                self.upscalers = ["other.pth"]
                self.assertFalse(self.run_job(self.reroll(path)))
                text = self.group.tr("upscale_model_missing")
                self.assertEqual(self.texts[-1], f"❌ {text}")

    def test_a_reroll_keeps_its_upscaler_if_the_workflow_cannot_tell(self):
        self.group.generation_settings.pop("upscale_model")
        path = self.image("own.pth")
        self.workflow.write_text("{")
        self.assertEqual(bot.upscale_names(self.reroll(path)), ("own.pth",))

    def test_other_workflows_are_left_alone(self):
        self.checkpoints = []
        for nodes in ([], [{"id": 1, "type": "WDTagger", "inputs": []}]):
            workflow = {"nodes": nodes, "links": []}
            self.assertTrue(self.run_job(workflow))
            self.assertEqual(workflow["nodes"], nodes)


if __name__ == "__main__":
    unittest.main()
