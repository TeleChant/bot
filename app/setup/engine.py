"""Inspect and install the ComfyUI engine."""

import json
import os
import platform
import re
import subprocess
import sys
from collections import deque
from contextlib import ExitStack, contextmanager, suppress
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Lock
from time import monotonic, sleep

import psutil

from app.comfy.comfy_launch import (
    child_environment,
    configured_port,
    environments,
    interpreter,
    launch_environment,
    probe_launch_backend,
    validate_gpu_visibility,
    python_output_environment,
    running_workspace,
    saved_gpu_visibility,
)
from app.host.run_log import installer_output
from app.setup import gpus, portable_git
from app.setup.assets import missing_file
from app.setup.install_progress import (
    ENGINE_STAGES,
    ProgressWarning,
    check_install_stop,
    install_stopping,
)
from app.setup.releases import find_program, program_directories, uv_environment
from app.setup.space import GIB
from app.status import status
from app.storage.files import SetupError
from app.translations import system_language, translate

COMFY_SOURCE = "https://github.com/Comfy-Org/ComfyUI"
COMFY_VERSION = "0.50.0"
COMFY_COMMIT = "908b255d84823bcd8449ce149bdd1ef3706a6490"
CLI_VERSION = "1.33.0"
# ComfyUI recommends Python 3.12 to 3.14, and some of its packages have no build for
# later versions. The Python that runs TeleChant does not matter for ComfyUI.
ENGINE_PYTHON = "3.13"
ENGINE_PYTHONS = ((3, 10), (3, 14))  # An environment that is there can have these.
GPU_FLAGS = {"mac": "--m-series", "nvidia": "--nvidia", "amd": "--amd", "cpu": "--cpu"}
# Estimates on the safe side, because Python packages differ by platform.
ENGINE_SPACE = {"mac": 4 * GIB, "cpu": 4 * GIB, "nvidia": 12 * GIB, "amd": 24 * GIB}
_install_lock = Lock()
_install_processes = {}

