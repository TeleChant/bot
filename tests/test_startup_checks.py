import json
import os
import signal
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import tests  # noqa: F401  Install the test guard.
from tests.patches import patch_comfy_requests, patch_users
from tests.public_comfy import catalog_server
from app import main as bot
from app.chat import commands
from app.comfy import state
from app.paths import ASSETS
from app.setup import startup_checks
from app.setup.setup_host import SetupCliUnavailable
from app.setup.telegram_setup.host_run import host_setup
from app.workflow import canvas as workflow_canvas
from app.workflow import workflow_defaults

EXAMPLES = ASSETS / "examples"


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
                state,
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
            patch.object(state, "COMFY_CLI", None),
            patch_users(
                (bot, commands), "telegram_request", side_effect=request
            ) as telegram,
            patch_comfy_requests() as comfy_api,
            patch.object(signal, "signal", register),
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
                host_setup(self.root)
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
        checkpoint = workflow_defaults.find_node(workflow, "CheckpointLoaderSimple")
        workflow_defaults.set_widget(
            checkpoint, "ckpt_name", "custom-missing.safetensors"
        )
        workflow_defaults.set_widget(
            workflow_canvas.hires_node(workflow, 101),
            "model_name",
            "missing-upscale.pth",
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
        with catalog_server(self, self.workspace, catalog) as calls:
            issues = startup_checks.startup_issues()
        self.assertEqual(calls, [("GET", "/object_info")] * 4)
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
