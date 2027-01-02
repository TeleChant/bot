"""Exercise Desktop attachment with synthetic installations and a local fake API."""

import io
import json
import os
import plistlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from contextlib import ExitStack, contextmanager, redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

import psutil
from PIL import Image, PngImagePlugin

from app.chat.bot import jobs as chat_jobs, messages
from app.chat.bot.panels import Panels
from app.chat.bot.settings_control import SettingsControl
from app.chat.sdxl_consent import SdxlConsent
from app.comfy import desktop, folders, jobs, models, process, state, tagger
from app.comfy.api import ComfyError
from app.comfy.comfy_launch import running_workspaces
from app.setup import comfy_screen, setup_host, startup_checks
from app.setup.repair import RepairNeeded
from app.setup.telegram_setup.host_run import failure_reason
from app.setup.telegram_setup.offers import Offers
from app.translations import LANGUAGES, translate
from app.workflow.canvas import HIRES_SWITCH, hires_node
from app.workflow.settings import workflow_works
from app.workflow.workflow_defaults import (
    TAGGER_WORKFLOW,
    UPSCALER_PLACEHOLDER,
    WIDGETS,
    WORKFLOW,
    find_node,
    get_widget,
    set_widget,
    upscale_loaders,
)
from tests.bot_files import agree_to_sdxl
from tests.guard import allow_port
from tests.process_helpers import kill_tree

SERVER = """
import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--port", type=int)
parser.add_argument("--catalog", type=Path)
args, _ = parser.parse_known_args()
history = {}
image = {"filename": "fake.png", "subfolder": "", "type": "output"}

class Engine(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        routes = {
            "/prompt": {"exec_info": {"queue_remaining": 0}},
            "/queue": {"queue_running": [], "queue_pending": []},
            "/system_stats": {"system": {"argv": sys.argv}},
            "/object_info": json.loads(args.catalog.read_text()),
            "/history/first": history,
        }
        if self.path.startswith("/view?"):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"fake generated image")
        elif self.path in routes:
            self.reply(routes[self.path])
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path != "/prompt":
            self.send_error(404)
            return
        graph = json.loads(
            self.rfile.read(int(self.headers["Content-Length"]))
        )["prompt"]
        if "nodes" in graph:
            assert any(node["type"] == "SaveImage" for node in graph["nodes"])
            assert not any(node["type"] == "UpscaleModelLoader" for node in graph["nodes"])
        history["first"] = {
            "status": {"status_str": "success", "completed": True},
            "outputs": {"3": {"text": ["sample tags"]}, "8": {"images": [image]}},
        }
        self.reply({"prompt_id": "first"})

    def reply(self, value):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(value).encode())

server = HTTPServer(("127.0.0.1", args.port), Engine)
print(json.dumps({"port": server.server_port, "pid": os.getpid()}), flush=True)
server.serve_forever()
"""


CLI_CLIENT = """
import argparse
import json
from pathlib import Path
from urllib.request import Request, urlopen

parser = argparse.ArgumentParser()
parser.add_argument("command", choices=["run"])
parser.add_argument("--workflow", type=Path, required=True)
parser.add_argument("--host", choices=["127.0.0.1"], required=True)
parser.add_argument("--port", type=int, required=True)
args, _ = parser.parse_known_args()
assert args.port != 8188
request = Request(
    f"http://{args.host}:{args.port}/prompt",
    json.dumps({"prompt": json.loads(args.workflow.read_bytes())}).encode(),
    {"Content-Type": "application/json"},
)
with urlopen(request, timeout=5) as response:
    print(json.dumps({"ok": True, "data": json.load(response)}))
"""


def model_node(field, *names):
    return {"input": {"required": {field: [list(names)]}}}


def catalog(extras):
    info = {"CheckpointLoaderSimple": model_node("ckpt_name", "synthetic.safetensors")}
    if extras:
        info.update(
            UpscaleModelLoader=model_node("model_name", "synthetic-upscaler.pth"),
            WDTagger={
                "input": {"required": {"image": ["IMAGE"], "threshold": ["FLOAT"]}},
                "output": ["STRING"],
            },
            PreviewAny={"input": {"required": {"source": ["*"]}}},
        )
    return info


def saved_graph(canvas):
    nodes = {node["id"]: node for node in canvas["nodes"]}
    graph = {
        str(key): {
            "class_type": node["type"],
            "inputs": {
                name: get_widget(node, name)
                for name in WIDGETS.get(node["type"], ())
                if name != "control_after_generate"
            },
        }
        for key, node in nodes.items()
    }
    for _, source, output, target, slot, *_ in canvas["links"]:
        name = nodes[target]["inputs"][slot]["name"]
        graph[str(target)]["inputs"][name] = [str(source), output]
    return graph


