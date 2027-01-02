"""Run the public comfy CLI against a local, read-only synthetic catalog."""

import json
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

from app.comfy import comfy_launch, state
from app.setup.engine import isolated_install_environment


@contextmanager
def read_only_server(case, responses):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(("GET", self.path))
            if self.path not in responses:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(responses[self.path]).encode("utf-8"))

        def do_POST(self):
            calls.append(("POST", self.path))
            self.send_error(400)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        case.assertNotEqual(server.server_port, 8188)
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield str(server.server_port), calls
        finally:
            server.shutdown()
            thread.join()
    case.assertFalse(any(method == "POST" for method, _ in calls), calls)


@contextmanager
def catalog_server(case, workspace, catalog, *, extra=None):
    comfy = Path(sys.executable).with_name(state._COMFY_NAME)
    if not comfy.is_file():
        case.skipTest("The test interpreter has no local comfy executable")
    workspace.mkdir(exist_ok=True)
    for name in ("main.py", "nodes.py"):
        (workspace / name).touch()
    for name in ("comfy", "comfy_extras", "comfy_api"):
        (workspace / name).mkdir(exist_ok=True)
    profile = workspace.parent / "preview-profile"
    profile.mkdir(exist_ok=True)
    env = isolated_install_environment(profile, profile)
    env["COMFY_WHERE"] = "cloud"
    with (
        read_only_server(case, {"/object_info": catalog, **(extra or {})}) as (
            port,
            calls,
        ),
        patch.dict("os.environ", env, clear=True),
        patch.object(
            comfy_launch,
            "listener_process",
            return_value=SimpleNamespace(
                pid=123,
                create_time=lambda: 1.0,
                is_running=lambda: True,
                cmdline=lambda: ["python", str(workspace / "main.py")],
            ),
        ),
        patch.multiple(
            state,
            COMFY_CLI=comfy,
            COMFY_DIR=workspace,
            COMFY_PORT=port,
            COMFY_HOST="127.0.0.1",
            COMFY_LISTENER=SimpleNamespace(main=lambda _: workspace / "main.py"),
        ),
    ):
        yield calls