CATALOG = """
import itertools, json
from pathlib import Path
import sys
sys.path.insert(0, sys.argv.pop(1))
import comfy.options
comfy.options.enable_args_parsing()
from comfy.cli_args import args
import folder_paths as paths
from utils.extra_config import load_extra_path_config
default = Path(paths.__file__).with_name("extra_model_paths.yaml")
if default.is_file():
    load_extra_path_config(str(default))
if args.extra_model_paths_config:
    for config in itertools.chain.from_iterable(args.extra_model_paths_config):
        load_extra_path_config(config)
for option, setter in ((args.output_directory, paths.set_output_directory), (args.input_directory, paths.set_input_directory)):
    if option:
        setter(str(Path(option).resolve()))
paths.add_model_folder_path("checkpoints", str(Path(paths.get_output_directory()) / "checkpoints"))
print(json.dumps({
    "models": paths.models_dir,
    "custom_nodes": paths.get_folder_paths("custom_nodes"),
    "input": paths.get_input_directory(),
    "output": paths.get_output_directory(),
    "disabled_nodes": args.disable_all_custom_nodes,
    "whitelist": args.whitelist_custom_nodes,
    "loaders": {
        folder: {name: paths.get_full_path(folder, name) for name in paths.get_filename_list(folder)}
        for folder in ("checkpoints", "upscale_models")
    },
}))
"""
# Put only this CLI process's config in the scratch directory. Installing a new
# workspace should not change an existing CLI workspace or Manager setting.
# comfy-cli would give ComfyUI the Python of this environment, whatever its version is.
# A Python that uv must download goes into the workspace, on the disk that was checked.
INSTALL = r"""
import inspect, os, shutil, stat, subprocess, sys, time
from comfy_cli import constants, resolve_python
config, python, folder, events = (sys.argv.pop(1) for _ in range(4))
constants.DEFAULT_CONFIG = dict.fromkeys(constants.DEFAULT_CONFIG, config)
def chosen_environment(workspace):
    found = resolve_python._get_python_binary(folder)
    if not os.path.isfile(found):
        uv = [sys.executable, "-I", "-m", "uv"]
        env = {**os.environ, "UV_PYTHON_INSTALL_DIR": os.path.join(workspace, ".uv-python")}
        flags = ["--no-config", "--no-bin"]
        if os.name == "nt":
            flags.append("--no-registry")
        subprocess.run([*uv, "python", "install", *flags, python], env=env, check=True)
        interpreter = subprocess.check_output(
            [*uv, "python", "find", "--no-config", "--no-project", "--system", "--managed-python", python],
            env=env, encoding="utf-8",
        ).strip()
        if not os.path.isabs(interpreter) or not os.path.isfile(interpreter):
            raise RuntimeError("uv did not return an absolute path to managed Python 3.13.")
        subprocess.run(
            [*uv, "venv", "--no-config", "--no-project",
             "--managed-python", "--seed", "--python", interpreter, folder],
            env=env,
            check=True,
        )
    return found
resolve_python.ensure_workspace_python = chosen_environment
MARK = "created-by-telechant"
def protect_clone():
    from comfy_cli.command import install
    clone = install.clone_comfyui
    inspect.signature(clone).bind(url=None, repo_dir=None)

    def is_link(entry):
        return stat.S_ISLNK(entry.st_mode) or bool(
            getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )

    def plain_directory(path):
        entry = os.lstat(path)
        return stat.S_ISDIR(entry.st_mode) and not is_link(entry) and not os.path.ismount(path)

    def reclaim(holder, mark, part):
        try:
            if not plain_directory(holder):
                return False
            entry = os.lstat(mark)
            if not stat.S_ISREG(entry.st_mode) or is_link(entry) or entry.st_size:
                return False
            if set(os.listdir(holder)) - {MARK, "repo"}:
                return False
            if os.path.lexists(part):
                if not plain_directory(part):
                    return False
                shutil.rmtree(part, onerror=writable)
        except OSError:
            return False
        return True

    def writable(function, path, error):
        if os.name != "nt" or not isinstance(error[1], PermissionError):
            raise error[1]
        if is_link(os.lstat(path)):
            raise error[1]
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
        function(path)

    def clone_whole(url, repo_dir):
        # Publish only a checkout that can be resumed.
        repo_dir = os.path.abspath(repo_dir)
        if os.path.lexists(repo_dir):
            raise FileExistsError(repo_dir)
        for number in range(1, 100):
            holder = repo_dir + ".telechant-download" + (f"-{number}" if number > 1 else "")
            mark = os.path.join(holder, MARK)
            part = os.path.join(holder, "repo")
            try:
                os.mkdir(holder)
            except FileExistsError:
                if not reclaim(holder, mark, part):
                    continue
            else:
                with open(mark, "x"):
                    pass
            break
        else:
            raise FileExistsError(holder)
        clone(url=url, repo_dir=part)
        if "--commit" in sys.argv:
            commit = sys.argv[sys.argv.index("--commit") + 1]
            executable = os.environ["GIT_PYTHON_GIT_EXECUTABLE"]
            subprocess.run([executable, "-C", part, "checkout", commit], check=True)
        for attempt in range(5):
            if os.path.lexists(repo_dir):
                raise FileExistsError(repo_dir)
            try:
                os.rename(part, repo_dir)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 4:
                    raise
                time.sleep(0.2)
        try:
            os.remove(mark)
            os.rmdir(holder)
        except OSError:
            pass  # The checkout has already been published.

    install.clone_comfyui = clone_whole

try:
    protect_clone()
except (ImportError, AttributeError, TypeError, ValueError):
    pass

def report_failure():
    try:
        print("Could not report installation steps", file=sys.stderr)
    except (OSError, ValueError):
        pass

def instrument():
    from comfy_cli.command import install
    clone, ensure, dependencies = (
        install.clone_comfyui, install.ensure_workspace_python,
        install.pip_install_comfyui_dependencies,
    )
    inspect.signature(clone).bind(url=None, repo_dir=None)
    inspect.signature(ensure).bind(None)
    signature = inspect.signature(dependencies)
    call = signature.bind(*([None] * 6), python=None, rocm_version=None, cuda_tag=None)
    flags = ("skip_requirement", "skip_torch_or_directml")
    if not all(flag in call.arguments for flag in flags):
        raise ValueError
    with open(events, "a", encoding="ascii"):
        pass
    enabled = True

    def step(name, done=False):
        nonlocal enabled
        if enabled:
            try:
                with open(events, "a", encoding="ascii") as file:
                    file.write(f"{name} {time.monotonic()} {int(done)}\n")
            except OSError:
                enabled = False
                report_failure()
        return enabled

    def source(*args, **kwargs):
        step("source")
        result = clone(*args, **kwargs)
        step("source", done=True)
        return result

    def python_step(*args, **kwargs):
        step("python")
        result = ensure(*args, **kwargs)
        step("python", done=True)
        return result

    def packages(*args, **kwargs):
        if not step("torch"):
            return dependencies(*args, **kwargs)
        call = signature.bind(*args, **kwargs)
        skip = call.arguments["skip_requirement"]
        call.arguments["skip_requirement"] = True
        dependencies(*call.args, **call.kwargs)
        step("torch", done=True)
        step("packages")
        call.arguments["skip_requirement"] = skip
        call.arguments["skip_torch_or_directml"] = True
        result = dependencies(*call.args, **call.kwargs)
        step("packages", done=True)
        return result

    install.clone_comfyui = source
    install.ensure_workspace_python = python_step
    install.pip_install_comfyui_dependencies = packages

if events:
    try:
        instrument()
    except (ImportError, AttributeError, TypeError, ValueError, OSError):
        report_failure()
from comfy_cli.cmdline import app
app()
"""


