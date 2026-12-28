import json
import os
import tempfile
import unittest
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

import bot
import comfy_launch
import setup_host
from tests.workflows import EXAMPLES, filled_example
from upgrade import REMOVED, upgrade_settings
from workflow_defaults import (
    CHECKPOINT_PLACEHOLDER,
    HIRES_UPSCALER,
    UPSCALER_PLACEHOLDER,
    fill_models,
    omit_example_hires,
)


class UpgradeTest(unittest.TestCase):
    """Settings from a version that kept them in the environment."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "TeleComfy"
        self.root.mkdir()
        self.workflow = self.root / "workflow.local.json"
        self.tagger = self.root / "tagger.local.json"
        self.example = json.loads((EXAMPLES / "text-to-image-hires.json").read_bytes())

    def models(self):
        workflow = bot.load_workflow(self.workflow)
        loader = bot.find_node(workflow, "CheckpointLoaderSimple")
        named = {
            value
            for node in workflow["nodes"]
            if node["type"] in ("CheckpointLoaderSimple", "UpscaleModelLoader")
            for value in node["widgets_values_named"].values()
        }
        upscalers = bot.upscale_names(workflow)
        checkpoint = bot.get_widget(loader, "ckpt_name")
        self.assertEqual(named, {checkpoint, *upscalers})
        return checkpoint, *upscalers

    def test_files_named_by_old_settings_are_copied_once(self):
        old = self.root.parent / "mine.json"
        old_tagger = self.root.parent / "tagger.json"
        fill_models(self.example, checkpoint="a.safetensors", upscaler="a.pth")
        old.write_text(json.dumps(self.example))
        old_tagger.write_bytes((EXAMPLES / "image-to-text.json").read_bytes())
        before = old.read_bytes(), old_tagger.read_bytes()
        values = {"COMFY_WORKFLOW": str(old), "COMFY_TAG_WORKFLOW": str(old_tagger)}
        messages = " ".join(upgrade_settings(self.root, values))
        self.assertIn("COMFY_WORKFLOW, COMFY_TAG_WORKFLOW", messages)
        self.assertNotIn(str(self.root.parent), messages)
        self.assertEqual(bot.load_workflow(self.workflow), self.example)
        self.assertEqual(
            bot.load_workflow(self.tagger), json.loads(old_tagger.read_bytes())
        )
        self.assertEqual((old.read_bytes(), old_tagger.read_bytes()), before)

        # Later edits stay, and the message says which file is used.
        self.workflow.write_text(json.dumps({**self.example, "version": 9}))
        edited = self.workflow.read_bytes()
        messages = " ".join(upgrade_settings(self.root, values))
        self.assertEqual(self.workflow.read_bytes(), edited)
        self.assertIn("uses workflow.local.json instead", messages)

    def test_files_that_cannot_be_used_are_reported_and_not_copied(self):
        broken = self.root.parent / "broken.json"
        for text in ("{", "[]", "{}", '{"nodes": 3}', None):
            with self.subTest(text=text):
                broken.unlink(missing_ok=True)
                if text is not None:
                    broken.write_text(text)
                messages = upgrade_settings(self.root, {"COMFY_WORKFLOW": str(broken)})
                self.assertIn("Could not copy", messages[1])
                self.assertFalse(self.workflow.exists())

    def test_recorded_models_are_written_into_the_workflow(self):
        for current, values, expected in (
            (
                (CHECKPOINT_PLACEHOLDER, UPSCALER_PLACEHOLDER),
                {
                    "COMFY_SETUP_CHECKPOINT": "setup.safetensors",
                    "COMFY_SETUP_UPSCALER": "setup.pth",
                },
                ("setup.safetensors", "setup.pth"),
            ),
            (
                ("gone.safetensors", UPSCALER_PLACEHOLDER),
                {
                    "COMFY_SETUP_CHECKPOINT": "setup.safetensors",
                    "COMFY_SETUP_MISSING_CHECKPOINT": "gone.safetensors",
                    "COMFY_SETUP_UPSCALER": "setup.pth",
                    "COMFY_UPSCALE_MODEL": "chosen.pth",
                },
                ("setup.safetensors", "chosen.pth"),
            ),
            (
                ("own.safetensors", "own.pth"),
                {
                    "COMFY_SETUP_CHECKPOINT": "setup.safetensors",
                    "COMFY_SETUP_MISSING_CHECKPOINT": "",
                    "COMFY_SETUP_UPSCALER": "setup.pth",
                },
                ("own.safetensors", "own.pth"),
            ),
        ):
            with self.subTest(current=current):
                workflow = json.loads(json.dumps(self.example))
                fill_models(workflow, checkpoint=current[0], upscaler=current[1])
                self.workflow.write_text(json.dumps(workflow))
                upgrade_settings(self.root, values)
                self.assertEqual(self.models(), expected)
                done = self.workflow.read_bytes()
                upgrade_settings(self.root, values)
                self.assertEqual(self.workflow.read_bytes(), done)

    def test_a_replaced_checkpoint_can_be_chosen_again(self):
        """The old settings stay in the file, but only count once."""
        fill_models(self.example, checkpoint="gone.safetensors", upscaler="a.pth")
        self.workflow.write_text(json.dumps(self.example))
        values = {
            "COMFY_SETUP_CHECKPOINT": "setup.safetensors",
            "COMFY_SETUP_MISSING_CHECKPOINT": "gone.safetensors",
        }
        upgrade_settings(self.root, values)
        workflow = bot.load_workflow(self.workflow)
        loader = bot.find_node(workflow, "CheckpointLoaderSimple")
        bot.set_widget(loader, "ckpt_name", "gone.safetensors")
        self.workflow.write_text(json.dumps(workflow))
        upgrade_settings(self.root, values)
        self.assertEqual(self.models()[0], "gone.safetensors")

    def test_another_upscaler_in_the_workflow_is_reported(self):
        self.workflow.write_bytes(filled_example(self.root, "own.pth").read_bytes())
        before = self.workflow.read_bytes()
        [_, message] = upgrade_settings(self.root, {"COMFY_UPSCALE_MODEL": "x.pth"})
        self.assertIn("another upscaler", message)
        self.assertNotIn("x.pth", message)
        self.assertEqual(self.workflow.read_bytes(), before)
        self.assertEqual(
            len(upgrade_settings(self.root, {"COMFY_UPSCALE_MODEL": "own.pth"})), 1
        )

    def test_a_workflow_without_hires_keeps_the_upscaler_for_the_button(self):
        omit_example_hires(self.example)
        self.workflow.write_text(json.dumps(self.example))
        upgrade_settings(self.root, {"COMFY_SETUP_UPSCALER": "setup.pth"})
        workflow = bot.load_workflow(self.workflow)
        self.assertEqual(workflow["extra"][HIRES_UPSCALER], "setup.pth")
        with (
            patch.object(bot, "WORKFLOW", self.workflow),
            patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"),
            patch.object(bot.Bot, "queue_job") as queue,
        ):
            group = bot.Bot("", -101, None, None, SimpleQueue())
            self.assertEqual(
                group.upscale_effective(None),
                (("setup.pth",), "upscale_source_workflow"),
            )
            # An image has no such note, and still offers the button.
            image = {"1": {"class_type": "SaveImage", "inputs": {}}}
            group.queue_image_reply({}, image, Mock())
            self.assertTrue(queue.call_args.args[1].keywords["can_upscale"])

    def test_nothing_happens_without_old_settings(self):
        self.workflow.write_text(json.dumps(self.example))
        before = self.workflow.read_bytes()
        self.assertEqual(upgrade_settings(self.root, {"COMFYUI_DIR": "/x"}), [])
        self.assertEqual(self.workflow.read_bytes(), before)

    def test_a_broken_workflow_does_not_stop_the_start(self):
        for text in ("{", "[]", '{"nodes": [], "links": []}', '{"nodes": [{}]}'):
            with self.subTest(text=text):
                self.workflow.write_text(text)
                messages = upgrade_settings(
                    self.root, {"COMFY_SETUP_CHECKPOINT": "a.safetensors"}
                )
                self.assertIn("Could not check the models", messages[-1])
                self.assertEqual(self.workflow.read_text(), text)

    def test_the_bot_and_the_installer_both_upgrade_first(self):
        env = {"TELEGRAM_BOT_TOKEN": "x", "COMFY_IDLE_MINUTES": "no"}
        env |= dict.fromkeys(REMOVED, "")
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(bot, "DIRECTORY", self.root),
            patch.object(bot, "startup_issues", return_value=[]),
            patch.object(bot, "comfy_configured", return_value=False),
            self.assertLogs(level="WARNING") as logs,
            self.assertRaises(SystemExit),
        ):
            bot.main()
        for name in REMOVED:
            self.assertIn(name, logs.output[0])

        order = Mock()
        with (
            patch.object(setup_host, "ROOT", self.root),
            patch.object(setup_host, "HOST_LOCK", self.root / "lock"),
            patch("upgrade.upgrade_settings", order.upgrade),
            patch.object(setup_host, "setup", order.setup),
            patch("sys.argv", ["setup_host.py", "--yes"]),
            patch.dict(os.environ, {"COMFY_WORKFLOW": "/x"}, clear=True),
        ):
            order.upgrade.return_value = []
            setup_host.main()
        self.assertEqual([call[0] for call in order.mock_calls], ["upgrade", "setup"])
        self.assertEqual(order.upgrade.call_args.args[1]["COMFY_WORKFLOW"], "/x")


class ComfyFolderTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.workspace = self.root / "ComfyUI"

    def test_folders_follow_the_launch_arguments(self):
        base = self.workspace
        for args, expected in (
            ([], (base / "input", base / "output")),
            (["--listen", "--cpu"], (base / "input", base / "output")),
            (
                ["--output-directory", str(self.root / "o"), "--cpu"],
                (base / "input", self.root / "o"),
            ),
            (
                [f"--input-directory={self.root / 'i'}"],
                (self.root / "i", base / "output"),
            ),
            (["--output-directory", "own"], (base / "input", base / "own")),
            (
                ["--base-directory", str(self.root / "b"), "--input-directory", "i"],
                (base / "i", self.root / "b" / "output"),
            ),
            (["--output-directory"], (base / "input", base / "output")),
        ):
            with self.subTest(args=args):
                self.assertEqual(comfy_launch.comfy_folders(base, args), expected)

    def test_a_running_comfyui_comes_before_the_bots_own_arguments(self):
        own, running = self.root / "own", self.root / "running"
        with (
            patch.multiple(
                bot,
                COMFY_DIR=self.workspace,
                COMFY_ARGS=["--output-directory", str(own)],
                INPUT=None,
                OUTPUT=None,
            ),
            patch.object(bot, "request_json") as api,
        ):
            for answer, expected in (
                (
                    {
                        "system": {
                            "argv": ["main.py", "--output-directory", str(running)]
                        }
                    },
                    running,
                ),
                ({"system": {"argv": ["main.py"]}}, self.workspace / "output"),
                ({"system": {}}, own),
                ({"system": {"argv": "main.py"}}, own),
                (OSError("off"), own),
            ):
                with self.subTest(answer=answer):
                    api.side_effect = [answer]
                    bot.use_comfy_folders()
                    self.assertEqual(bot.OUTPUT, expected)
                    self.assertEqual(bot.INPUT, self.workspace / "input")

    def test_old_folder_settings_have_no_effect(self):
        idle = Mock(pending=Mock(return_value=0))
        env = {"COMFY_OUTPUT_DIR": "/nowhere", "COMFY_INPUT_DIR": "/nowhere"}
        names = ("COMFY_DIR", "COMFY_ARGS", "INPUT", "OUTPUT", "CHECKPOINTS")
        with (
            patch.multiple(bot, **{name: getattr(bot, name) for name in names}),
            patch.dict(os.environ, env),
            patch.object(bot, "request_json", side_effect=OSError),
        ):
            values = {"COMFYUI_DIR": self.workspace, "COMFY_LAUNCH_ARGS": "--cpu"}
            self.assertTrue(bot.apply_setup_config(values, idle))
            self.assertEqual(bot.OUTPUT, self.workspace / "output")
            self.assertEqual(bot.COMFY_ARGS, ["--cpu"])
            idle.pending.return_value = 1
            self.assertTrue(bot.apply_setup_config(values, idle))
            values["COMFY_LAUNCH_ARGS"] = "--listen"
            self.assertFalse(bot.apply_setup_config(values, idle))


if __name__ == "__main__":
    unittest.main()
