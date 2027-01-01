"""Select a ComfyUI launch plan for the local installation."""

import argparse
import hashlib
import json
import logging
import os
import platform
import shlex
import subprocess
import time
from configparser import ConfigParser, Error as ConfigParserError
from dataclasses import dataclass, field, replace
from http.client import HTTPConnection, HTTPException
from pathlib import Path

import psutil  # Installed by comfy-cli.

from app.setup import gpus
from app.storage.files import write_file, write_json

DEFAULT_ARGS = "--listen 127.0.0.1 --preview-method auto"
DEFAULT_PORT = "8188"
LOCAL_HOST = "127.0.0.1"
FOLDERS = "comfy-folders.local.json"
PROFILE_LABELS = {
    "auto": "launch_auto",
    "mac": "launch_mac",
    "amd": "launch_amd",
    "nvidia": "launch_nvidia",
}

PROBE = """
import json
import sys

import aiohttp
import safetensors
import torch
import torchvision
import tqdm

build = "--build" in sys.argv
backend = None
if build and torch.version.hip:
    backend = "amd"
elif build and torch.version.cuda:
    backend = "nvidia"
elif torch.backends.mps.is_available():
    backend = "mac"
elif torch.cuda.is_available():
    backend = "amd" if torch.version.hip else "nvidia"
if "--directml" in sys.argv:
    import torch_directml
    if torch_directml.device_count():
        backend = "directml"
if build and backend is None:
    backend = "cpu"
print(json.dumps(backend))
"""


class LaunchError(RuntimeError):
    """Carries a translated startup diagnostic key."""


def configured_port(value):
    value = (value or "").strip() or DEFAULT_PORT
    if value.isascii() and value.isdecimal():
        digits = value.lstrip("0")
        if 0 < len(digits) <= 5 and int(digits) <= 65535:
            return digits
    raise ValueError("Set COMFYUI_PORT to an integer from 1 to 65535 in .env.")


def queue_busy(queue):
    running, pending = queue["queue_running"], queue["queue_pending"]
    if not isinstance(running, list) or not isinstance(pending, list):
        raise ValueError("Invalid ComfyUI queue")
    return bool(running or pending)


def listens_locally(connection, port):
    return (
        connection.status == psutil.CONN_LISTEN
        and connection.laddr.port == port
        and connection.laddr.ip in (LOCAL_HOST, "0.0.0.0", "::ffff:127.0.0.1")
    )


def listener_process(port):
    """Find the listener as the current user, including on macOS without root."""
    username = psutil.Process().username()
    try:
        pids = {
            connection.pid
            for connection in psutil.net_connections(kind="tcp")
            if listens_locally(connection, port)
        }
    except psutil.AccessDenied:  # macOS only permits per-process inspection here.
        pids = set()
        for process in psutil.process_iter():
            try:
                if process.username() == username and any(
                    listens_locally(connection, port)
                    for connection in process.net_connections(kind="tcp")
                ):
                    pids.add(process.pid)
            except psutil.Error:
                continue
    if len(pids) == 1 and None not in pids:
        process = psutil.Process(pids.pop())
        if process.username() == username:
            return process
    return None


def process_main(process):
    """Resolve the script passed to Python, including a relative or linked main.py."""
    command = iter(process.cmdline()[1:])
    for arg in command:
        if arg in ("-X", "-W"):
            next(command, None)
        elif arg in ("-m", "-c", "-"):
            return None
        elif arg == "--":
            arg = next(command, "")
            break
        elif not arg.startswith("-"):
            break
    else:
        return None
    script = Path(arg)
    if script.name == "main.py":
        return (
            script if script.is_absolute() else Path(process.cwd()) / script
        ).resolve(strict=True)
    return None


class ComfyListener:
    """Keep the script lookup until the process no longer listens on this port."""

    def __init__(self):
        self.cached = None, None, None

    def main(self, port):
        port = int(port)
        cached_port, process, script = self.cached
        try:
            if cached_port == port and process is not None:
                if process.is_running() and any(
                    listens_locally(connection, port)
                    for connection in process.net_connections(kind="tcp")
                ):
                    return script
            process = listener_process(port)
        except (psutil.Error, OSError):
            return None
        try:
            script = process_main(process) if process is not None else None
        except (psutil.Error, OSError, ValueError, RuntimeError):
            script = None
        self.cached = port, process, script
        return script