class EnvironmentsError(SetupError):
    """The workspace has Python environments that ComfyUI cannot be installed into."""

    def __init__(self, found):
        def describe(name):
            return ", ".join(
                f"{name(folder)} (Python {version})" if version else str(name(folder))
                for folder, version in found
            )

        # Only folder names, because groups see this too.
        self.names = describe(lambda folder: folder.name)
        oldest, newest = (".".join(map(str, version)) for version in ENGINE_PYTHONS)
        self.needed = f"{oldest}–{newest}"
        super().__init__(
            f"ComfyUI needs Python {oldest} to {newest}, but this workspace has "
            f"{describe(str)}. Remove that if nothing else needs it, then retry."
        )


def install_marker(workspace):
    """Return the file that exists while an installation is unfinished."""
    marker = workspace.parent / f".{workspace.name}.telechant-install.json"
    earlier = marker.with_name(f".{workspace.name}.telecomfy-install.json")
    # The installation can have started before the project was renamed.
    return earlier if earlier.exists() and missing_file(marker) else marker


class GPUChoiceRequired(SetupError):
    def __init__(self, result):
        self.result = result
        details = "\n".join(gpu_details(card) for card in result.cards)
        partial = (
            " Some graphics cards could not be queried." if result.incomplete else ""
        )
        super().__init__(
            "Multiple graphics cards can be used. Rerun with --gpu <ID> to select "
            "a card with a listed ID, or use --backend to choose the installation backend."
            f"{partial}\n{details}"
        )

    def select(self, identifier):
        for card in self.result.usable:
            if card.id is not None and card.id.casefold() == identifier.casefold():
                return card
        raise SetupError(f"The requested GPU ID is unavailable. {self}") from None


def gpu_details(card):
    detail = gpus.REASONS[card.reason] if card.reason else card.id
    return f"  {card.label()}" + (f"  {detail}" if detail else "")


class GPUUnavailable(SetupError):
    def __init__(self, result, message):
        self.result = result
        super().__init__(message)


def host_backend(system, machine, requested, *, data=None, gpu_id=None, result=None):
    supported = {
        "Darwin": (
            {"mac", "cpu"} if machine.lower() in ("arm64", "aarch64") else {"cpu"}
        ),
        "Linux": {"amd", "nvidia", "cpu"},
        "Windows": {"nvidia", "cpu"},
    }.get(system, set())
    if requested:
        if requested in supported:
            return requested
        raise SetupError(
            "That automatic install is unavailable on this host. Supply an existing supported ComfyUI workspace."
        )
    if "mac" in supported:
        return "mac"
    if result is None:
        result = gpus.query_gpus(system)
    usable = result.usable
    if len(usable) == 1:
        card = usable[0]
        if gpu_id is None or (card.id and card.id.casefold() == gpu_id.casefold()):
            return card.vendor
        raise SetupError(f"The requested GPU ID is unavailable.\n{gpu_details(card)}")
    if usable:
        if gpu_id is None and data is not None and (choice := gpus.read_choice(data)):
            if any(choice.matches(card) for card in usable):
                return choice.vendor
        raise GPUChoiceRequired(result)
    if result.reason:
        reason = (
            "Graphics card query timed out after 30 seconds."
            if result.reason == "timeout"
            else "Graphics card query failed."
        )
    elif result.cards:
        reason = (
            "The detected graphics cards cannot be used for automatic installation."
        )
    else:
        reason = "No graphics cards were found."
    details = "".join(f"\n{gpu_details(card)}" for card in result.cards)
    if system == "Linux" and any(card.reason == "driver" for card in result.cards):
        details += "\n" + translate("en", "gpu_driver_linux")
    choices = ", ".join(sorted(supported))
    hint = (
        f" Choose --backend from {choices}, or supply an existing workspace."
        if choices
        else " Supply an existing workspace."
    )
    raise GPUUnavailable(result, f"{reason}{hint}{details}")


