import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

import bot
from tests.workflows import filled_example
from workflow_defaults import fill_models
import telegram_setup
from setup_host import SetupCliUnavailable, file_lock

EXAMPLES = Path(bot.__file__).parent / "examples"


class StartupCheckTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.workspace = self.root / "ComfyUI"
        self.workflow = self.root / "workflow.json"
        self.tag_workflow = self.root / "tagger.json"
        stack.enter_context(
            patch.multiple(
                bot,
                DIRECTORY=self.root,
                DATA=self.root,
                COMFY_DIR=self.workspace,
                COMFY_CLI=self.root / "comfy",
                ROOMS_FILE=self.root / "rooms.json",
                CHECKPOINTS=self.workspace / "models/checkpoints",
                WORKFLOW=self.workflow,
                TAG_WORKFLOW=self.tag_workflow,
            )
        )

    def test_missing_host_dependencies_log_together_and_keep_telegram_onboarding(self):
        # Deleted parts are a problem once a group was in use.
        (self.root / "rooms.-100.json").write_text('{"initialized": true}')
        stop = None

        def register(_signum, handler):
            nonlocal stop
            stop = handler

        def request(_api, method, fields, **kwargs):
            if method == "getMe":
                return {"result": {"id": 42, "username": "test"}}
            if method == "getWebhookInfo":
                return {"result": {"url": ""}}
            if method == "getUpdates":
                stop()
                return {"result": []}
            return {"result": True}

        with (
            patch.object(bot, "COMFY_CLI", None),
            patch.object(bot, "telegram_request", side_effect=request) as telegram,
            patch.object(bot, "request_json") as comfy_api,
            patch.object(bot.signal, "signal", register),
            patch.dict(
                os.environ,
                {
                    "TELEGRAM_BOT_TOKEN": "local-fake",
                },
            ),
            self.assertLogs(level="INFO") as logs,
        ):
            bot.main()
            with self.assertRaises(SetupCliUnavailable):
                telegram_setup.host_setup(self.root)
        summary = [entry for entry in logs.output if "startup checks" in entry]
        self.assertEqual(len(summary), 1)
        for fragment in (
            "uv sync --locked",
            "COMFYUI_DIR",
            "workflow.local.json",
            "No checkpoint",
            "Optional: WDTagger",
            "/start",
        ):
            self.assertIn(fragment, summary[0])
        self.assertNotIn("local-fake", summary[0])
        self.assertTrue(
            any(call.args[1] == "getUpdates" for call in telegram.call_args_list)
        )
        comfy_api.assert_not_called()

    def test_online_check_lists_required_and_optional_missing_nodes_and_models(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        workflow = json.loads((EXAMPLES / "text-to-image-hires.json").read_text())
        checkpoint = bot.find_node(workflow, "CheckpointLoaderSimple")
        bot.set_widget(checkpoint, "ckpt_name", "custom-missing.safetensors")
        bot.set_widget(
            bot.hires_node(workflow, 101), "model_name", "missing-upscale.pth"
        )
        workflow["nodes"] += [
            {"id": 401, "type": "MissingRuntimeNode", "inputs": []},
            {"id": 402, "type": "MutedNode", "inputs": [], "mode": 2},
            {"id": 403, "type": "Note", "inputs": []},
        ]
        self.workflow.write_text(json.dumps(workflow))
        self.tag_workflow.write_bytes((EXAMPLES / "image-to-text.json").read_bytes())
        catalog = {
            "CheckpointLoaderSimple": {
                "input": {"required": {"ckpt_name": [["actual.safetensors"]]}}
            },
            "UpscaleModelLoader": {
                "input": {"required": {"model_name": [["actual.pth"]]}}
            },
        }
        with patch.object(bot, "request_json", return_value=catalog) as api:
            issues = bot.startup_issues()
        api.assert_called_once_with("http://127.0.0.1:8188/object_info", timeout=2)
        self.assertTrue(
            any(
                "Required: Generation checkpoint" in issue and "custom-missing" in issue
                for issue in issues
            )
        )
        self.assertTrue(
            any(
                "Required: Generation nodes" in issue and "MissingRuntimeNode" in issue
                for issue in issues
            )
        )
        self.assertTrue(
            any(
                "Optional: Hires models" in issue and "missing-upscale" in issue
                for issue in issues
            )
        )
        self.assertTrue(
            any(
                "Optional: WDTagger nodes" in issue and "PreviewAny" in issue
                for issue in issues
            )
        )
        self.assertTrue(any("Optional: Hires nodes" in issue for issue in issues))
        self.assertFalse(
            any("MutedNode" in issue or "'Note'" in issue for issue in issues)
        )

    def test_malformed_optional_hires_still_reaches_get_updates(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        catalog = {
            "CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [[]]}}}
        }
        for wrong_input in (True, False):
            with self.subTest(wrong_input=wrong_input):
                workflow = json.loads(
                    (EXAMPLES / "text-to-image-hires.json").read_text()
                )
                if wrong_input:
                    bot.hires_node(workflow, 108)["inputs"].append(None)
                else:
                    bot.hires_node(workflow, 101)["widgets_values_named"] = ["invalid"]
                self.workflow.write_text(json.dumps(workflow))

                stop = None

                def register(_signum, handler):
                    nonlocal stop
                    stop = handler

                def request(_api, method, fields, **kwargs):
                    if method == "getMe":
                        return {"result": {"id": 42, "username": "test"}}
                    if method == "getWebhookInfo":
                        return {"result": {"url": ""}}
                    if method == "getUpdates":
                        stop()
                        return {"result": []}
                    return {"result": True}

                with (
                    patch.object(bot, "request_json", return_value=catalog),
                    patch.object(
                        bot, "telegram_request", side_effect=request
                    ) as telegram,
                    patch.object(bot.signal, "signal", register),
                    patch.dict(
                        os.environ,
                        {
                            "TELEGRAM_BOT_TOKEN": "local-fake",
                        },
                    ),
                    self.assertLogs(level="INFO") as logs,
                ):
                    bot.main()
                report = next(line for line in logs.output if "startup checks" in line)
                self.assertIn("Optional: Hires branch could not be separated", report)
                methods = [call.args[1] for call in telegram.call_args_list]
                self.assertIn("getMe", methods)
                self.assertIn("getUpdates", methods)

    def test_offline_configured_upscaler_is_reported_as_optional_pending_verification(
        self,
    ):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        filled = filled_example(self.root, "local-upscaler.pth")
        self.workflow.write_bytes(filled.read_bytes())
        with patch.object(bot, "request_json", side_effect=TimeoutError):
            issues = bot.startup_issues()
        self.assertTrue(
            any(
                line.startswith("Optional: Selected hires models could not be verified")
                for line in issues
            )
        )

    def test_the_workflows_checkpoint_is_offered_while_comfyui_is_off(self):
        """It can be in an extra model folder, which only ComfyUI knows."""
        folder = self.workspace / "models/checkpoints"
        folder.mkdir(parents=True)
        (folder / "a.safetensors").touch()
        workflow = json.loads(filled_example(self.root).read_bytes())
        for name, expected in (
            ("extra/b.safetensors", {"a.safetensors", "extra/b.safetensors"}),
            ("a.safetensors", {"a.safetensors"}),
            (None, {"a.safetensors"}),
        ):
            with (
                self.subTest(name=name),
                patch.object(bot, "online_checkpoints", return_value=None),
            ):
                active = json.loads(json.dumps(workflow))
                fill_models(active, checkpoint=name)
                self.workflow.write_text(json.dumps(active))
                self.assertEqual(set(bot.checkpoints().values()), expected)
        self.workflow.write_text("{")
        with patch.object(bot, "online_checkpoints", return_value=None):
            self.assertEqual(set(bot.checkpoints().values()), {"a.safetensors"})

    def test_absent_optional_tagger_does_not_restart_group_onboarding(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.workflow.write_bytes((EXAMPLES / "text-to-image-hires.json").read_bytes())
        group = bot.Bot("http://test", -101, bot.IdleTimer(5), None, SimpleQueue())
        group.initialized = True
        host = Mock()
        message = {
            "message_id": 42,
            "message_thread_id": 40,
            "text": "/start",
            "chat": {"id": -101, "type": "supergroup", "is_forum": True},
            "from": {"id": 8},
        }
        with patch.object(group, "handle_message") as handle:
            bot.handle_update(
                {"message": message}, {-101: group}, Mock(), group.api, "test", 9, host
            )
        host.begin.assert_not_called()
        handle.assert_called_once_with(message, "/start")
        self.assertFalse(bot.tag_workflow_configured())
        self.assertTrue(bot.comfy_configured())

    def test_host_install_lock_can_report_a_missing_cli_package(self):
        with patch.dict("sys.modules", {"comfy_cli.locking": None}):
            with self.assertRaisesRegex(SetupCliUnavailable, "uv sync --locked"):
                file_lock(self.root / "lock", timeout=0)
