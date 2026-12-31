"""Use a local ComfyUI without taking ownership of it."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from argparse import Namespace
from contextlib import contextmanager, nullcontext, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import psutil
from comfy_cli import constants, utils
from PIL import Image

from tests import test_releases, test_repair
from tests.guard import allow_port
from tests.patches import patch_users
from tests.process_helpers import kill_tree
from app import translations
from app.chat.bot import Bot
from app.chat.bot import jobs as bot_jobs
from app.chat.bot import panels as bot_panels
from app.chat.progress import Progress
from app.comfy import api as comfy_api
from app.comfy import folders as comfy_folders
from app.comfy import idle as comfy_idle
from app.comfy import jobs as comfy_jobs
from app.comfy import process as comfy_process
from app.comfy import state
from app.comfy import tagger
from app.paths import ASSETS
from app.setup import assets, releases, setup_host, tagger_node, update
from app.storage.output_folders import LOCATION_FILE
from app.workflow.workflow_defaults import find_node, get_widget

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

    @unittest.skipIf(
        os.name == "nt", "The isolated CLI fixture uses a POSIX executable."
    )
    def test_comfy_cli_launches_existing_workspace_without_git(self):
        (self.workspace / "main.py").write_text("print('fixture started')\n")
        (self.workspace / "nodes.py").touch()
        for folder in ("comfy", "comfy_extras", "comfy_api"):
            (self.workspace / folder).mkdir()
        python = self.workspace / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        cli = self.root / "bin/comfy"
        cli.parent.mkdir()
        cli.write_text(
            f"#!{sys.executable} -I\nfrom comfy_cli.cmdline import app\napp()\n"
        )
        cli.chmod(0o755)
        knowledge = self.root / "knowledge.json"
        knowledge.write_text("{}")
        with (
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.root),
                    "PATH": str(cli.parent),
                    "DO_NOT_TRACK": "1",
                    "COMFY_KNOWLEDGE_FILE": str(knowledge),
                },
                clear=True,
            ),
            patch.object(state, "COMFY_CLI", cli),
        ):
            result = comfy_process.comfy("--json", "launch", timeout=15)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["returncode"], 0)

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
                parent = psutil.Process(process.pid)
                listener = next(
                    owner
                    for owner in (parent, *parent.children(recursive=True))
                    if any(
                        connection.status == psutil.CONN_LISTEN
                        and connection.laddr.port == int(port)
                        for connection in owner.net_connections(kind="tcp")
                    )
                )
                with (
                    allow_port(port, pid=listener.pid),
                    patch.object(state, "COMFY_PORT", port),
                ):
                    yield process, port, listener.pid
            finally:
                if process.poll() is None:
                    if os.name == "nt":
                        kill_tree(process)
                    else:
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
                self.server(self.workspace) as (server, _, listener_pid),
                patch.object(comfy_process, "use_comfy_folders"),
                patch.object(time, "monotonic", return_value=100) as clock,
            ):
                if owned:
                    comfy_process.remember_process(listener_pid, "same")
                    state.COMFY_PROCESS = (
                        None  # Read the saved record on the next start.
                    )
                    self.assertEqual(
                        json.loads(self.record.read_text())["pid"], listener_pid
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


class ExistingComfyFilesTest(test_repair.RepairCase):
    def assert_workspace(self, stage, original, added):
        files = {
            p.relative_to(self.workspace).as_posix(): p
            for p in self.workspace.rglob("*")
            if p.is_file()
        }
        self.assertSetEqual(set(files), original.keys() | added, stage)
        for name, (data, modified) in original.items():
            self.assertEqual(files[name].read_bytes(), data, f"{stage}: {name}")
            self.assertEqual(
                files[name].stat().st_mtime_ns, modified, f"{stage}: {name}"
            )
        self.assertFalse(setup_host.install_marker(self.workspace).exists(), stage)

    def test_using_and_uninstalling_telechant_preserves_existing_workspace_files(self):
        self.root = self.root.resolve()
        self.workspace = self.workspace.resolve()
        self.tagger.unlink()
        (self.workspace / "custom_nodes/own/__init__.py").write_text(
            "class OwnNode: pass\n"
        )
        self.model("good.ckpt")
        self.model("mine.pth", "upscale_models")
        for name in (
            "output/old.png",
            "output/TeleChant/Existing (101)/General (1)/old.png",
            "input/telegram-user.png",
            "input/own.png",
            "models/loras/own.safetensors",
            "models/vae/own.safetensors",
            "models/controlnet/own.safetensors",
            "models/wd_tagger/own.csv",
            "user/default/workflows/own.json",
            ".venv/pyvenv.cfg",
            ".venv/user-package/keep.py",
            "extra_model_paths.yaml",
        ):
            file = self.workspace / name
            file.parent.mkdir(parents=True, exist_ok=True)
            if file.suffix == ".png":
                Image.new("RGB", (8, 8), "purple").save(file)
            else:
                file.write_bytes(name.encode() if file.suffix != ".yaml" else b"{}\n")
        for file in self.workspace.rglob("*"):
            if file.is_file():
                os.utime(file, (1_600_000_000, 1_600_000_000))
        original = {
            p.relative_to(self.workspace).as_posix(): (
                p.read_bytes(),
                p.stat().st_mtime_ns,
            )
            for p in self.workspace.rglob("*")
            if p.is_file()
        }
        config = Namespace(
            workspace=str(self.workspace),
            backend=None,
            checkpoint=None,
            yes=True,
            tagger=False,
            upscale=False,
            files=self.project,
        )
        (self.project / "data").mkdir()
        with (
            patch.object(
                setup_host,
                "install_comfy",
                side_effect=AssertionError("Existing ComfyUI"),
            ),
            patch.multiple(
                state,
                DATA=self.project / "data",
                INPUT=self.workspace / "input",
                OUTPUT=self.workspace / "output",
            ),
        ):
            setup_host.setup(config, self.project, asset_root=ASSETS)
            self.assertEqual(self.used(), ("good.ckpt", []))
            self.assert_workspace("setup", original, set())

            group = self.activate_group()
            reply = {"chat_id": group.chat_id}
            progress = Progress(
                group.api, reply, "Generating", group.tr, owner=7, spoiler=False
            )
            images = []

            def render(workflow, _progress):
                prefix = get_widget(find_node(workflow, "SaveImage"), "filename_prefix")
                file = state.OUTPUT / f"{prefix}_00001_.png"
                file.parent.mkdir(parents=True, exist_ok=True)
                with file.open("xb") as stream:
                    Image.new("RGB", (8, 8)).save(stream, "PNG")
                images.append(file)
                return {
                    "images": [
                        (
                            {
                                "filename": file.name,
                                "subfolder": file.parent.relative_to(
                                    state.OUTPUT
                                ).as_posix(),
                                "type": "output",
                            },
                            None,
                        )
                    ]
                }

            def view(*_args, **_kwargs):
                response = io.BytesIO(images[0].read_bytes())
                response.headers = {}
                return response

            with (
                patch.object(bot_jobs, "start_comfy"),
                patch.object(comfy_jobs, "run_workflow", side_effect=render),
                patch.object(comfy_jobs, "urlopen", side_effect=view),
            ):
                result = group.render_and_reply(
                    reply, self.now(), progress, managed=True
                )
                try:
                    group.deliver(reply, progress, result)
                finally:
                    result.release()
            self.assertTrue(self.methods("sendPhoto"))
            image = images[0].relative_to(self.workspace).as_posix()
            self.assertTrue(image.startswith("output/TeleChant/"))
            added = {image, f"output/TeleChant/{LOCATION_FILE}"}
            self.assert_workspace("generation", original, added)

            config.tagger = True
            with (
                patch.object(tagger_node, "has_tagger_packages", return_value=False),
                patch.object(tagger_node, "verify_tagger_installation"),
                patch.object(tagger_node, "run_install_command") as pip,
            ):
                result = setup_host.setup(config, self.project, asset_root=ASSETS)
            self.assertFalse(result.failures)
            pip.assert_called_once()
            self.assertIn("pip", pip.call_args.args[0])
            added.update(
                f"models/{asset.kind}/{asset.name}" for asset in assets.TAGGER_ASSETS
            )
            added.add(f"custom_nodes/{tagger_node.NODE_NAME}/__init__.py")
            self.assert_workspace("tagger installation", original, added)

            temporary = []

            def tag(workflow, _progress):
                file = state.INPUT / workflow["1"]["inputs"]["image"]
                self.assertTrue(file.name.startswith("telegram-"))
                self.assertEqual(file.read_bytes(), images[0].read_bytes())
                temporary.append(file)
                return {"prompt_id": "tag"}

            with (
                patch.object(tagger, "start_comfy"),
                patch.object(tagger, "run_workflow", side_effect=tag),
                patch.object(
                    tagger,
                    "request_json",
                    return_value={
                        "tag": {
                            "status": {"status_str": "success", "completed": True},
                            "outputs": {"3": {"text": ["test tags"]}},
                        }
                    },
                ),
            ):
                self.assertEqual(
                    tagger.describe(
                        images[0].read_bytes(), tagger.get_threshold(), progress
                    ),
                    "test tags",
                )
            self.assertEqual(len(temporary), 1)
            self.assertFalse(temporary[0].exists())
            self.assert_workspace("image tagging", original, added)

            self.workflow.write_bytes(
                test_repair.encoded(
                    test_repair.example(checkpoint="missing.ckpt", upscaler=None)
                )
            )
            self.calls.clear()
            self.begin()
            self.assertIn("missing.ckpt", self.text())
            self.tap("d")
            self.tap("w")
            self.assertEqual(self.used(), (assets.CHECKPOINT.name, []))
            added.add(f"models/{assets.CHECKPOINT.kind}/{assets.CHECKPOINT.name}")
            self.assert_workspace("missing-model repair", original, added)

        # Older test Pythons lack Path.walk, which the 3.13 installer uses for hashing.
        release_hashes = (
            nullcontext()
            if hasattr(Path, "walk")
            else patch.object(
                releases,
                "file_hashes",
                lambda directory: {
                    file.relative_to(directory)
                    .as_posix(): hashlib.sha256(file.read_bytes())
                    .hexdigest()
                    for file in directory.rglob("*")
                    if file.is_file() and file.name != ".complete"
                },
            )
        )
        with (
            release_hashes,
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.root),
                    "USERPROFILE": str(self.root),
                    "TELECHANT_HOME": str(self.project),
                },
            ),
            patch.object(releases, "find_uv", return_value=self.root / "fake-uv"),
            patch.object(releases, "build_environment"),
            patch.object(releases, "update_path", return_value=True),
            patch.object(update, "HOME", self.project),
            redirect_stdout(io.StringIO()),
        ):
            (self.project / releases.HOME_MARKER).write_text(
                releases.MARKER, encoding="ascii"
            )
            for version in ("initial", "updated"):
                archive = self.root / f"{version}.tar.gz"
                with tarfile.open(archive, "w:gz") as tar:
                    test_releases.InstallTest.add_file(tar, "release/bot.py", b"")
                    test_releases.InstallTest.add_file(
                        tar, "release/pyproject.toml", b""
                    )
                    test_releases.InstallTest.add_file(
                        tar, "release/version.txt", version.encode()
                    )
                    test_releases.InstallTest.add_file(
                        tar, "release/app/storage/data_files.py", b"DATA_FORMAT = 1\n"
                    )
                with patch.dict(os.environ, {"TELECHANT_SOURCE": str(archive)}):
                    action = releases.main if version == "initial" else update.main
                    self.assertEqual(action(), 0)
                current = releases.current_version(self.project)
                self.assertEqual(
                    (self.project / "versions" / current / "version.txt").read_text(),
                    version,
                )
                self.assert_workspace(version, original, added)
            launcher = releases.fixed_launcher()
            shutil.rmtree(self.project)
            launcher.unlink()
            self.assertFalse(self.project.exists() or launcher.exists())
            self.assert_workspace("uninstall", original, added)


if __name__ == "__main__":
    unittest.main()
