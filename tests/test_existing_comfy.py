"""Use a local ComfyUI without taking ownership of it."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import psutil

from comfy_cli import constants, utils

import bot
import comfy_launch
import setup_host
from comfy_launch import plan_launch
from tests.guard import allow_port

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
        payload = sys.argv[2]
        if self.path == "/system_stats":
            payload = json.dumps({"system": {"argv": ["main.py", "--output-directory", f"reported-{Path.cwd().name}"]}})
        self.wfile.write(payload.encode())

server = HTTPServer(("127.0.0.1", int(sys.argv[1])), Comfy)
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
            bot,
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
    def server(self, workspace, selected_port="0", reply=QUEUE):
        (workspace / "main.py").write_text(SERVER, encoding="utf-8")
        with subprocess.Popen(
            [sys.executable, "main.py", selected_port, json.dumps(reply)],
            cwd=workspace,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        ) as process:
            try:
                port = process.stdout.readline().strip()
                self.assertTrue(port)
                self.assertNotEqual(port, "8188")
                with allow_port(port), patch.object(bot, "COMFY_PORT", port):
                    yield process, port
            finally:
                process.terminate()

    def test_custom_port_is_used_for_connection_and_launch(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = str(listener.getsockname()[1])
        self.assertNotEqual(port, "8188")
        environment = self.workspace / ".venv"
        python = environment / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.touch()
        with (
            patch.dict(
                os.environ, {"COMFYUI_PORT": port, "TELEGRAM_BOT_TOKEN": "test"}
            ),
            patch.object(bot, "COMFY_PORT", "8188"),
            patch.object(bot, "interactive_terminal", return_value=False),
            patch.object(bot, "DATA", self.root / "data"),
            patch.object(bot, "upgrade_settings", return_value=[]),
            patch.object(bot, "comfy_configured", return_value=False),
            patch.object(bot, "setup_stage", return_value=None),
            patch.object(bot, "startup_issues", return_value=[]),
            patch.object(bot, "telegram_transport"),
            patch.object(
                bot, "poll_bot", side_effect=lambda *_, **__: bot.ensure_comfy()
            ),
            patch.object(bot, "use_comfy_folders"),
            patch.object(
                bot,
                "select_launch",
                side_effect=lambda ws, _, args, port: plan_launch(
                    ws, args, port, system="Linux"
                ),
            ),
            patch.object(
                bot, "request_json", side_effect=[ConnectionRefusedError, QUEUE]
            ) as request,
            patch.object(bot, "comfy", return_value={"ok": True}) as cli,
        ):
            bot.main()
        self.assertEqual(request.call_args.args[0], f"http://127.0.0.1:{port}/queue")
        self.assertEqual(cli.call_args.args[-2:], ("--port", port))

    def test_invalid_port_ends_startup(self):
        for value in ("0", "65536", "8.5", "abc", "8_188"):
            with (
                self.subTest(value=value),
                patch.dict(
                    os.environ, {"COMFYUI_PORT": value, "TELEGRAM_BOT_TOKEN": "test"}
                ),
                patch.object(bot, "prepare_data") as prepare,
                patch.object(bot, "upgrade_settings", side_effect=AssertionError),
                self.assertRaisesRegex(SystemExit, "COMFYUI_PORT.*1.*65535"),
            ):
                bot.main()
            prepare.assert_not_called()

    def press_stop(self):
        group = Mock()
        group.idle.pending.return_value = 0
        group.tr.side_effect = lambda key: bot.translate("en", key)
        bot.Bot.handle_power(group, "off")
        return group

    def remembered(self):
        self.record.write_text(
            json.dumps({"pid": 12, "started": 5.0, "settings": "same"})
        )
        process = Mock(pid=12)
        process.create_time.return_value = 5.0
        process.children.return_value = []
        process.wait.return_value = 0
        return process

    def test_power_button_leaves_user_comfyui_running(self):
        with (
            patch.object(bot, "comfy_queue", return_value=False),
            patch.object(bot, "comfy", return_value={"ok": True}) as cli,
            patch.object(psutil, "Process") as process,
        ):
            group = self.press_stop()
        self.assertIn(
            "close it where you started it", group.send_room.call_args.args[1]["text"]
        )
        process.assert_not_called()
        cli.assert_not_called()

    def test_power_button_can_stop_the_recorded_process_after_bot_restart(self):
        with (
            self.server(self.workspace) as (server, _),
            patch.object(bot, "use_comfy_folders"),
            patch.object(bot, "comfy") as cli,
        ):
            bot.remember_process(server.pid, "same")
            previous = self.record.read_bytes()
            with (
                self.subTest("a live record blocks another launch"),
                patch.object(bot, "COMFY_PORT", str(int(bot.COMFY_PORT) + 1)),
                patch.object(bot, "comfy_queue", return_value=None),
                patch.object(
                    bot,
                    "select_launch",
                    side_effect=bot.LaunchError("unexpected_launch"),
                ),
            ):
                with self.assertRaisesRegex(bot.ComfyError, "comfy_already_started"):
                    bot.ensure_comfy()
                bot.remember_process(server.pid, "changed")
                self.assertEqual(self.record.read_bytes(), previous)
            bot.COMFY_PROCESS = None

            config = self.root / "config.ini"
            config.write_text(
                f"[DEFAULT]\n{constants.CONFIG_KEY_BACKGROUND} = ('127.0.0.1', {bot.COMFY_PORT}, {server.pid})\n"
            )
            self.press_stop().send_room.assert_not_called()
            with self.subTest("wait for process exit"):
                self.assertIsNotNone(server.poll())
            server.wait(timeout=5)
            with self.subTest("clear the stopped process from comfy-cli"):
                self.assertNotIn(constants.CONFIG_KEY_BACKGROUND, config.read_text())
        cli.assert_not_called()
        process = self.remembered()
        with (
            patch.object(bot, "comfy_queue", return_value=False),
            patch.object(bot, "answers_from", return_value=True),
            patch.object(psutil, "Process", return_value=process),
        ):
            process.create_time.side_effect = [5.0, 5.0, 6.0]
            with patch.object(bot, "answering_processes", return_value=[process]):
                self.press_stop().send_room.assert_called_once()
        process.terminate.assert_not_called()
        process.create_time.side_effect = None
        child = Mock(pid=13)
        unrelated = Mock(pid=14)
        process.children.return_value = [child, unrelated]
        process.terminate.side_effect = psutil.NoSuchProcess(process.pid)
        config = self.root / "config.ini"
        external = (
            f"[DEFAULT]\n{constants.CONFIG_KEY_BACKGROUND} = ('127.0.0.1', 8000, 99)\n"
        )
        config.write_text(external)
        with (
            patch.object(bot, "comfy_queue", return_value=False),
            patch.object(bot, "answers_from", return_value=True),
            patch.object(psutil, "Process", return_value=process),
            patch.object(
                bot,
                "answering_processes",
                side_effect=[[child, process], [], [child, process]],
            ),
            patch.object(
                psutil,
                "wait_procs",
                side_effect=[([child, process], []), ([], [child])],
            ),
        ):
            self.press_stop().send_room.assert_not_called()
            group = self.press_stop()
            self.assertEqual(
                group.send_room.call_args.args[1]["text"],
                bot.translate("en", "stop_failed"),
            )
        self.assertEqual(config.read_text(), external)
        unrelated.terminate.assert_not_called()

    def test_status_uses_only_the_launch_record_for_stop_time(self):
        group = Mock(idle=bot.IdleTimer(5))
        group.tr.side_effect = lambda key, **values: key
        with (
            patch.object(bot, "COMFY_PORT", "9001"),
            patch.object(bot, "comfy_queue", return_value=False),
            patch.object(bot, "active_process_record") as record,
            patch.object(bot, "COMFY_LISTENER") as listener,
            patch.object(bot, "own_comfy") as own,
        ):
            for saved, expected in (
                (None, "external"),
                ({"port": 9002}, "external"),
                ({"port": 9001}, "idle"),
            ):
                record.return_value = saved
                self.assertEqual(bot.Bot.status_view(group)[0], expected)
            self.assertEqual(listener.mock_calls, [])
            own.assert_not_called()

    def test_idle_leaves_user_comfyui_running_and_checks_ownership_once(self):
        idle = bot.IdleTimer(0)
        with (
            patch.object(bot, "comfy_queue", return_value=False),
            patch.object(bot, "own_comfy", wraps=bot.own_comfy) as own,
            patch.object(bot, "comfy", return_value={"ok": True}) as cli,
            patch.object(bot.logging, "info") as log,
        ):
            for _ in range(4):
                idle.check()
        own.assert_called_once()
        cli.assert_not_called()
        log.assert_not_called()

    def test_idle_stops_owned_comfyui_after_bot_restart_or_a_new_launch(self):
        for action in ("button", "idle", "generation"):
            self.record.unlink(missing_ok=True)
            with (
                self.subTest(action=action),
                self.server(self.workspace) as (server, _),
                patch.object(bot, "use_comfy_folders"),
            ):
                if action == "generation":
                    with patch.object(bot, "own_comfy", wraps=bot.own_comfy) as own:
                        bot.ensure_comfy()
                        own.assert_not_called()
                with patch.object(bot, "write_json", side_effect=OSError):
                    bot.remember_process(server.pid, "same")
                self.assertFalse(self.record.exists())
                if action == "generation":
                    with patch.object(bot, "own_comfy", wraps=bot.own_comfy) as own:
                        bot.ensure_comfy()
                        bot.ensure_comfy()
                        own.assert_called_once_with()
                elif action == "button":
                    self.press_stop().send_room.assert_not_called()
                else:
                    bot.IdleTimer(0).check()
                self.assertEqual(json.loads(self.record.read_text())["pid"], server.pid)
                if action != "generation":
                    self.assertIsNotNone(server.poll())
        bot.COMFY_PROCESS = None
        for running_at_start in (True, False):
            with self.subTest(running_at_start=running_at_start):
                self.record.unlink(missing_ok=True)
                idle = bot.IdleTimer(0)
                with (
                    patch.object(bot, "comfy_queue", return_value=False),
                    patch.object(bot, "answers_from", return_value=True),
                    patch.object(
                        bot,
                        "comfy",
                        return_value={
                            "ok": True,
                            "data": {"pid": 12, "port": bot.COMFY_PORT},
                        },
                    ) as cli,
                ):
                    if not running_at_start:
                        idle.check()
                    process = self.remembered()
                    with (
                        patch.object(psutil, "Process", return_value=process),
                        patch.object(
                            bot, "answering_processes", side_effect=[[process], []]
                        ),
                        patch.object(
                            psutil, "wait_procs", return_value=([process], [])
                        ),
                    ):
                        idle.check()
                    process.terminate.assert_called_once()
                    cli.assert_not_called()

    def test_other_workspace_blocks_workflow_and_never_launches(self):
        unrelated = self.root / "other"
        unrelated.mkdir()
        with (
            patch.object(bot, "comfy") as cli,
            patch.object(bot, "select_launch") as launch,
            patch.object(
                comfy_launch, "process_main", wraps=comfy_launch.process_main
            ) as inspect,
        ):
            legacy_folders = self.root / "legacy-input", self.root / "legacy-output"
            comfy_launch.remember_folders(
                bot.COMFY_FOLDERS,
                self.workspace,
                bot.COMFY_ARGS,
                legacy_folders,
                "8188",
            )
            legacy = bot.COMFY_FOLDERS.read_bytes()
            with self.server(self.workspace) as (_, port):
                bot.ensure_comfy()
                bot.ensure_comfy()
                output = bot.OUTPUT
                with self.subTest("switching ports preserves the original cache"):
                    self.assertEqual(bot.COMFY_FOLDERS.read_bytes(), legacy)
                    self.assertEqual(
                        comfy_launch.known_folders(
                            bot.COMFY_FOLDERS, self.workspace, bot.COMFY_ARGS, "8188"
                        ),
                        legacy_folders,
                    )
                    self.assertEqual(
                        comfy_launch.known_folders(
                            bot.COMFY_FOLDERS, self.workspace, bot.COMFY_ARGS, port
                        )[1],
                        output,
                    )
                cache = self.root / f"comfy-folders-{port}.local.json"
                saved = cache.read_bytes()
                self.assertEqual(json.loads(saved)["for"], json.loads(legacy)["for"])

            with allow_port(port), patch.object(bot, "COMFY_PORT", port):
                self.assertIsNone(bot.comfy_queue())
            with self.server(unrelated, port):
                self.assertFalse(bot.comfy_queue())
                self.assertEqual(bot.OUTPUT, output)
                self.assertEqual(cache.read_bytes(), saved)
                with self.assertRaisesRegex(bot.ComfyError, "comfy_other_workspace"):
                    bot.run_workflow({}, Mock())
        cli.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(inspect.call_count, 2)
        message = bot.translate("en", "comfy_other_workspace")
        self.assertIn("COMFYUI_DIR", message)
        self.assertNotIn(str(unrelated), message)

    def test_unknown_workspace_still_uses_the_running_server(self):
        with (
            self.server(self.workspace),
            patch.object(psutil.Process, "cmdline", side_effect=psutil.AccessDenied),
            patch.object(bot, "use_comfy_folders"),
            patch.object(bot, "select_launch") as launch,
        ):
            bot.ensure_comfy()
        launch.assert_not_called()

    def test_host_setup_skips_the_gpu_probe_for_the_selected_running_workspace(self):
        with (
            self.server(self.workspace) as (_, port),
            patch.dict(os.environ, {"COMFYUI_PORT": port}),
            patch.object(
                setup_host,
                "interpreter",
                return_value=(Path(sys.executable), None, False),
            ),
            patch.object(setup_host, "probe_backend", return_value=None) as probe,
            patch.object(
                setup_host.subprocess, "run", return_value=Mock(stdout=b"{}\n")
            ),
        ):
            reported = self.root / "SELECTED" / "main.py"
            with (
                patch.object(comfy_launch, "process_main", return_value=reported),
                patch.object(os.path, "samefile", return_value=True) as samefile,
            ):
                bot.ensure_comfy()
                self.assertEqual(
                    setup_host.inspect_workspace(self.workspace, [])[-1], {}
                )
            samefile.assert_any_call(self.workspace / "main.py", reported)
        probe.assert_not_called()

    def test_another_local_service_receives_no_work_or_shutdown(self):
        plan = Mock(environment=self.workspace, args=())
        with (
            self.server(self.workspace, reply={"service": "other"}),
            patch.object(bot, "select_launch", return_value=plan),
            patch.object(
                bot,
                "comfy",
                return_value={"ok": False, "error": {"code": "port_in_use"}},
            ) as cli,
            patch.object(bot.time, "monotonic", side_effect=[0, 21]),
            patch.object(bot, "own_comfy") as own,
        ):
            with self.assertRaisesRegex(bot.ComfyError, "launch_timeout"):
                bot.run_workflow({}, Mock())
            self.press_stop().send_room.assert_not_called()
        self.assertEqual(cli.call_count, 1)
        self.assertEqual(cli.call_args.args[:2], ("--json", "launch"))
        own.assert_not_called()