def same_workspace(workspace, script):
    """Compare the script files, or return None when their identity is unknown."""
    if script is not None:
        try:
            return os.path.samefile(workspace / "main.py", script)
        except OSError:
            pass
    return None


def local_json(port, endpoint, timeout):
    connection = HTTPConnection(LOCAL_HOST, int(port), timeout=timeout)
    try:
        connection.request("GET", endpoint)
        with connection.getresponse() as response:
            if response.status == 200:
                return json.load(response)
    except (HTTPException, OSError, ValueError):
        pass
    finally:
        connection.close()


def local_work_count(port, timeout=5):
    """Return the number of jobs, or None without a valid response."""
    try:
        count = local_json(port, "/prompt", timeout)["exec_info"]["queue_remaining"]
    except (KeyError, TypeError):
        return None
    return count if type(count) is int and count >= 0 else None


def running_workspace(workspace, port):
    """Confirm both the running ComfyUI API and its workspace for host setup."""
    listener = ComfyListener()
    return (
        same_workspace(workspace, listener.main(port)) is True
        and local_work_count(port, 2) is not None
        and same_workspace(workspace, listener.main(port)) is True
    )


def running_workspaces(deadline, found, workspace=None):
    """Report each verified local listener before the host's discovery deadline."""
    try:
        username = psutil.Process().username()
        for process in psutil.process_iter():
            if time.monotonic() >= deadline:
                break
            try:
                if (
                    process.username() != username
                    or (script := process_main(process)) is None
                    or workspace is not None
                    and same_workspace(workspace, script) is not True
                ):
                    continue
                ports = {
                    address.laddr.port
                    for address in process.net_connections(kind="tcp")
                    if address.laddr and listens_locally(address, address.laddr.port)
                }
                for port in sorted(ports):
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return
                    if (
                        local_work_count(port, min(left, 1.5)) is not None
                        and process.is_running()
                        and any(
                            listens_locally(connection, port)
                            for connection in process.net_connections(kind="tcp")
                        )
                        and time.monotonic() < deadline
                    ):
                        found.append((workspace or script.parent, str(port)))
            except (psutil.Error, OSError, ValueError, RuntimeError):
                continue
    except (psutil.Error, OSError):
        pass


def forget_background(pid):
    """Remove a matching comfy-cli background record under its config lock."""
    from comfy_cli import constants, utils
    from comfy_cli.locking import file_lock

    path = Path(constants.DEFAULT_CONFIG[utils.get_os()]) / "config.ini"
    if not path.is_file():
        return
    # ConfigManager.load() also cleans stale PIDs. Read under the CLI lock so
    # this change only removes the PID we stopped, even during another launch.
    with file_lock(path.with_name("config.ini.lock")):
        config = ConfigParser()
        config.read(path, encoding="utf-8")
        key = constants.CONFIG_KEY_BACKGROUND
        background = config["DEFAULT"].get(key, "")
        fields = background.strip("()").rsplit(",", 1)
        if len(fields) == 2 and fields[1].strip() == str(pid):
            del config["DEFAULT"][key]
            write_file(path, config.write)


@dataclass(frozen=True)
class LaunchPlan:
    workspace: Path
    python: Path
    environment: Path | None
    portable: bool
    args: tuple[str, ...]
    gpu_environment: dict[str, str] = field(default_factory=dict)
    gpu_notice: str | None = None

    def direct_command(self):
        root = self.workspace.parent if self.portable else self.workspace
        isolation = ["-s"] if self.portable else []
        return root, [
            str(self.python),
            *isolation,
            str(self.workspace / "main.py"),
            *self.args,
        ]


def names_workspace(configured):
    """Return whether COMFYUI_DIR is set, and not only to the example's value."""
    return bool(configured and configured.strip()) and configured != "/path/to/ComfyUI"


def configured_workspace(root, configured):
    if not names_workspace(configured):
        return root / "ComfyUI"
    return workspace_path(Path(configured).expanduser().resolve())