class DesktopTest(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.host = self.root / "TeleChant"
        self.host.mkdir()
        self.data = self.host / "data"
        self.data.mkdir()
        self.base = self.root / "Desktop data"
        self.input = self.base / "input"
        self.output = self.root / "Actual output"
        self.input.mkdir(parents=True)
        (self.base / "user").mkdir()
        self.output.mkdir()
        self.env = self.host / ".env"
        self.catalog_file = self.root / "object_info.json"
        self.registration = self.root / "config.json"
        self.registration.write_text(json.dumps({"basePath": str(self.base)}))
        self.installs = self.root / "installations.json"
        self.installs.write_text("[]")
        self.registry_files = desktop.registration_files.__wrapped__
        stack.enter_context(
            patch.object(
                desktop,
                "registration_files",
                return_value=(
                    (self.registration, ("basePath",)),
                    (self.installs, ("installPath", "adoptedBaseDir")),
                ),
            )
        )
        self.port = self.free_port()
        stack.enter_context(patch.dict(os.environ, {"LC_ALL": "en_US"}))
        stack.enter_context(
            patch.multiple(
                state,
                DATA=self.data,
                DIRECTORY=self.host,
                COMFY_DIR=self.host / "ComfyUI",
                COMFY_PORT=self.port,
                COMFY_ARGS=[],
                COMFY_FOLDERS=self.data / "comfy-folders.local.json",
                COMFY_STARTED=self.data / "comfy-process.local.json",
                COMFY_RUNNING=False,
                INPUT=self.host / "input",
                OUTPUT=self.host / "output",
                WORKFLOW=self.data / WORKFLOW,
                TAG_WORKFLOW=self.data / TAGGER_WORKFLOW,
                ROOMS_FILE=self.data / "rooms.json",
                COMFY_PROFILE=self.data / "launch-profile.local.json",
            )
        )
        stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(patch.object(psutil, "process_iter", return_value=[]))
        for module, names in (
            (comfy_screen, ("interpreter",)),
            (startup_checks, ("interpreter",)),
            (
                setup_host,
                (
                    "install_comfy",
                    "inspect_workspace",
                    "check_workspace_start",
                    "install_asset",
                    "install_tagger",
                ),
            ),
            (setup_host.gpus, ("query_gpus",)),
            (
                process,
                (
                    "select_launch",
                    "remember_process",
                    "answering_processes",
                ),
            ),
        ):
            for name in names:
                stack.enter_context(
                    patch.object(module, name, side_effect=AssertionError(name))
                )

    @staticmethod
    def free_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        assert port != 8188
        return str(port)

    def layout(self, *, modern=False):
        if modern:
            wrapper = self.root / "Managed Build"
            source = wrapper / "ComfyUI"
            self.installs.write_text(json.dumps([{"installPath": str(wrapper)}]))
        else:
            source = self.root / "ComfyUI.app/Contents/Resources/ComfyUI"
        source.mkdir(parents=True)
        if modern:
            (source / "user").mkdir()
        else:
            source.with_name("app.asar").touch()
        (source / "main.py").write_text(SERVER)
        (source / "comfyui_version.py").write_text('__version__ = "0.19.0"\n')
        return source

    @contextmanager
    def server(
        self,
        source,
        *,
        extras=False,
        report_folder=None,
        modern=False,
        redirect=False,
        folder_args=(),
    ):
        self.catalog_file.write_text(json.dumps(catalog(extras)))
        cwd = source.parent if modern else source
        cmd = [
            sys.executable,
            str((source / "main.py").relative_to(cwd)),
            "--port",
            self.port,
            "--catalog",
            str(self.catalog_file),
            "--output-directory",
            str(report_folder or self.output),
        ]
        if modern:
            cmd.extend(("--input-directory", str(self.input)))
        else:
            cmd.extend(("--base-directory", str(self.base)))
        cmd.extend(folder_args)
        if redirect:
            cmd = [
                sys.executable,
                "-c",
                "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))",
                *cmd,
            ]
        with subprocess.Popen(cmd, cwd=cwd, text=True, stdout=subprocess.PIPE) as child:
            try:
                readiness = json.loads(child.stdout.readline())
                self.assertEqual(str(readiness["port"]), self.port)
                parent = psutil.Process(child.pid)
                listener = psutil.Process(readiness["pid"])
                self.assertIn(listener, [parent, *parent.children(recursive=True)])
                if redirect:
                    self.assertNotEqual(listener, parent)
                with (
                    patch.object(psutil, "process_iter", return_value=[listener]),
                    allow_port(self.port, pid=listener.pid),
                ):
                    yield child
            finally:
                kill_tree(child)

    def menu(self, actions, *, setup=False, port=None):
        notes = []
        choices = iter(actions)

        def page(screen, *_args, **_kwargs):
            notes.append(screen)
            choice = next(choices)
            if choice == "running":
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    found = [
                        key for key, _ in screen.options() if isinstance(key, tuple)
                    ]
                    if found:
                        return found[0]
                    time.sleep(0.01)
                self.fail("Desktop listener did not appear")
            return choice(screen) if callable(choice) else choice

        with ExitStack() as stack:

            def tracked_thread(*args, **kwargs):
                worker = threading.Thread(*args, **kwargs)
                stack.callback(worker.join)
                return worker

            stack.enter_context(
                patch.object(comfy_screen, "run_page", side_effect=page)
            )
            stack.enter_context(
                patch.object(
                    comfy_screen, "threading", Namespace(Thread=tracked_thread)
                )
            )
            result = comfy_screen.choose_comfy(
                self.host,
                state.COMFY_DIR,
                port or self.free_port(),
                "en",
                (None, lambda: None),
                self.env.read_bytes() if self.env.exists() else None,
                setup=setup,
                external=False,
                revisit=True,
                stop=Mock(),
                owns_port=Mock(return_value=False),
                data=self.data,
            )
        return result, notes

    def configure(self, source, *, base=None):
        base = base or self.base
        values = {
            "COMFYUI_DIR": str(source),
            "COMFYUI_PORT": self.port,
            desktop.SETTING: "1",
            desktop.FOLDER_SETTING: json.dumps(
                [
                    str(source),
                    self.port,
                    str(self.input),
                    str(self.output),
                    str(base),
                    str(base / "user"),
                ]
            ),
        }
        setup_host.write_env(self.env, None, values)
        folders.apply_setup_config(values, None)

    def setup_args(self, source, repairs=None):
        return Namespace(
            workspace=source,
            files=self.data,
            yes=True,
            checkpoint=None,
            upscale=True,
            tagger=True,
            repairs=repairs,
        )

    def test_running_choice_uses_actual_listener_port_and_output(self):
        for modern in (False, True):
            with self.subTest(modern=modern):
                source = self.layout(modern=modern)
                base = source if modern else self.base
                with self.server(source, modern=modern, redirect=modern):
                    found = []
                    running_workspaces(time.monotonic() + 2, found)
                    self.assertEqual(found, [(source, self.port)])
                    (saved, updates), pages = self.menu(["running", "yes"])
                    self.assertEqual(saved, self.env.read_bytes())
                    self.assertEqual(
                        updates,
                        {
                            "COMFYUI_DIR": str(source),
                            "COMFYUI_PORT": self.port,
                            desktop.SETTING: "1",
                            desktop.FOLDER_SETTING: json.dumps(
                                [
                                    str(source),
                                    self.port,
                                    str(self.input),
                                    str(self.output),
                                    str(base),
                                    str(base / "user"),
                                ]
                            ),
                        },
                    )
                    self.assertEqual(pages[-1].confirmation.output, self.output)
                    self.assertFalse(state.COMFY_FOLDERS.exists())
                self.env.unlink()

    def test_paste_or_picker_always_redirects_desktop_folders(self):
        source = self.layout()
        for path in (
            source,
            source.parents[2],
            self.base,
            self.layout(modern=True).parent,
        ):
            for picker in (False, True):
                with self.subTest(path=path, picker=picker):
                    actions = (
                        ["folder", False] if picker else ["path", str(path), False]
                    )
                    with (
                        patch.object(psutil, "process_iter", return_value=[]),
                        patch.object(
                            comfy_screen, "picker_command", return_value="fixture"
                        ),
                        patch.object(
                            comfy_screen, "picked_path", return_value=str(path)
                        ),
                    ):
                        result, pages = self.menu(actions)
                    self.assertFalse(result)
                    self.assertIn(
                        translate("en", desktop.OPEN_DESKTOP),
                        " ".join(pages[-1].plain.split()),
                    )
                    self.assertFalse(self.env.exists())
        other = self.root / "Other.app/Contents/Resources/ComfyUI"
        other.mkdir(parents=True)
        other.with_name("app.asar").touch()
        self.assertFalse(desktop.desktop_folder(other))
        (self.base / ".comfyui-desktop-2").touch()
        with patch.object(desktop, "registration_files", return_value=()):
            self.assertTrue(desktop.desktop_folder(self.base))
        with self.assertRaisesRegex(desktop.DesktopError, desktop.OPEN_DESKTOP):
            setup_host.setup(self.setup_args(source), self.host)

    def test_windows_packaged_desktop_listener_selection(self):
        source = self.root / "Windows Desktop/resources/ComfyUI"
        source.mkdir(parents=True)
        (source / "main.py").write_text(SERVER)
        source.with_name("app.asar").touch()
        (source.parents[1] / "ComfyUI.exe").touch()
        with (
            patch.object(desktop.platform, "system", return_value="Windows"),
            self.server(source),
        ):
            (_, updates), _ = self.menu(["running", "yes"])
            self.assertTrue(folders.apply_setup_config(updates, None))
            instance = folders.verify_desktop()
            self.assertEqual(instance.selection.workspace, source)
            self.assertEqual(instance.selection.port, self.port)
            self.assertEqual(instance.selection.base, self.base)
            self.assertEqual(instance.selection.user, self.base / "user")
            self.assertEqual(instance.folders, (self.input, self.output))

    def test_desktop_confirmation_displays_paths_before_back_or_failed_save(self):
        source = self.layout()

        def inspect(page, decision):
            self.assertFalse(self.env.exists())
            with patch.object(comfy_screen.Path, "home", return_value=self.root):
                lines = page.small_confirmation(120, 30)
            for path in (
                self.base,
                self.base / "user",
                self.input,
                self.output,
            ):
                self.assertIn(str(Path("~") / path.relative_to(self.root)), lines)
            shortened_source = Path("~") / source.relative_to(self.root)
            self.assertIn(f"{shortened_source} ({self.port})", lines)
            self.assertNotIn(str(self.root), "\n".join(lines))
            for key in (
                "host_comfy_desktop_base",
                "host_comfy_desktop_user",
                "host_comfy_desktop_input",
                "host_comfy_output",
            ):
                self.assertIn(translate("en", key), lines)
            return decision

        def remove_user(page):
            inspect(page, "yes")
            (self.base / "user").rmdir()
            return "yes"

        with self.server(source):
            result, _ = self.menu(["running", lambda page: inspect(page, False), False])
            self.assertFalse(result)
            self.assertFalse(self.env.exists())
            with patch.object(comfy_screen, "write_env", side_effect=OSError):
                result, _ = self.menu(
                    ["running", lambda page: inspect(page, "yes"), False]
                )
            self.assertFalse(result)
            self.assertFalse(self.env.exists())
            result, pages = self.menu(["running", remove_user, False])
            self.assertFalse(result)
            self.assertFalse(self.env.exists())
            self.assertIn(
                translate("en", desktop.OPEN_DESKTOP),
                " ".join(pages[-1].plain.split()),
            )

    def test_macos_package_identity_and_exact_user_data(self):
        with (
            patch.object(desktop.Path, "home", return_value=self.root),
            patch.object(desktop.platform, "system", return_value="Darwin"),
            patch.object(desktop, "registration_files", new=self.registry_files),
        ):
            locations = self.root / "Library/Application Support"
            packaged = locations / "Comfy Desktop"
            developer = locations / "comfyui-desktop-2"
            legacy = locations / "ComfyUI"
            wrapper = self.root / "Imported workspace"
            source = wrapper / "ComfyUI"
            source.mkdir(parents=True)
            (source / "user").mkdir()
            (source / "main.py").write_text(SERVER)
            adopted = self.root / "Adopted base"
            adopted.mkdir()
            for path in (packaged, developer, legacy):
                path.mkdir(parents=True)
            (packaged / "installations.json").write_text(
                json.dumps([{"installPath": str(wrapper)}])
            )
            (developer / "installations.json").write_text(
                json.dumps([{"adoptedBaseDir": str(adopted)}])
            )
            (legacy / "config.json").write_text(
                json.dumps({"basePath": str(self.base)})
            )
            bundle = self.root / "Comfy Desktop.app"
            resources = bundle / "Contents/Resources"
            resources.mkdir(parents=True)
            (resources / "app.asar").touch()
            plist = resources.parent / "Info.plist"
            for identifier in desktop.MAC_BUNDLE_IDS:
                plist.write_bytes(plistlib.dumps({"CFBundleIdentifier": identifier}))
                self.assertTrue(desktop.desktop_folder(bundle))
            for path in (
                bundle,
                packaged,
                developer,
                source,
                wrapper,
                adopted,
                self.base,
            ):
                for literal in (False, True):
                    with self.subTest(path=path, literal=literal):
                        with self.assertRaisesRegex(
                            comfy_screen.ChoiceError, desktop.OPEN_DESKTOP
                        ):
                            comfy_screen.entered_workspace(str(path), literal=literal)
            with patch.object(state, "COMFY_DIR", source):
                self.assertTrue(state.desktop_mode())
                with self.assertRaisesRegex(ComfyError, desktop.OPEN_DESKTOP):
                    process.ensure_comfy()
            with self.server(source, modern=True):
                (_, updates), _ = self.menu(["running", "yes"])
                self.assertEqual(updates[desktop.SETTING], "1")
                self.assertEqual(updates["COMFYUI_DIR"], str(source))

            plist.write_bytes(
                plistlib.dumps({"CFBundleIdentifier": "org.example.other"})
            )
            self.assertFalse(desktop.desktop_folder(bundle))
            plist.write_bytes(b"x" * (desktop.METADATA_LIMIT + 1))
            self.assertFalse(desktop.desktop_folder(bundle))

    def test_refuses_resource_folder_and_wrong_instance(self):
        source = self.layout()
        bad = source / "output"
        bad.mkdir()
        for invalid in (bad, Path("output")):
            with (
                self.subTest(output=invalid),
                self.server(source, report_folder=invalid),
                self.assertRaisesRegex(desktop.DesktopError, desktop.OPEN_DESKTOP),
            ):
                desktop.running_desktop(source, self.port)
        other = self.layout(modern=True)
        with self.server(other, modern=True):
            self.configure(source)
            with self.assertRaisesRegex(ComfyError, "comfy_other_workspace"):
                process.ensure_comfy()
            with self.assertRaisesRegex(desktop.DesktopError, "comfy_other_workspace"):
                setup_host.setup(self.setup_args(source), self.host, preview=True)
            self.assertIsNone(process.comfy_queue())
            self.assertFalse(state.COMFY_FOLDERS.exists())

    def test_rechecks_before_saving_and_when_closed(self):
        source = self.layout()
        with self.server(source) as child:

            def close(_page):
                kill_tree(child)
                return "yes"

            result, pages = self.menu(["running", close, False])
            self.assertFalse(result)
            self.assertIn(
                translate("en", desktop.OPEN_DESKTOP), " ".join(pages[-1].plain.split())
            )
            self.assertFalse(self.env.exists())
        self.configure(source)
        for function in (
            process.ensure_comfy,
            process.stop_comfy,
            lambda: process.restart_comfy(Mock(), Mock()),
        ):
            with self.assertRaisesRegex(ComfyError, desktop.OPEN_DESKTOP):
                function()
        self.assertTrue(
            any(
                translate("en", desktop.OPEN_DESKTOP) in line
                for line in startup_checks.startup_issues("new")
            )
        )
        with self.assertRaisesRegex(desktop.DesktopError, desktop.OPEN_DESKTOP):
            setup_host.setup(self.setup_args(source), self.host)
        self.assertIsNone(process.own_comfy())

    def test_restarted_listener_cannot_change_approved_folders(self):
        source = self.layout()
        alternate = self.root / "Other output"
        alternate.mkdir()
        image = {"filename": "fake.png", "subfolder": "", "type": "output"}
        content = b"fake generated image"
        for directory in (self.output, alternate):
            (directory / image["filename"]).write_bytes(content)
        with self.server(source):
            (_, updates), _ = self.menu(["running", "yes"])
            folders.apply_setup_config(updates, None)
        self.assertEqual(folders.configured_folders(), (self.input, self.output))
        with self.server(source):
            process.ensure_comfy()
        with self.server(source, report_folder=alternate):
            for verify in (
                process.check_comfy_workspace,
                process.ensure_comfy,
                lambda: process.start_comfy(Mock()),
            ):
                with self.assertRaisesRegex(ComfyError, desktop.OPEN_DESKTOP):
                    verify()
            self.assertIsNone(process.comfy_queue())
            self.assertIsNone(jobs.matching_render_path(image, content))
            with self.assertRaisesRegex(ComfyError, desktop.OPEN_DESKTOP):
                jobs.fetch_render_image(image, Mock())
            with self.assertRaisesRegex(desktop.DesktopError, desktop.OPEN_DESKTOP):
                setup_host.setup(self.setup_args(source), self.host, preview=True)

            original = self.env.read_bytes()
            with patch.object(comfy_screen, "write_env", side_effect=OSError):
                result, _ = self.menu(["running", "yes", False])
            self.assertFalse(result)
            self.assertEqual(self.env.read_bytes(), original)
            self.assertEqual((state.INPUT, state.OUTPUT), (self.input, self.output))
            self.assertIsNone(process.comfy_queue())

            (saved, updates), _ = self.menu(["running", "yes"])
            self.assertEqual(saved, self.env.read_bytes())
            self.assertTrue(folders.apply_setup_config(updates, None))
            process.check_comfy_workspace()
            self.assertEqual((state.INPUT, state.OUTPUT), (self.input, alternate))
            self.assertEqual(
                jobs.matching_render_path(image, content), alternate / image["filename"]
            )
            with patch.dict(os.environ):
                for key in updates:
                    os.environ.pop(key)
                setup_host.setup(self.setup_args(source), self.host, preview=True)
            self.assertFalse(state.COMFY_FOLDERS.exists())

    def test_restarted_listener_requires_reselection_for_either_root(self):
        source = self.layout(modern=True)
        other_base = self.root / "Other Desktop data"
        other_user = self.root / "Other Desktop user"
        other_base.mkdir()
        other_user.mkdir()
        registry = self.registration.read_bytes(), self.installs.read_bytes()

        def launch(base, user):
            return self.server(
                source,
                modern=True,
                folder_args=("--base-dir", str(base), f"--user-directory={user}"),
            )

        user = self.base / "user"
        for base_change in (True, False):
            with self.subTest(base_change=base_change):
                with launch(self.base, user):
                    (_, updates), _ = self.menu(["running", "yes"])
                    self.assertTrue(folders.apply_setup_config(updates, None))
                original = self.env.read_bytes()
                approved = os.environ[desktop.FOLDER_SETTING]

                base, profile = (
                    (other_base, user) if base_change else (self.base, other_user)
                )
                with launch(base, profile):
                    instance = desktop.running_desktop(source, self.port)
                    self.assertEqual(instance.folders, (self.input, self.output))
                    self.assertEqual(
                        (instance.selection.base, instance.selection.user),
                        (base, profile),
                    )
                    for verify in (process.ensure_comfy, process.check_comfy_workspace):
                        with self.assertRaisesRegex(
                            ComfyError, f"^{desktop.OPEN_DESKTOP}$"
                        ):
                            verify()
                    with self.assertRaisesRegex(
                        desktop.DesktopError, f"^{desktop.OPEN_DESKTOP}$"
                    ):
                        setup_host.setup(
                            self.setup_args(source), self.host, preview=True
                        )

                    with patch.object(comfy_screen, "write_env", side_effect=OSError):
                        result, _ = self.menu(["running", "yes", False])
                    self.assertFalse(result)
                    self.assertEqual(self.env.read_bytes(), original)
                    self.assertEqual(os.environ[desktop.FOLDER_SETTING], approved)
                    self.assertEqual(
                        (state.INPUT, state.OUTPUT), (self.input, self.output)
                    )

                    (_, updates), _ = self.menu(["running", "yes"])
                    self.assertTrue(folders.apply_setup_config(updates, None))
                    self.assertEqual(
                        folders.verify_desktop().selection, instance.selection
                    )
                    process.check_comfy_workspace()
                    setup_host.setup(self.setup_args(source), self.host, preview=True)
        self.assertEqual(
            (self.registration.read_bytes(), self.installs.read_bytes()), registry
        )

    def test_equivalent_roots_and_catalog_change_keep_selection(self):
        source = self.layout(modern=True)
        with self.server(source, modern=True):
            (_, updates), _ = self.menu(["running", "yes"])
            self.assertTrue(folders.apply_setup_config(updates, None))
            initial = folders.verify_desktop()
            initial_catalog = initial.catalog()
            self.assertEqual(initial.selection.base, source)
            self.assertEqual(initial.selection.user, source / "user")

        with self.server(
            source,
            modern=True,
            folder_args=(
                f"--base-directory={source}/../{source.name}",
                "--user-dir",
                str(source / "user/../user"),
            ),
        ):
            process.ensure_comfy()
            restarted = folders.verify_desktop()
            self.assertNotEqual(restarted.process, initial.process)
            self.assertEqual(restarted.selection, initial.selection)
            self.assertEqual(restarted.catalog(), initial_catalog)
            setup_host.recheck_desktop_setup(initial, initial_catalog)

            updated_catalog = catalog(False)
            updated_catalog["CheckpointLoaderSimple"] = model_node(
                "ckpt_name", "different.safetensors"
            )
            self.catalog_file.write_text(json.dumps(updated_catalog))
            process.check_comfy_workspace()
            self.assertEqual(folders.verify_desktop().catalog(), updated_catalog)
            setup_host.setup(self.setup_args(source), self.host, preview=True)

    def test_invalid_desktop_roots_are_unverified(self):
        source = self.layout(modern=True)
        self.configure(source, base=source)
        original = self.env.read_bytes()
        for args in (
            ("--base-directory", "relative"),
            ("--base-directory", str(self.root / "Missing base")),
            ("--user-directory", "relative"),
            ("--user-directory", str(source / "main.py")),
            (f"--user-dir={self.root / 'Missing user'}",),
            ("--user-directory", ""),
            ("--user-directory",),
        ):
            with (
                self.subTest(args=args),
                self.server(source, modern=True, folder_args=args),
            ):
                with self.assertRaisesRegex(ComfyError, f"^{desktop.OPEN_DESKTOP}$"):
                    folders.verify_desktop()
                self.assertEqual(self.env.read_bytes(), original)

    def test_missing_upscaler_only_blocks_jobs_that_use_it(self):
        source = self.layout()
        with self.server(source, extras=True):
            self.configure(source)
            setup_host.setup(self.setup_args(source), self.host)
        saved = state.WORKFLOW.read_bytes()
        args = self.setup_args(
            source,
            repairs=Namespace(
                works=workflow_works,
                expected=True,
                chosen=None,
                tagger_works=lambda: True,
            ),
        )
        with self.server(source):
            progress = Mock(tr=lambda key: key)
            basic = models.load_workflow()
            switch = hires_node(basic, HIRES_SWITCH)
            self.assertIs(get_widget(switch, "switch"), False)
            self.render_basic(basic)
            self.assertFalse(upscale_loaders(basic))
            self.assertTrue(workflow_works(basic))
            self.assertEqual(
                set(setup_host.setup(args, self.host, preview=True).failures),
                {"Upscaler", "WDTagger"},
            )

            hires = models.load_workflow()
            set_widget(hires_node(hires, HIRES_SWITCH), "switch", True)
            explicit = {
                "1": {
                    "class_type": "UpscaleModelLoader",
                    "inputs": {"model_name": "synthetic-upscaler.pth"},
                }
            }
            custom = models.load_workflow()
            # Use another switch ID, so this is outside the recognized branch.
            switch = hires_node(custom, HIRES_SWITCH)
            switch["id"] = 1008
            for link in custom["links"]:
                for slot in (1, 3):
                    if link[slot] == HIRES_SWITCH:
                        link[slot] = switch["id"]
            for workflow in (hires, explicit, custom):
                with self.assertRaisesRegex(ComfyError, "setup_desktop_option"):
                    models.use_available_models(workflow, progress)
        self.assertEqual(state.WORKFLOW.read_bytes(), saved)

    def test_telegram_desktop_status_and_tagger_guidance(self):
        source = self.layout()
        self.configure(source)
        for language in LANGUAGES:
            group = Mock(tr=lambda key, **values: translate(language, key, **values))
            status_text, keyboard = Panels.status_view(group)
            self.assertEqual(status_text, group.tr(desktop.OPEN_DESKTOP))
            self.assertEqual(
                [item["callback_data"] for row in keyboard for item in row],
                ["power:refresh"],
            )
            group.desktop_power_notice = lambda: Panels.desktop_power_notice(group)
            self.assertEqual(Panels.launch_view(group), (status_text, []))

        with self.server(source):
            args = self.setup_args(source)
            args.upscale = False
            plan = setup_host.setup(args, self.host)
            group.image_id.return_value = "fixture-image"
            group.is_control_topic.return_value = False
            group.is_settings_reply.return_value = False
            group.tagger_unavailable.side_effect = (
                lambda: SettingsControl.tagger_unavailable(group)
            )
            group.is_jobs_topic.return_value = False
            group.room_of.return_value = None
            group.handle_topic_input.return_value = False
            message = {"chat": {"id": -123}, "from": {"id": 12}, "message_id": 34}
            for language in LANGUAGES:
                with patch.object(messages, "telegram_request") as request:
                    messages.Messages.handle_message(group, message, None)
                expected = translate(
                    language, "setup_desktop_option", option=desktop.DESKTOP_TAGGER
                )
                self.assertEqual(request.call_args.args[2]["text"], expected)
            offers = Mock()
            offers.follows_restart.return_value = False
            offers.offers = {"fixture": Namespace(restart=None)}
            offers.offer.return_value = "fixture"
            start = Namespace(quiet=True, restart=None, choice=0)
            Offers.show_offer(offers, start, plan)
            offers.show_choice.assert_called_once_with("fixture", 0)

    def render_basic(self, workflow, *, submitted=None):
        shim = self.host / "fixture-cli.py"
        shim.write_text(CLI_CLIENT)
        popen = subprocess.Popen

        def run_cli(argv, **kwargs):
            self.assertEqual(
                argv[:4], ["fixture-cli", "--skip-prompt", "--here", "run"]
            )
            self.assertEqual(argv[argv.index("--port") + 1], self.port)
            self.assertEqual(kwargs["cwd"], self.host)
            if submitted is not None:
                submitted.append(
                    json.loads(Path(argv[argv.index("--workflow") + 1]).read_bytes())
                )
            return popen([sys.executable, shim, *argv[3:]], **kwargs)

        progress = Mock(on_workflow=None)
        with (
            patch.object(state, "COMFY_CLI", "fixture-cli"),
            patch.object(process.subprocess, "Popen", side_effect=run_cli) as cli,
        ):
            with self.assertRaisesRegex(ComfyError, desktop.OPEN_DESKTOP):
                process.comfy("--json", "launch")
            ((image, _),) = jobs.render(workflow, progress)
            self.assertEqual(
                jobs.fetch_render_image(image, progress), b"fake generated image"
            )
            cli.assert_called_once()

    def test_saved_api_callback_preserves_ordinary_render_and_selected_upscaler(self):
        source = self.layout()
        path = self.output / "saved.png"
        submitted = []
        group = Mock(tr=lambda key, **values: translate("en", key, **values))
        group.is_control_topic.return_value = False
        group.topic_sessions.sessions = {}
        group.image_file.return_value = path
        group.upscale_selection.return_value = (None, None)
        agree_to_sdxl(self.data, 12)
        group.sdxl_consent = SdxlConsent(self.data / "sdxl-consent.local.json")
        group.handle_image.side_effect = lambda *args: chat_jobs.Jobs.handle_image(
            group, *args
        )
        group.queue_render.side_effect = (
            lambda reply, workflow, **kwargs: self.render_basic(
                workflow, submitted=submitted
            )
        )

        def press(graph, action="again"):
            metadata = PngImagePlugin.PngInfo()
            metadata.add_text("prompt", json.dumps(graph))
            Image.new("RGB", (8, 8)).save(path, pnginfo=metadata)
            saved_png = path.read_bytes()
            data = f"{action}:{path.name}"
            try:
                with patch.object(messages, "telegram_request"):
                    messages.Messages.handle_callback(
                        group,
                        {
                            "id": "fixture-callback",
                            "from": {"id": 12},
                            "data": data,
                            "message": {
                                "message_id": 1,
                                "chat": {"id": -123},
                                "reply_markup": {
                                    "inline_keyboard": [[{"callback_data": data}]]
                                },
                            },
                        },
                    )
            finally:
                self.assertEqual(path.read_bytes(), saved_png)
                self.assertEqual(state.WORKFLOW.read_bytes(), original)

        with self.server(source, extras=True):
            self.configure(source)
            setup_host.setup(self.setup_args(source), self.host)
            original = state.WORKFLOW.read_bytes()
            direct = models.load_workflow()
            set_widget(hires_node(direct, HIRES_SWITCH), "switch", True)
            (loader,) = upscale_loaders(direct)
            set_widget(loader, "model_name", "selected.pth")
            with self.assertRaisesRegex(ComfyError, "^setup_desktop_option$"):
                self.render_basic(direct, submitted=submitted)
            self.assertEqual(submitted, [])
            self.assertEqual(get_widget(loader, "model_name"), "selected.pth")
            set_widget(loader, "model_name", UPSCALER_PLACEHOLDER)
            models.use_available_models(direct, Mock(tr=lambda key, **values: key))
            self.assertEqual(get_widget(loader, "model_name"), "synthetic-upscaler.pth")

            ordinary = saved_graph(models.load_workflow())
            ordinary["101"]["inputs"]["model_name"] = "selected.pth"
            ordinary["200"] = {
                "class_type": "SaveImage",
                "inputs": {"images": ["8", 0]},
            }
            enabled = deepcopy(ordinary)
            enabled[str(HIRES_SWITCH)]["inputs"]["switch"] = True
            shared = deepcopy(ordinary)
            shared["201"] = {
                "class_type": "PreviewImage",
                "inputs": {"images": ["107", 0]},
            }
            unverifiable = deepcopy(ordinary)
            unverifiable[str(HIRES_SWITCH)]["inputs"]["switch"] = 0

            press(enabled)
            self.assertEqual(
                submitted.pop()["101"]["inputs"]["model_name"], "synthetic-upscaler.pth"
            )

            group.upscale_selection.return_value = ("selected.pth", None)
            press(ordinary)
            [render] = submitted
            self.assertEqual(render["11"]["inputs"]["image"], ["8", 0])
            self.assertEqual(render["200"], ordinary["200"])
            self.assertEqual(render["8"], ordinary["8"])
            self.assertFalse(set(map(str, range(101, 109))) & render.keys())

            for graph in (enabled, shared, unverifiable):
                with self.assertRaisesRegex(ComfyError, "^setup_desktop_option$"):
                    press(graph)
                self.assertEqual(len(submitted), 1)

            with self.assertRaisesRegex(ComfyError, "^setup_desktop_option$"):
                press(ordinary, action="hires")
            self.assertEqual(len(submitted), 1)

            available = catalog(True)
            available["UpscaleModelLoader"] = model_node(
                "model_name", "synthetic-upscaler.pth", "selected.pth"
            )
            self.catalog_file.write_text(json.dumps(available))
            press(enabled)
            self.assertEqual(
                submitted[-1]["101"]["inputs"]["model_name"], "selected.pth"
            )
            self.assertIs(submitted[-1][str(HIRES_SWITCH)]["inputs"]["switch"], True)

            independent = deepcopy(ordinary)
            independent["101"]["inputs"]["model_name"] = "missing-optional.pth"
            independent.update(
                {
                    "201": {
                        "class_type": "PreviewImage",
                        "inputs": {"images": ["202", 0]},
                    },
                    "202": {
                        "class_type": "ImageUpscaleWithModel",
                        "inputs": {"image": ["8", 0], "upscale_model": ["203", 0]},
                    },
                    "203": {
                        "class_type": "UpscaleModelLoader",
                        "inputs": {"model_name": "selected.pth"},
                    },
                    "204": {
                        "class_type": "UpscaleModelLoader",
                        "inputs": {"model_name": "unused-missing.pth"},
                    },
                }
            )
            group.upscale_selection.return_value = ("missing-optional.pth", None)
            press(independent)
            self.assertNotIn("101", submitted[-1])
            for key in ("201", "202", "203", "204"):
                self.assertEqual(submitted[-1][key], independent[key])

            independent["203"]["inputs"]["model_name"] = "missing-required.pth"
            with self.assertRaisesRegex(ComfyError, "^setup_desktop_option$"):
                press(independent)
            self.assertEqual(len(submitted), 3)

    def test_setup_and_first_basic_render_with_missing_extras(self):
        source = self.layout()
        with self.server(source) as child:
            self.configure(source)
            managed = {p: p.read_bytes() for p in source.rglob("*") if p.is_file()}
            args = self.setup_args(source)
            plan = setup_host.setup(args, self.host, preview=True)
            self.assertFalse(state.WORKFLOW.exists())
            self.assertEqual(set(plan.failures), {"Upscaler", "WDTagger"})
            for name, error in plan.failures.items():
                key, values = failure_reason(error)
                self.assertEqual(key, "setup_desktop_option")
                self.assertEqual(
                    values["option"],
                    desktop.DESKTOP_TAGGER if name == "WDTagger" else name,
                )
                self.assertIn("Desktop", translate("en", key, **values))

            setup_host.setup(args, self.host)
            workflow = json.loads(state.WORKFLOW.read_bytes())
            self.assertTrue(workflow_works(workflow))
            self.assertEqual(
                get_widget(find_node(workflow, "CheckpointLoaderSimple"), "ckpt_name"),
                "synthetic.safetensors",
            )
            self.assertEqual(upscale_loaders(workflow), [])
            self.assertFalse(state.TAG_WORKFLOW.exists())

            self.render_basic(workflow)

            self.assertEqual(state.INPUT, self.input)
            self.assertEqual(state.OUTPUT, self.output)
            self.assertIsNone(process.own_comfy())
            self.assertFalse(state.COMFY_STARTED.exists())
            self.assertIsNone(child.poll())
            group = Mock(tr=lambda key: translate("en", key))
            group.desktop_power_notice = lambda: Panels.desktop_power_notice(group)
            for value in ("on", "off"):
                Panels.handle_power(group, value)
                self.assertIn(
                    "close ComfyUI Desktop", group.send_room.call_args.args[1]["text"]
                )
            self.assertFalse(process.stop_owned_comfy({"pid": child.pid}))
            self.assertEqual(
                managed, {p: p.read_bytes() for p in source.rglob("*") if p.is_file()}
            )
            self.assertEqual(set(self.base.iterdir()), {self.input, self.base / "user"})
            self.assertEqual(list(self.input.iterdir()), [])

    def test_existing_options_and_workflow_repair_only_write_telechant(self):
        source = self.layout(modern=True)
        with self.server(source, modern=True, extras=True):
            self.configure(source, base=source)
            args = self.setup_args(source)
            saved = self.env.read_bytes()
            result = setup_host.setup(args, self.host)
            self.assertFalse(result.failures)
            workflow = json.loads(state.WORKFLOW.read_bytes())
            self.assertEqual(
                get_widget(upscale_loaders(workflow)[0], "model_name"),
                "synthetic-upscaler.pth",
            )
            self.assertTrue(state.TAG_WORKFLOW.exists())
            self.assertIsNone(tagger.tagger_readiness())
            self.assertTrue(tagger.tagger_loaded())

            state.WORKFLOW.unlink()
            args.repairs = Namespace(
                works=workflow_works,
                expected=True,
                chosen=None,
                model=None,
                authorize=Mock(),
                tagger_works=lambda: True,
            )
            with self.assertRaises(RepairNeeded) as raised:
                setup_host.setup(args, self.host, preview=True)
            args.repairs.chosen = raised.exception.repair
            args.repairs.model = "synthetic.safetensors"
            self.assertIsNone(args.repairs.chosen.asset)
            setup_host.setup(args, self.host)
            args.repairs.authorize.assert_called_once()
            self.assertTrue(state.WORKFLOW.exists())
            self.assertEqual(self.env.read_bytes(), saved)