def python_version(python):
    """Return the version of a Python, or None if it does not tell a clear one."""
    try:
        # With -S, files of installed packages cannot add their own output.
        output = subprocess.run(
            [
                str(python),
                "-I",
                "-S",
                "-c",
                "import platform; print(platform.python_version())",
            ],
            env=launch_environment(os.environ),
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    # Groups see this, so it is a version and nothing else.
    clear = re.fullmatch(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?\+?", output, re.ASCII)
    return output if clear else None


def choose_environment(workspace):
    """Return the environment to install ComfyUI into. One that is there never changes."""
    oldest, newest = ENGINE_PYTHONS
    new = workspace / ".venv"
    unsuitable = []
    found = environments(workspace, platform.system())
    for folder, python in found:
        version = python_version(python)
        numbers = tuple(map(int, version.split(".")[:2])) if version else (0, 0)
        if oldest <= numbers <= newest:
            if not unsuitable:
                return folder
            break  # It is used as soon as the others are gone.
        unsuitable.append((folder, version))
    else:
        # Name everything in the way at once.
        if new not in [folder for folder, _ in found] and not missing_file(new):
            unsuitable.append((new, None))
    if unsuitable:
        raise EnvironmentsError(unsuitable)
    return new


def git_executable():
    executable = find_program("git.exe" if os.name == "nt" else "git")
    if executable is None:
        raise FileNotFoundError("Git was not found on PATH.")
    return executable


def temporary_size(folder, deadline):
    total = 0
    folders = [folder]
    while folders:
        with os.scandir(folders.pop()) as entries:
            for entry in entries:
                if monotonic() > deadline:
                    return None
                if entry.is_dir(follow_symlinks=False):
                    folders.append(entry.path)
                else:
                    total += entry.stat(follow_symlinks=False).st_size
    return total


def installer_children(process):
    if process.returncode is not None:
        return ()
    with suppress(psutil.Error, OSError):
        return psutil.Process(process.pid).children(recursive=True)
    return ()


CPU_WINDOW_SECONDS = 10
CPU_WORK_SECONDS = 1


class InstallerCPU:
    def __init__(self, tracker):
        self.tracker = tracker
        self.previous = {}
        self.recent = deque()

    def observe(self, process, children):
        if self.tracker is None or self.tracker.current is None:
            return
        if self.tracker.current.step not in ENGINE_STAGES:
            return
        times = {}
        with suppress(psutil.Error, OSError):
            root = psutil.Process(process.pid)
            for child in (root, *children):
                with suppress(psutil.Error, OSError):
                    cpu = child.cpu_times()
                    times[child] = cpu.user + cpu.system
        delta = sum(
            max(0, reading - self.previous.get(child, reading))
            for child, reading in times.items()
        )
        self.previous = times
        now = monotonic()
        if delta:
            self.recent.append((now, delta))
        while self.recent and now - self.recent[0][0] > CPU_WINDOW_SECONDS:
            self.recent.popleft()
        if sum(seconds for _, seconds in self.recent) >= CPU_WORK_SECONDS:
            self.recent.clear()
            self.tracker.engine_activity(now)


class InstallerCommandError(subprocess.CalledProcessError):
    pass


def kill_installer(process, children):
    with suppress(OSError):
        if process.returncode is None:
            process.kill()
    for child in children:
        with suppress(psutil.Error, OSError):
            child.kill()
    with suppress(psutil.Error, OSError):
        psutil.wait_procs(children, timeout=1)


def abort_installers():
    install_stopping.set()
    with _install_lock:
        active = [
            (process, known | set(installer_children(process)))
            for process, known in _install_processes.items()
        ]
    for process, children in active:
        kill_installer(process, children)


@contextmanager
def installer_process(command, **options):
    with _install_lock:
        check_install_stop()
        process = subprocess.Popen(command, **options)
        children = _install_processes[process] = set()
    try:
        yield process, children
    except BaseException:
        kill_installer(process, children | set(installer_children(process)))
        raise
    finally:
        try:
            with process:
                pass
        finally:
            with _install_lock:
                del _install_processes[process]


def wait_for_install(
    command, cwd, env, output, events, scratch, progress, warn, *, workspace=None
):
    with installer_process(command, cwd=cwd, env=env, **output) as (process, children):
        watch_installer(
            process, events, scratch, progress, warn, children, workspace=workspace
        )
        check_install_stop()
        if process.returncode:
            raise InstallerCommandError(process.returncode, process.args)


def poll_installer(process, deadline):
    # Avoid wait(timeout), which can hang after Ctrl+C on Windows Python 3.10.
    tracker = status.installation
    while True:
        check_install_stop()
        now = monotonic()
        if tracker is not None:
            tracker.refresh_report(now)
        if process.poll() is not None:
            return True
        remaining = deadline - now
        if remaining <= 0:
            return False
        sleep(min(remaining, 0.025))


def run_install_command(
    command, *, timeout=None, capture_output=False, check=False, **options
):
    if capture_output:
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with ExitStack() as stack:
        captures = {}
        for stream in ("stdout", "stderr"):
            if options.get(stream) == subprocess.PIPE:
                captures[stream] = options[stream] = stack.enter_context(
                    TemporaryFile()
                )

        def read(stream, encoding=None, errors=None):
            file = captures.get(stream)
            if file is None:
                return None
            file.seek(0)
            output = file.read()
            if encoding is None:
                return output
            return (
                output.decode(encoding, errors or "strict")
                .replace("\r\n", "\n")
                .replace("\r", "\n")
            )

        try:
            with installer_process(command, **options) as (process, children):
                if process.stdin is not None:
                    process.stdin.close()
                cpu = InstallerCPU(status.installation)
                deadline = (
                    monotonic() + timeout if timeout is not None else float("inf")
                )
                while True:
                    descendants = installer_children(process)
                    children.update(descendants)
                    cpu.observe(process, descendants)
                    if poll_installer(process, min(deadline, monotonic() + 0.5)):
                        break
                    if monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(command, timeout)
                check_install_stop()
                result = subprocess.CompletedProcess(
                    command,
                    process.returncode,
                    read("stdout", process.encoding, process.errors),
                    read("stderr", process.encoding, process.errors),
                )
                if check and result.returncode:
                    raise InstallerCommandError(result.returncode, command)
        except subprocess.TimeoutExpired as error:
            error.output = read("stdout")
            error.stderr = read("stderr")
            raise
        return result


def watch_installer(
    process, events, scratch, progress, warn, children, *, workspace=None
):
    tracker = status.installation
    cpu = InstallerCPU(tracker)
    download_folders = (
        {
            "source": workspace.with_name(workspace.name + ".telechant-download")
            / "repo"
            / ".git"
            / "objects"
            / "pack",
            "python": workspace / ".uv-python",
        }
        if tracker is not None and workspace is not None
        else {}
    )
    stage = baseline = None
    work_peak = 0
    seen = 0
    measured = -float("inf")
    interval = 2
    while True:
        if events is not None and progress is not None:
            try:
                lines = events.read_text(encoding="ascii").split("\n")[:-1]
                for line in lines[seen:]:
                    latest, *timing = line.split() if line.strip() else ("",)
                    if latest not in ENGINE_STAGES:
                        continue
                    at, done = (
                        (float(timing[0]), timing[1] == "1")
                        if timing
                        else (None, False)
                    )
                    if done:
                        if tracker is not None and tracker.report is not None:
                            tracker.finish_step("finished", at)
                            tracker.save_running(monotonic())
                        continue
                    if latest != stage:
                        stage, baseline, work_peak = latest, None, 0
                        if (
                            tracker is not None
                            and tracker.report is not None
                            and at is not None
                        ):
                            tracker.update(stage, at=at)
                        progress(stage, None)
                seen = len(lines)
            except Exception:
                warn()
            now = monotonic()
            if stage is not None and now - measured >= interval:
                measured = now
                deadline = now + 0.2
                try:
                    size = temporary_size(scratch, deadline)
                except FileNotFoundError:
                    size = None
                except Exception:
                    size = None
                    warn()
                duration = monotonic() - now
                if duration > 0.2:
                    interval = 10
                amount = None
                if size is not None and duration <= 0.2:
                    if baseline is None:
                        baseline = size
                    amount = size - baseline
                try:
                    progress(stage, amount)
                except Exception:
                    warn()
                folder = download_folders.get(stage)
                if folder is not None and monotonic() < deadline:
                    with suppress(OSError):
                        size = temporary_size(folder, deadline)
                        sampled = monotonic()
                        if (
                            size is not None
                            and size > work_peak
                            and sampled <= deadline
                        ):
                            work_peak = size
                            tracker.engine_activity(sampled)
        if process.returncode is not None:
            break
        check_install_stop()
        descendants = installer_children(process)
        children.update(descendants)
        cpu.observe(process, descendants)
        poll_installer(process, monotonic() + 0.5)


def install_comfy(
    workspace,
    backend,
    environment,
    restore=False,
    git=None,
    *,
    progress=None,
    warn=None,
):
    if sys.prefix == sys.base_prefix or version("comfy-cli") != CLI_VERSION:
        raise SetupError(
            "Run setup in the separate TeleChant virtual environment with the locked dependencies."
        )
    path = os.pathsep.join(map(str, program_directories()))
    env = uv_environment(launch_environment({**os.environ, "PATH": path}))
    if git is not None:
        package, home = git
        env = package.environment(env, package.destination(home))
    else:
        env["GIT_PYTHON_GIT_EXECUTABLE"] = git_executable()
    warn = warn or ProgressWarning()
    with (
        TemporaryDirectory(prefix="telechant-cli-") as config,
        installer_output() as output,
    ):
        scratch = Path(config) / "downloads"
        events = Path(config) / "steps"
        try:
            scratch.mkdir()
            events.touch()
        except OSError:
            warn()
            events = None
        else:
            env.update(dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(scratch)))
        wait_for_install(
            [
                sys.executable,
                "-I",
                "-c",
                INSTALL,
                config,
                ENGINE_PYTHON,
                str(environment),
                str(events) if events is not None else "",
                "--skip-prompt",
                "--workspace",
                str(workspace),
                "install",
                "--url",
                COMFY_SOURCE,
                "--version",
                "nightly",
                "--commit",
                COMFY_COMMIT,
                "--skip-manager",
                GPU_FLAGS[backend],
                *(["--restore"] if restore else []),
            ],
            workspace.parent,
            env,
            output,
            events,
            scratch,
            progress,
            warn,
            workspace=workspace,
        )
    if git_value(workspace, "rev-parse", "HEAD", git=git or ()) != COMFY_COMMIT:
        raise SetupError(
            "The installed ComfyUI checkout does not match the approved revision."
        )
    if git is not None:
        (workspace / portable_git.WORKSPACE_MARKER).touch()
    else:
        (workspace / portable_git.WORKSPACE_MARKER).unlink(missing_ok=True)


def git_value(workspace, *args, git=None):
    env = child_environment(os.environ)
    prepared = env
    if git:
        package, home = git
        prepared = package.environment(env, package.destination(home))
    elif git is None:
        prepared = portable_git.workspace_environment(env, workspace)
    if prepared is not env:
        executable = prepared["GIT_PYTHON_GIT_EXECUTABLE"]
    else:
        executable = git_executable()
    return subprocess.check_output(
        [executable, "-C", str(workspace), *args],
        env=prepared,
        text=True,
        stderr=subprocess.DEVNULL,
    ).strip()


class WorkspaceStartError(SetupError):
    """The Python environment is missing or failed to load a dependency."""


class WorkspaceStartTimeout(SetupError):
    """The startup check could not finish in the allotted time."""


def check_workspace_start(workspace, args, *, data=None, env=None):
    system = platform.system()
    found = environments(workspace, system)
    expected = workspace / ".venv"

    def inconclusive(reason):
        hint = translate(
            system_language(), "setup_startup_retry", path=expected.absolute()
        )
        return SetupError(f"{reason}\n{hint}")

    if not found or (expected.exists() and found[0][0] != expected):
        raise WorkspaceStartError(
            "ComfyUI startup check could not find its Python environment."
        )
    environment, python = found[0]
    # The CI exit precedes serving requests, but follows frontend and node loading.
    # Keep that initialization offline and its temporary files and database isolated.
    options = []
    skip_value = False
    for arg in args:
        name, equals, _ = arg.partition("=")
        if name.startswith("-"):
            skip_value = False
        if skip_value:
            continue
        if name in {
            "--whitelist-custom-nodes",
            "--front-end-version",
            "--front-end-root",
            "--user-directory",
            "--database-url",
            "--temp-directory",
            "--verbose",
        }:
            skip_value = not equals
        elif name not in {
            "--enable-manager",
            "--enable-manager-legacy-ui",
            "--list-feature-flags",
            "-h",
            "--help",
        }:
            options.append(arg)
    env = launch_environment(
        os.environ if env is None else env, environment, workspace=workspace
    )
    visibility, _ = saved_gpu_visibility(data, options, env, system)
    if visibility:
        _, visibility, _ = validate_gpu_visibility(
            python, workspace, options, env, visibility
        )
        env.update(visibility)
    try:
        with TemporaryDirectory(prefix="telechant-comfy-check-") as scratch:
            result = run_install_command(
                [
                    str(python),
                    "-E",
                    *(["-X", "utf8"] if system == "Windows" else []),
                    "-s",
                    str(workspace / "main.py"),
                    *options,
                    "--quick-test-for-ci",
                    "--disable-all-custom-nodes",
                    "--disable-auto-launch",
                    "--offline",
                    "--user-directory",
                    scratch,
                    "--temp-directory",
                    scratch,
                ],
                cwd=workspace,
                env=env,
                capture_output=True,
                timeout=600,
            )
    except subprocess.TimeoutExpired:
        raise WorkspaceStartTimeout(
            translate(system_language(), "setup_startup_timeout")
        ) from None
    except OSError as error:
        raise inconclusive(
            f"Could not run the ComfyUI startup check: {error}"
        ) from None
    output = (result.stdout + b"\n" + result.stderr).decode("utf-8", errors="replace")
    if (tracker := status.installation) is not None and tracker.report is not None:
        from app.setup.install_report import device_from_output

        tracker.report.device = device_from_output(output)
    failed = [line for line in output.splitlines() if "IMPORT FAILED:" in line]
    if result.returncode or failed:
        last = (output.strip().splitlines() or ["No diagnostic output."])[-1]
        detail = failed[-1] if failed and not result.returncode else last
        broken = (
            0 <= result.returncode < 128
            and not re.search(r"MemoryError|out of memory", last, re.IGNORECASE)
            and (
                failed
                or re.match(r"(?:ModuleNotFoundError|ImportError):", detail)
                or re.search(
                    r"DLL load failed|cannot open shared object file|Library not loaded:|dlopen\(|"
                    r"undefined symbol:|file too short|invalid ELF header|Error loading .* or one of its dependencies",
                    detail,
                    re.IGNORECASE,
                )
            )
        )
        reason = f"ComfyUI startup check failed (exit {result.returncode}): {detail}"
        if broken:
            raise WorkspaceStartError(reason)
        raise inconclusive(reason)


def inspect_workspace(
    workspace, args, port=None, *, data=None, env=None, gpu_backend=None
):
    env = os.environ if env is None else env
    python, environment, portable = interpreter(workspace, platform.system(), env)
    env = launch_environment(env, environment, workspace=workspace)
    cwd = workspace.parent if portable else workspace
    # The running server cannot verify the candidate GPU in this environment.
    if gpu_backend is not None or not running_workspace(
        workspace, port or configured_port(os.environ.get("COMFYUI_PORT"))
    ):
        probe, _, _ = probe_launch_backend(
            python, cwd, args, env, data, platform.system()
        )
        if (gpu_backend is not None and probe != gpu_backend) or (
            probe is None and "--cpu" not in args
        ):
            raise SetupError(
                "The selected Python could not find a supported GPU. Check its PyTorch/driver or explicitly configure --cpu."
            )
    result = subprocess.run(
        [str(python), "-s", "-c", CATALOG, str(workspace), *args],
        cwd=cwd,
        env=python_output_environment(child_environment(env)),
        check=True,
        capture_output=True,
        timeout=60,
    )
    return python, cwd, env, json.loads(result.stdout.splitlines()[-1])