def workspace_path(path):
    if not (path / "main.py").is_file() and (path / "ComfyUI" / "main.py").is_file():
        return path / "ComfyUI"
    return path


def is_portable(workspace, system):
    """Return whether ComfyUI runs with the Python of a Windows Portable bundle."""
    bundle = workspace.parent
    return (
        system == "Windows"
        and workspace.name.casefold() == "comfyui"
        and (
            (bundle / "python_embeded").is_dir()
            or (bundle / "run_amd_gpu.bat").is_file()
            or (bundle / "run_nvidia_gpu.bat").is_file()
        )
    )


def launch_folders(workspace, args, *, strict=False, desktop=False):
    """Return ComfyUI's start folder, base folder and folder arguments."""
    strict = strict or desktop
    parser = argparse.ArgumentParser(
        add_help=False, exit_on_error=False, allow_abbrev=desktop or not strict
    )
    for name in ("base", "input", "output"):
        parser.add_argument(f"--{name}-directory")
    if desktop:
        parser.add_argument("--user-directory")
    parser.add_argument("--extra-model-paths-config", nargs="+", action="append")
    try:
        chosen, _ = parser.parse_known_args(args)
    except (argparse.ArgumentError, SystemExit):
        if strict:
            raise ValueError("Invalid ComfyUI folder arguments") from None
        chosen = parser.parse_args([])  # ComfyUI does not start with these.
    if strict:
        folders = [
            chosen.base_directory,
            chosen.input_directory,
            chosen.output_directory,
        ]
        if desktop:
            folders.append(chosen.user_directory)
        folders.extend(
            path for group in chosen.extra_model_paths_config or () for path in group
        )
        if any(
            folder is not None and not Path(folder).is_absolute() for folder in folders
        ):
            raise ValueError("ComfyUI reported a relative folder argument")
    portable = is_portable(workspace, platform.system())
    start = workspace.parent if portable else workspace
    base = start / chosen.base_directory if chosen.base_directory else workspace
    return start, base, chosen


def comfy_folders(workspace, args, *, strict=False):
    """Return the input and output folders that ComfyUI uses with these arguments."""
    start, base, chosen = launch_folders(workspace, args, strict=strict)
    return input_output_folders(start, base, chosen)


def input_output_folders(start, base, chosen):
    return tuple(
        (start / folder if folder else base / name).resolve()
        for folder, name in (
            (chosen.input_directory, "input"),
            (chosen.output_directory, "output"),
        )
    )


def model_folders(workspace, args):
    """Return ComfyUI's base folder before it can be asked for it.

    The second value tells whether other folders can have models and nodes too.
    """
    _, base, chosen = launch_folders(workspace, args)
    extra = workspace / "extra_model_paths.yaml"
    return base.resolve(), bool(chosen.extra_model_paths_config) or extra.exists()


def folders_path(path, port):
    if str(port) == DEFAULT_PORT:
        return path
    name = path.name.removesuffix(".local.json")
    return path.with_name(f"{name}-{port}.local.json")


def known_folders(path, workspace, args, port=DEFAULT_PORT, *, desktop=False):
    """Return the folders that ComfyUI last reported for the same setup, or its own."""
    if desktop:
        unknown = path.parent / "unverified-desktop-folders"
        return unknown / "input", unknown / "output"
    try:
        saved = json.loads(folders_path(path, port).read_text(encoding="utf-8"))
        if saved["for"] == [str(workspace), *args]:
            return Path(saved["input"]), Path(saved["output"])
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return comfy_folders(workspace, args)


def folder_record(workspace, args, folders):
    return {
        "for": [str(workspace), *args],
        "input": str(folders[0]),
        "output": str(folders[1]),
    }


def remember_folders(path, workspace, args, folders, port=DEFAULT_PORT):
    """Keep reported folders, because someone else can start ComfyUI with others."""
    write_json(folders_path(path, port), folder_record(workspace, args, folders))


def host_profiles(system, machine):
    if system == "Darwin" and machine.lower() in {"arm64", "aarch64"}:
        return ("auto", "mac")
    if system in {"Windows", "Linux"}:
        return ("auto", "amd", "nvidia")
    return ("auto",)


