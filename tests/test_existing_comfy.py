"""Use a local ComfyUI without taking ownership of it."""

import json
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import psutil
from comfy_cli import constants, utils

from tests.guard import allow_port
from tests.patches import patch_users
from app import translations
from app.chat.bot import Bot
from app.chat.bot import panels as bot_panels
from app.comfy import api as comfy_api
from app.comfy import folders as comfy_folders
from app.comfy import idle as comfy_idle
from app.comfy import process as comfy_process
from app.comfy import state

QUEUE = {"queue_running": [], "queue_pending": []}
SERVER = """
import json
import sys
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

class Comfy(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        payload = sys.argv[1]
        if self.path == "/system_stats":
            payload = json.dumps({"system": {"argv": ["main.py", "--output-directory", f"reported-{Path.cwd().name}"]}})
        self.wfile.write(payload.encode())

server = HTTPServer(("127.0.0.1", 0), Comfy)
print(server.server_port, flush=True)
server.serve_forever()
"""


class ExistingComfyTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.workspace = self.root / "selected"
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.record = self.root / "comfy-process.local.json"
        settings = patch.multiple(
            state,
            COMFY_DIR=self.workspace,
            COMFY_FOLDERS=self.root / "comfy-folders.local.json",
            INPUT=self.root / "input",
            OUTPUT=self.root / "output",
            COMFY_STARTED=self.record,
            COMFY_DIRECT_PROCESS=None,
            COMFY_PROCESS=None,
            COMFY_RUNNING=False,
        )
        settings.start()
        self.addCleanup(settings.stop)
        cli_config = patch.dict(
            constants.DEFAULT_CONFIG, {utils.get_os(): str(self.root)}
        )
        cli_config.start()
        self.addCleanup(cli_config.stop)

    @contextmanager
    def server(self, workspace):
        (workspace / "main.py").write_text(SERVER, encoding="utf-8")
        with subprocess.Popen(
            [sys.executable, "main.py", json.dumps(QUEUE)],
            cwd=workspace,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        ) as process:
            try:
                port = process.stdout.readline().strip()
                self.assertTrue(port)
                self.assertNotEqual(port, "8188")
                with (
                    allow_port(port, pid=process.pid),
                    patch.object(state, "COMFY_PORT", port),
                ):
                    yield process, port
            finally:
                if process.poll() is None:
                    process.terminate()

    def press_stop(self):
        group = Mock()
        group.idle.pending_render.return_value = 0
        group.tr.side_effect = lambda key: translations.translate("en", key)
        Bot.handle_power(group, "off")
        return group

    def test_power_button_leaves_user_comfyui_running(self):
        with (
            patch.object(bot_panels, "comfy_queue", return_value=False),
            patch.object(comfy_process, "comfy", return_value={"ok": True}) as cli,
            patch.object(psutil, "Process") as process,
        ):
            group = self.press_stop()
        self.assertIn(
            "close it where you started it", group.send_room.call_args.args[1]["text"]
        )
        process.assert_not_called()
        cli.assert_not_called()

    def test_stop_leaves_a_replacement_with_the_same_pid_running(self):
        saved = {"pid": 42, "started": 100, "settings": "same"}
        self.record.write_text(json.dumps(saved))
        stopped = self.root / "stopped"
        replacement = Mock()
        replacement.create_time.return_value = 200
        replacement.terminate.side_effect = stopped.touch
        with (
            patch_users((bot_panels, comfy_process), "comfy_queue", return_value=False),
            patch.object(comfy_process, "process_started", return_value=100),
            patch.object(
                comfy_process, "answering_processes", return_value=[replacement]
            ),
            patch.object(psutil, "wait_procs", return_value=([replacement], [])),
            patch.object(comfy_process, "forget_background"),
        ):
            group = self.press_stop()
        self.assertFalse(stopped.exists(), "The replacement process was stopped")
        self.assertEqual(
            group.send_room.call_args.args[1]["text"],
            translations.translate("en", "stop_external"),
        )

    def test_idle_stops_owned_comfyui_after_bot_restart_or_a_new_launch(self):
        for owned in (False, True):
            with (
                self.subTest(owned=owned),
                self.server(self.workspace) as (server, _),
                patch.object(comfy_process, "use_comfy_folders"),
                patch.object(time, "monotonic", return_value=100) as clock,
            ):
                if owned:
                    comfy_process.remember_process(server.pid, "same")
                    state.COMFY_PROCESS = (
                        None  # Read the saved record on the next start.
                    )
                    self.assertEqual(
                        json.loads(self.record.read_text())["pid"], server.pid
                    )
                timer = comfy_idle.IdleTimer(1)
                timer.check()
                self.assertIsNone(server.poll())
                clock.return_value += 60
                timer.check()
                if owned:
                    server.wait(timeout=5)
                else:
                    self.assertIsNone(server.poll())

    def test_reported_input_and_output_folders_are_remembered(self):
        reported = self.root / "reported-input", self.root / "reported-output"
        stats = {
            "system": {
                "argv": [
                    "main.py",
                    "--input-directory",
                    str(reported[0]),
                    "--output-directory",
                    str(reported[1]),
                ]
            }
        }
        with (
            patch.object(state, "COMFY_ARGS", ["--cpu"]),
            patch.object(state, "COMFY_LISTENER"),
            patch.object(
                comfy_folders,
                "request_json",
                side_effect=[stats, OSError("offline"), OSError("offline")],
            ),
        ):
            state.COMFY_LISTENER.main.return_value = None
            comfy_folders.use_comfy_folders()
            self.assertEqual((state.INPUT, state.OUTPUT), reported)
            state.INPUT = state.OUTPUT = None
            comfy_folders.use_comfy_folders()
            self.assertEqual((state.INPUT, state.OUTPUT), reported)
            with patch.object(state, "COMFY_ARGS", ["--cpu", "--port", "9000"]):
                comfy_folders.use_comfy_folders()
            self.assertEqual(
                (state.INPUT, state.OUTPUT),
                (self.workspace / "input", self.workspace / "output"),
            )

    def test_other_workspace_blocks_workflow_and_never_launches(self):
        unrelated = self.root / "other"
        unrelated.mkdir()
        with (
            self.server(unrelated),
            patch.object(
                comfy_process, "comfy", side_effect=AssertionError("unexpected CLI")
            ),
            patch.object(
                comfy_process,
                "select_launch",
                side_effect=AssertionError("unexpected launch"),
            ),
            self.assertRaisesRegex(comfy_api.ComfyError, "comfy_other_workspace"),
        ):
            comfy_process.ensure_comfy()


if __name__ == "__main__":
    unittest.main()