def parse_launch_args(text, *, system=None):
    lexer = shlex.shlex(text, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if (system or platform.system()) == "Windows":
        lexer.escape = ""
    return list(lexer)


def load_profile(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "auto"
    except (OSError, ValueError):
        raise LaunchError("launch_profile_invalid") from None
    if not isinstance(value, str) or value not in PROFILE_LABELS:
        raise LaunchError("launch_profile_invalid")
    return value


def save_profile(path, value):
    write_json(path, value)


def environments(workspace, system):
    """Return the Python environments inside a workspace. The first one is used."""
    binary = (
        Path("Scripts", "python.exe") if system == "Windows" else Path("bin/python")
    )
    return [
        (folder, folder / binary)
        for folder in (workspace / ".venv", workspace / "venv")
        if (folder / binary).is_file()
    ]


def interpreter(workspace, system, env):
    windows = system == "Windows"
    if is_portable(workspace, system):
        python = workspace.parent / "python_embeded" / "python.exe"
        if python.is_file():
            return python, None, True
        raise LaunchError("launch_portable_python")
    binary = Path("Scripts", "python.exe") if windows else Path("bin", "python")
    for root, python in environments(workspace, system):
        return python, root, False
    for variable in ("VIRTUAL_ENV", "CONDA_PREFIX"):
        if path := env.get(variable):
            root = Path(path).expanduser().absolute()
            if (root / binary).is_file():
                return root / binary, root, False
            if (
                windows
                and variable == "CONDA_PREFIX"
                and (root / "python.exe").is_file()
            ):
                return root / "python.exe", None, False
    raise LaunchError("launch_python")


rejected_tokens = set()


def child_environment(env, *, workspace=None):
    """Return the variables for a child process. Only the Bot needs its token."""
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    secrets = rejected_tokens | ({token} if token else set())
    prepared = {
        key: value
        for key, value in env.items()
        if key != "TELEGRAM_BOT_TOKEN"
        and not any(secret in value for secret in secrets)
    }
    if workspace is not None:
        from app.setup.portable_git import workspace_environment

        return workspace_environment(prepared, workspace)
    return prepared


def launch_environment(env, environment=None, *, workspace=None):
    """Return the variables for a process that runs in a Python environment."""
    prepared = child_environment(env, workspace=workspace)
    for key in ("VIRTUAL_ENV", "CONDA_PREFIX"):
        prepared.pop(key, None)
    if environment is not None:
        prepared["VIRTUAL_ENV"] = str(environment)
    return prepared


def python_output_environment(env):
    """Default redirected Python output to UTF-8 on Windows."""
    if platform.system() == "Windows" and "PYTHONIOENCODING" not in env:
        return {**env, "PYTHONIOENCODING": "utf-8"}
    return env


def probe_backend(python, workspace, args, env, *, build=False):
    flags = (
        ["--directml"]
        if any(arg.split("=", 1)[0] == "--directml" for arg in args)
        else []
    )
    if build:
        flags.append("--build")
    try:
        result = subprocess.run(
            [str(python), "-s", "-c", PROBE, *flags],
            cwd=workspace,
            env=child_environment(env),
            capture_output=True,
            timeout=30,
            check=True,
        )
        return json.loads(result.stdout.splitlines()[-1])
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        raise LaunchError("launch_dependencies") from None


def saved_gpu_visibility(data, args, env, system):
    if data is None or gpus.device_override(args, env, system)[0]:
        return {}, None
    choice = gpus.read_choice(data, invalid=gpus.INVALID_CHOICE)
    if choice is gpus.INVALID_CHOICE:
        return {}, "gpu_choice_invalid"
    if choice is None:
        return {}, None
    if system not in {"Windows", "Linux"} or (
        system == "Windows" and choice.vendor == "amd"
    ):
        return {}, gpu_notice("gpu_backend_mismatch")
    result = gpus.query_gpus(system, vendor=choice.vendor)
    if result.reason is None and not any(
        choice.matches(card) for card in result.usable
    ):
        return {}, gpu_notice("gpu_missing")
    return {gpus.VISIBILITY[choice.vendor]: choice.id}, None


def gpu_notice(reason):
    from app.translations import translate

    logging.warning("%s", translate("en", reason))
    return reason


def validate_gpu_visibility(python, cwd, args, env, visibility):
    """Check the selected device in the same environment that will start ComfyUI."""
    expected = "nvidia" if gpus.VISIBILITY["nvidia"] in visibility else "amd"
    try:
        backend = probe_backend(python, cwd, args, env | visibility)
    except LaunchError:
        backend = None
    if backend == expected:
        return backend, visibility, None
    return None, {}, gpu_notice("gpu_backend_mismatch")


def probe_launch_backend(python, cwd, args, env, data, system):
    visibility, notice = saved_gpu_visibility(data, args, env, system)
    if visibility:
        backend, visibility, notice = validate_gpu_visibility(
            python, cwd, args, env, visibility
        )
        if visibility:
            return backend, visibility, notice
    return probe_backend(python, cwd, args, env), visibility, notice


def plan_launch(workspace, args, port, *, system=None, env=None):
    """Return how ComfyUI starts with these settings, without trying them."""
    system = system or platform.system()
    env = os.environ if env is None else env
    python, environment, portable = interpreter(workspace, system, env)
    if portable and "--windows-standalone-build" not in args:
        args = (*args, "--windows-standalone-build")
    if portable and not {"--auto-launch", "--disable-auto-launch"}.intersection(args):
        args = (*args, "--disable-auto-launch")
    return LaunchPlan(workspace, python, environment, portable, (*args, "--port", port))


def manager_settings(plan):
    """Return what decides which ComfyUI-Manager arguments comfy-cli adds."""
    from comfy_cli import constants, utils

    config = ConfigParser()
    config.read(
        Path(constants.DEFAULT_CONFIG[utils.get_os()]) / "config.ini", encoding="utf-8"
    )
    manager = subprocess.run(
        [str(plan.python), "-c", "import cm_cli"],
        cwd=plan.workspace,
        env=launch_environment(os.environ, plan.environment),
        capture_output=True,
        timeout=10,
    )
    return [
        config["DEFAULT"].get(constants.CONFIG_KEY_MANAGER_GUI_MODE),
        config["DEFAULT"].get(constants.CONFIG_KEY_MANAGER_GUI_ENABLED),
        manager.returncode == 0,
    ]


def launch_fingerprint(workspace, profile, args, port):
    """Identify the settings of a start without keeping paths or arguments.

    It leaves out what an installation changes, such as packages and custom nodes.
    """
    try:
        plan = plan_launch(workspace, args, port)
        settings = [
            str(plan.workspace),
            str(plan.python),
            str(plan.environment),
            plan.portable,
            plan.args,
            load_profile(profile),
            None if plan.environment is None else manager_settings(plan),
        ]
    except (LaunchError, ImportError, ConfigParserError, OSError):
        return None
    except (subprocess.SubprocessError, KeyError, ValueError):
        return None
    return hashlib.sha256(json.dumps(settings).encode()).hexdigest()


def listen_addresses(args):
    """Return the addresses that the arguments name. Any address is not one of them."""
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("--listen", nargs="?")
    names = (parser.parse_known_args(args)[0].listen or "").split(",")
    return [name for name in names if name not in ("", "0.0.0.0", "::")]


def select_launch(
    workspace,
    profile,
    args,
    port,
    *,
    system=None,
    machine=None,
    env=None,
    data=None,
):
    system = system or platform.system()
    machine = machine or platform.machine()
    env = os.environ if env is None else env
    profiles = host_profiles(system, machine)
    if profile not in profiles:
        raise LaunchError("launch_profile_mismatch")
    plan = plan_launch(workspace, args, port, system=system, env=env)
    # Keep the original probe environment for installations without a choice.
    backend, visibility, notice = probe_launch_backend(
        plan.python,
        workspace,
        args,
        launch_environment(env, plan.environment),
        data,
        system,
    )
    if "--cpu" in args or (system == "Windows" and backend == "directml"):
        if profile != "auto":
            raise LaunchError("launch_profile_mismatch")
    elif backend not in profiles:
        raise LaunchError("launch_backend")
    elif profile != "auto" and profile != backend:
        raise LaunchError("launch_profile_mismatch")
    return replace(plan, gpu_environment=visibility, gpu_notice=notice)
