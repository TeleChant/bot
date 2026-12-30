"""Prepare TeleChant on the host. This entry point never contacts Telegram."""

import argparse
import ast
import errno
import io
import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
from copy import deepcopy
from dataclasses import dataclass, field
from importlib.metadata import version
from itertools import combinations
from math import prod
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile, TemporaryDirectory, gettempdir
from urllib.request import urlopen
from zipfile import is_zipfile

from dotenv import set_key
from dotenv.main import DotEnv
from dotenv.parser import parse_stream
from dotenv.variables import parse_variables

from data_files import (
    UNSUPPORTED,
    DataFolderError,
    data_folder,
    file_modes_unsupported,
    prepare_data,
)
from comfy_launch import (
    child_environment,
    comfy_folders,
    configured_port,
    environments,
    interpreter,
    launch_environment,
    model_folders,
    parse_launch_args,
    probe_backend,
    running_workspace,
    workspace_path,
)
from workflow_defaults import (
    HIRES_UPSCALER,
    UPSCALER_PLACEHOLDER,
    fill_models,
    find_node,
    get_widget,
    earlier_example,
    omit_example_hires,
    rename_model,
    rename_upscaler,
    upscale_loaders,
)

ROOT = Path(__file__).resolve().parent
COMFY_SOURCE = "https://github.com/Comfy-Org/ComfyUI"
COMFY_VERSION = "0.50.0"
COMFY_COMMIT = "908b255d84823bcd8449ce149bdd1ef3706a6490"
CLI_VERSION = "1.33.0"
# ComfyUI recommends Python 3.12 to 3.14, and some of its packages have no build for
# later versions. The Python that runs TeleChant does not matter for ComfyUI.
ENGINE_PYTHON = "3.13"
ENGINE_PYTHONS = ((3, 10), (3, 14))  # An environment that is there can have these.
GPU_FLAGS = {"mac": "--m-series", "nvidia": "--nvidia", "amd": "--amd", "cpu": "--cpu"}
NODE_NAME = "telechant_wd_tagger"
NODE_NAMES = (NODE_NAME, "telecomfy_wd_tagger")  # The earlier name stays in use.
WORKFLOW = "workflow.local.json"
TAGGER_WORKFLOW = "tagger.local.json"
HOST_LOCK = Path(gettempdir()) / "telechant-host-setup.lock"

REMOTE = "https://huggingface.co"

GIB = 1024**3
# Estimates on the safe side, because Python packages differ by platform.
ENGINE_SPACE = {"mac": 4 * GIB, "cpu": 4 * GIB, "nvidia": 12 * GIB, "amd": 24 * GIB}
SPARE_SPACE = GIB
# What ComfyUI lists as a model.
MODEL_FILES = {".ckpt", ".pt", ".pt2", ".bin", ".pth", ".safetensors", ".pkl", ".sft"}


@dataclass(frozen=True)
class Asset:
    kind: str
    name: str
    repo: str
    revision: str
    source: str
    size: int
    sha256: str

    @property
    def url(self):
        return f"{REMOTE}/{self.repo}/resolve/{self.revision}/{self.source}"


CHECKPOINT = Asset(
    "checkpoints",
    "sd_xl_base_1.0.safetensors",
    "stabilityai/stable-diffusion-xl-base-1.0",
    "462165984030d82259a11f4367a4eed129e94a7b",
    "sd_xl_base_1.0.safetensors",
    6938078334,
    "31e35c80fc4829d14f90153f4c74cd59c90b779f6afe05a74cd6120b893f7e5b",
)
UPSCALER = Asset(
    "upscale_models",
    "RealESRGAN_x4plus.safetensors",
    "Comfy-Org/Real-ESRGAN",
    "5fd49b7b278836f48af63ecd314d0f98ab336105",
    "RealESRGAN_x4plus.safetensors",
    66857836,
    "37f9a931c215f040aa6d50f711f2cb115f713c46df1d0d6469a8bd7bfe9a60bb",
)
TAGGER_ASSETS = (
    Asset(
        "wd_tagger",
        "wd-eva02-large-tagger-v3.safetensors",
        "SmilingWolf/wd-eva02-large-tagger-v3",
        "b25b82a03f7282e41aa2f257a52c7583b710bd1c",
        "model.safetensors",
        1260796004,
        "74f05b0aad869d9f91fbc597bc8d157d98abdead573d5c23509a195dbb8a7ef5",
    ),
    Asset(
        "wd_tagger",
        "wd-eva02-large-tagger-v3.csv",
        "SmilingWolf/wd-eva02-large-tagger-v3",
        "b25b82a03f7282e41aa2f257a52c7583b710bd1c",
        "selected_tags.csv",
        308468,
        "298633d94d0031d2081c0893f29c82eab7f0df00b08483ba8f29d1e979441217",
    ),
)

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
INSTALL = """
import os, subprocess, sys
from comfy_cli import constants, resolve_python
config, python, folder = (sys.argv.pop(1) for _ in range(3))
constants.DEFAULT_CONFIG = dict.fromkeys(constants.DEFAULT_CONFIG, config)
def chosen_environment(workspace):
    found = resolve_python._get_python_binary(folder)
    if not os.path.isfile(found):
        subprocess.run(
            [sys.executable, "-m", "uv", "venv", "--no-project", "--seed", "--python", python, folder],
            env={**os.environ, "UV_PYTHON_INSTALL_DIR": os.path.join(workspace, ".uv-python")},
            check=True,
        )
    return found
resolve_python.ensure_workspace_python = chosen_environment
from comfy_cli.cmdline import app
app()
"""


class SetupError(RuntimeError):
    pass


class AssetVerificationError(SetupError):
    pass


class MissingUpscalerError(SetupError):
    """The workflow names upscalers that this ComfyUI does not have."""

    def __init__(self, names):
        # Only file names, because groups see this too.
        files = sorted({PureWindowsPath(name).name for name in map(str, names)})
        self.models = ", ".join(files)
        if len(self.models) > 500:
            self.models = self.models[:499] + "…"
        super().__init__(
            f"The workflow needs an upscaler that is missing or incomplete: {self.models}. "
            "Install it, or choose another one in the workflow."
        )


class SpaceError(SetupError):
    """There is not enough free disk space for the next downloads."""

    def __init__(self, folder, missing):
        # Round up, so freeing this much is always enough.
        self.missing = f"{math.ceil(missing * 10 / GIB) / 10:.1f} GiB"
        super().__init__(f"Free at least {self.missing} more in {folder}, then retry.")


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


class WorkflowAccessError(SetupError):
    """The workflow is there, but setup cannot read it or write it."""


class TaggerWorkflowError(SetupError):
    pass


class RepairNeeded(SetupError):
    """The generation workflow does not work, and the owner can repair it."""

    def __init__(self, repair):
        self.repair = repair
        super().__init__(f"The generation workflow needs a repair ({repair.kind}).")


class RepairChangedError(SetupError):
    pass


class RestoreError(SetupError):
    """The new workflow does not work, and the old one is only in the kept file."""

    def __init__(self, kept):
        self.kept = kept.name
        super().__init__(f"Restore {WORKFLOW} from {self.kept} by hand.")


class SetupCliUnavailable(SetupError):
    def __init__(self):
        super().__init__(
            "Install comfy-cli in the Bot environment with `uv sync --locked`."
        )


def file_lock(*args, **kwargs):
    try:
        from comfy_cli.locking import file_lock as acquire
    except ImportError:
        raise SetupCliUnavailable from None
    return acquire(*args, **kwargs)


def atomic_new(target, write):
    """Publish on the same filesystem and fail if another file already exists."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile(
            dir=target.parent, prefix=".telechant-", delete=False
        ) as file:
            temp = Path(file.name)
            write(file)
            file.flush()
            os.fsync(file.fileno())
        if os.name == "nt":
            temp.rename(target)  # Windows rename fails if the destination exists.
        else:
            try:
                os.link(temp, target)
            except OSError as error:
                if error.errno not in UNSUPPORTED:
                    raise
                # EPERM can also mean a policy denied the link on a regular disk.
                if error.errno == errno.EPERM and not file_modes_unsupported(
                    target.parent
                ):
                    raise
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    os.close(fd)
                    os.replace(temp, target)
                except BaseException:
                    target.unlink(missing_ok=True)
                    raise
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def check_space(sizes):
    """Stop before any download if a disk cannot hold everything that is missing.

    A disk that cannot be read is not checked. The download itself reports the problem.
    """
    disks = {}
    for folder, size in sizes:
        try:
            folder = Path(folder)
            while not folder.exists():
                if folder.parent == folder:
                    raise SetupError("The disk for this setup is not available.")
                folder = folder.parent
            disk = disks.setdefault(folder.stat().st_dev, [folder, 0])
        except OSError:
            continue
        disk[1] += size
    for folder, size in disks.values():
        # Leave a little room, but do not refuse small files because of it.
        needed = size + min(SPARE_SPACE, size // 10)
        try:
            missing = needed - shutil.disk_usage(folder).free
        except OSError:
            continue
        if size and missing > 0:
            raise SpaceError(folder, missing)


def options_without_space(base, options):
    """Check the base, then return the options that do not fit on the disk after it."""
    check_space(base)
    failures, needed = {}, list(base)
    for name, sizes in options.items():
        try:
            check_space([*needed, *sizes])
        except SetupError as error:
            failures[name] = error
        else:
            needed += sizes
    return failures


def missing_space(base, options):
    """Return the error for each choice of options that does not fit, or None."""
    result = {}
    for count in range(len(options) + 1):
        for names in combinations(options, count):
            error = None
            try:
                check_space(
                    [*base, *(size for name in names for size in options[name])]
                )
            except SetupError as problem:
                error = problem
            result[frozenset(names)] = error
    return result


def folder_size(folder, *skip):
    total = 0
    for path, folders, files in os.walk(folder):
        folders[:] = [name for name in folders if Path(path) / name not in skip]
        for name in files:
            try:
                total += os.lstat(Path(path) / name).st_size
            except OSError:
                continue  # It can disappear while another program runs.
    return total


def usable_model(path):
    """Return whether a model file is complete enough to load. It can be any build."""
    path = Path(path)
    try:
        if not path.is_file():
            return False
        if path.suffix.lower() == ".safetensors":
            return safetensors_header(path) is not None
        with path.open("rb") as file:
            start = file.read(2)
        # PyTorch saves zip files, whose index is at the end.
        return is_zipfile(path) if start == b"PK" else bool(start)
    except OSError:
        return False


def install_marker(workspace):
    """Return the file that exists while an installation is unfinished."""
    marker = workspace.parent / f".{workspace.name}.telechant-install.json"
    earlier = marker.with_name(f".{workspace.name}.telecomfy-install.json")
    # The installation can have started before the project was renamed.
    return earlier if earlier.exists() and missing_file(marker) else marker


def missing_file(path):
    return not path.exists() and not path.is_symlink()


def check_existing(path):
    """A file that someone put there stays, so setup cannot repair a broken one."""
    if not missing_file(path) and not usable_model(path):
        raise AssetVerificationError(
            f"The existing {path.name} is incomplete. Move it away, then retry."
        )


def has_models(*folders):
    """Return whether ComfyUI may find a usable model in these folders."""
    return any(
        Path(name).suffix.lower() in MODEL_FILES and usable_model(Path(path) / name)
        for folder in folders
        for path, _, files in os.walk(folder, followlinks=True)
        for name in files
    )


def missing_files(files):
    return [(asset, target) for asset, target in files if missing_file(target)]


def total_size(files):
    return sum(asset.size for asset, _ in files)


def file_sizes(files):
    return [(target.parent, asset.size) for asset, target in files]


def install_asset(asset, target):
    if not missing_file(target):
        check_existing(target)
        return

    def download(file):
        digest = hashlib.sha256()
        length = 0
        with urlopen(asset.url, timeout=60) as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                length += len(chunk)
                if length > asset.size:
                    raise AssetVerificationError(
                        f"Unexpected download size: {asset.name}"
                    )
                digest.update(chunk)
                file.write(chunk)
        if length != asset.size or digest.hexdigest() != asset.sha256:
            raise AssetVerificationError(f"Download verification failed: {asset.name}")

    atomic_new(target, download)


def safetensors_header(path):
    sizes = {
        "BOOL": 1,
        "U8": 1,
        "I8": 1,
        "F8_E4M3": 1,
        "F8_E5M2": 1,
        "U16": 2,
        "I16": 2,
        "F16": 2,
        "BF16": 2,
        "U32": 4,
        "I32": 4,
        "F32": 4,
        "U64": 8,
        "I64": 8,
        "F64": 8,
    }
    try:
        with path.open("rb") as file:
            length = int.from_bytes(file.read(8), "little")
            available = os.fstat(file.fileno()).st_size - 8 - length
            if not 0 < length <= 16 * 1024 * 1024 or available <= 0:
                return None
            header = json.loads(file.read(length))
        ranges = []
        for key, info in header.items():
            if key == "__metadata__":
                continue
            start, end = info["data_offsets"]
            shape = info["shape"]
            width = sizes.get(info["dtype"])
            if (
                type(start) is not int
                or type(end) is not int
                or not 0 <= start <= end <= available
                or not isinstance(shape, list)
                or not all(type(n) is int and n >= 0 for n in shape)
                or width is None
                or end - start != prod(shape) * width
            ):
                return None
            ranges.append((start, end))
        offset = 0
        for start, end in sorted(ranges):
            if start != offset:
                return None
            offset = end
        return header if offset == available else None
    except (AttributeError, KeyError, OSError, ValueError, TypeError):
        return None


def compatible_checkpoint(path):
    if path.suffix.lower() != ".safetensors" or not (
        header := safetensors_header(path)
    ):
        return False
    try:
        shape = header["model.diffusion_model.input_blocks.0.0.weight"]["shape"]
        return (
            shape[1] == 4
            and any(
                key.startswith(("conditioner.embedders.", "cond_stage_model."))
                for key in header
            )
            and any(key.startswith("first_stage_model.") for key in header)
        )
    except (KeyError, IndexError, TypeError):
        return False


def choose_checkpoint(loader, current, explicit=None):
    if explicit:
        if explicit not in loader or not loader[explicit]:
            raise SetupError(
                "The selected checkpoint is not on this workspace's loader list."
            )
        return explicit
    if current in loader and loader[current]:
        return current
    return next(
        (
            name
            for name, path in sorted(loader.items())
            if path and compatible_checkpoint(Path(path))
        ),
        None,
    )


def host_backend(system, machine, requested):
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
    found = set()
    if system == "Linux":
        for path in Path("/sys/class/drm").glob("card[0-9]*/device/vendor"):
            try:
                gpu = {"0x10de": "nvidia", "0x1002": "amd"}.get(
                    path.read_text().strip()
                )
            except OSError:
                continue
            if gpu:
                found.add(gpu)
    elif system == "Windows":
        shell = shutil.which("powershell.exe")
        if shell:
            try:
                devices = subprocess.check_output(
                    [
                        shell,
                        "-NoProfile",
                        "-Command",
                        "(Get-CimInstance Win32_VideoController).PNPDeviceID",
                    ],
                    env=child_environment(os.environ),
                    text=True,
                    timeout=10,
                    stderr=subprocess.DEVNULL,
                ).upper()
            except (OSError, subprocess.SubprocessError):
                devices = ""
            if "VEN_1002" in devices:
                found.add("amd")
            if "VEN_10DE" in devices:
                found.add("nvidia")
    if found == {"amd"} and system == "Windows":
        raise SetupError(
            "For Windows AMD, supply an installed official ROCm Portable workspace, or explicitly choose --backend cpu."
        )
    if len(found) == 1 and found <= supported:
        return found.pop()
    choices = ", ".join(sorted(supported))
    raise SetupError(
        f"Could not identify one supported GPU. Choose --backend from {choices}, or supply an existing workspace."
    )


def python_version(python):
    """Return the version of a Python, or None if it does not tell a clear one."""
    try:
        # With -S, files of installed packages cannot add their own output.
        output = subprocess.run(
            [
                *(str(python), "-I", "-S", "-c"),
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


def install_comfy(workspace, backend, environment, restore=False):
    if sys.prefix == sys.base_prefix or version("comfy-cli") != CLI_VERSION:
        raise SetupError(
            "Run setup in the separate TeleChant virtual environment with the locked dependencies."
        )
    with TemporaryDirectory(prefix="telechant-cli-") as config:
        subprocess.run(
            [
                sys.executable,
                "-c",
                INSTALL,
                config,
                ENGINE_PYTHON,
                str(environment),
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
            cwd=workspace.parent,
            env=launch_environment(os.environ),
            check=True,
        )
    if git_value(workspace, "rev-parse", "HEAD") != COMFY_COMMIT:
        raise SetupError(
            "The installed ComfyUI checkout does not match the approved revision."
        )


def git_value(workspace, *args):
    return subprocess.check_output(
        ["git", "-C", str(workspace), *args],
        env=child_environment(os.environ),
        text=True,
        stderr=subprocess.DEVNULL,
    ).strip()


def inspect_workspace(workspace, args, port=None):
    python, environment, portable = interpreter(
        workspace, platform.system(), os.environ
    )
    env = launch_environment(os.environ, environment)
    cwd = workspace.parent if portable else workspace
    if not running_workspace(
        workspace, port or configured_port(os.environ.get("COMFYUI_PORT"))
    ):
        probe = probe_backend(python, cwd, args, env)
        if probe is None and "--cpu" not in args:
            raise SetupError(
                "The selected Python could not find a supported GPU. Check its PyTorch/driver or explicitly configure --cpu."
            )
    result = subprocess.run(
        [str(python), "-s", "-c", CATALOG, str(workspace), *args],
        cwd=cwd,
        env=child_environment(env),
        check=True,
        capture_output=True,
        timeout=60,
    )
    return python, cwd, env, json.loads(result.stdout.splitlines()[-1])


def read_settings(path):
    """Return the settings as the Bot gets them, also if they name other variables."""
    return {**DotEnv(path, override=False).dict(), **os.environ}


def keeps_settings(bindings, updated, updates):
    new_bindings = [
        (binding.key, binding.value)
        for binding in parse_stream(io.StringIO(updated))
        if binding.key is not None
    ]
    before = dict(bindings) | updates
    after = dict(new_bindings)
    # The running process may already have loaded these keys from the old file.
    # Resolve both versions against the same environment without those copies.
    environment = {key: value for key, value in os.environ.items() if key not in before}

    def resolved(pairs):
        values = {}
        for key, value in pairs:
            values[key] = (
                None
                if value is None
                else "".join(
                    atom.resolve(values | environment)
                    for atom in parse_variables(value)
                )
            )
        return values

    return after == before and resolved(new_bindings) == (resolved(bindings) | updates)


class EnvCaseError(SetupError):
    """Windows cannot distinguish differently cased environment keys."""


def write_env(path, original, updates, *, before_replace=None):
    updates = {key: str(value) for key, value in updates.items() if value is not None}
    data = original or b""
    saved = data

    def change(temp):
        nonlocal saved
        for key, value in updates.items():
            set_key(str(temp), key, value)
        if before_replace is None:
            return
        saved = temp.read_bytes()
        try:
            # Match the universal newline handling used when loading .env.
            old_text = io.StringIO(data.decode("utf-8"), newline=None)
            bindings = [
                (binding.key, binding.value)
                for binding in parse_stream(old_text)
                if binding.key is not None
            ]
            if platform.system() == "Windows" and any(
                key.upper() in {"COMFYUI_DIR", "COMFYUI_PORT"} and key != key.upper()
                for key, _ in bindings
            ):
                raise EnvCaseError(
                    "ComfyUI configuration keys must be uppercase on Windows."
                )
            new_text = io.StringIO(saved.decode("utf-8"), newline=None).read()
            if keeps_settings(bindings, new_text, updates):
                return
        except UnicodeError:
            pass
        raise SetupError(
            "Could not read the settings back without changing other .env settings."
        )

    replace_env(path, original, data, change, before_replace=before_replace)
    return saved if before_replace is not None else None


def replace_env(path, original, data, change=lambda temp: None, *, before_replace=None):
    """Write .env in one step, if it still has the original content."""
    temp = None
    try:
        # Git ignores this name, because a copy that stays behind has the token.
        with NamedTemporaryFile(
            dir=path.parent, prefix=".telechant-", delete=False
        ) as file:
            temp = Path(file.name)
            file.write(data)
        change(temp)
        changed = SetupError(".env changed during setup. Review it and retry.")

        def check_original():
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise changed
            if (path.read_bytes() if path.exists() else None) != original:
                raise changed

        check_original()
        if before_replace:
            before_replace()
            check_original()
        if original is None:
            try:
                atomic_new(path, lambda file: file.write(temp.read_bytes()))
            except FileExistsError:
                raise changed from None
        else:
            temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def json_new(path, value):
    atomic_new(path, lambda file: file.write(json_bytes(value)))


def json_replace(path, value, original):
    replace_bytes(path, json_bytes(value), original)


def linked_files(path):
    """Return the other settings beside a path that are the same file by a link.

    The file system compares them, because it may ignore the case of a name. Raise
    OSError if the folder cannot be listed.
    """
    with os.scandir(path.parent) as entries:
        entries = {
            entry.name: Path(entry.path)
            for entry in entries
            if entry.name.lower().endswith(".json") or entry.name.lower() == ".env"
        }
    if path.name not in entries:  # The folder may list it in another case.
        for name in [name for name in entries if name.lower() == path.name.lower()]:
            del entries[name]
    entries.pop(path.name, None)
    # The token is in the folder of the program, above the one with the files.
    return [
        other
        for other in (*entries.values(), path.parent.parent / ".env")
        if (other.is_symlink() or path.is_symlink()) and leads_to(other, path)
    ]


def leads_to(other, path):
    """Return whether another file is this one, also if this one does not exist yet."""
    try:
        if path.exists():
            return os.path.samefile(other, path)
        target = other.resolve()
        return target.name.lower() == path.name.lower() and os.path.samefile(
            target.parent, path.parent
        )
    except (OSError, RuntimeError):  # Its target is missing, or it goes in a circle.
        return False


def replace_bytes(path, data, original):
    """Replace a file at once if nobody changed it since it was read."""
    try:
        shared = bool(linked_files(path))
    except OSError:  # Then no link may lead to anything else in this folder.
        shared = path.is_symlink() and os.path.samefile(
            path.resolve().parent, path.parent
        )
    if not shared:
        path = path.resolve()  # A link stays a link, unless it leads to a file in use.
    if not os.access(path, os.W_OK):
        raise SetupError(f"{path.name} is read-only.")
    with NamedTemporaryFile(
        dir=path.parent, prefix=".telechant-", delete=False
    ) as file:
        temp = Path(file.name)
        try:
            file.write(data)
            file.close()
            if path.read_bytes() != original:
                raise SetupError(f"{path.name} changed during setup. Retry.")
            shutil.copymode(path, temp)
            temp.replace(path)
        finally:
            file.close()
            temp.unlink(missing_ok=True)


def keep_copy(path, original):
    """Keep a file under another name. Nothing here ever deletes it."""
    stem, number = path.name.removesuffix(".local.json"), 1
    while os.path.lexists(kept := path.with_name(f"{stem}.old-{number}.local.json")):
        # An earlier attempt may have kept it already. A link is not a copy.
        if not kept.is_symlink() and kept.is_file() and kept.read_bytes() == original:
            break
        number += 1
    else:
        atomic_new(kept, lambda file: file.write(original))
    return kept


def replace_workflow(path, value, original):
    """Write a workflow and keep the previous file."""
    kept = keep_copy(path, original)
    json_replace(path, value, original)
    return kept


def defines_tagger(path):
    """Return whether Python code defines a WDTagger node. Comments do not count."""

    def named(node):
        return isinstance(node, ast.Constant) and node.value == "WDTagger"

    def matches(node):
        if isinstance(node, ast.ClassDef):
            return node.name == "WDTagger"
        if isinstance(node, ast.keyword):  # Schema(node_id="WDTagger")
            return node.arg == "node_id" and named(node.value)
        if isinstance(node, ast.Assign):
            return any(
                (isinstance(target, ast.Name) and target.id == "node_id")
                and named(node.value)
                # NODE_CLASS_MAPPINGS["WDTagger"] = ...
                or (isinstance(target, ast.Subscript) and named(target.slice))
                for target in node.targets
            )
        return isinstance(node, ast.Dict) and any(map(named, node.keys))

    try:
        source = path.read_bytes()
        # Most files stop here, which keeps large nodes fast.
        return b"WDTagger" in source and any(map(matches, ast.walk(ast.parse(source))))
    except (OSError, SyntaxError, ValueError, RecursionError):
        return False


def package_files(node):
    """Yield a node's own Python files, without packages that it brings along."""
    skipped = {"__pycache__", "node_modules", "site-packages", "venv", "tests"}
    for folder, folders, files in os.walk(node):
        folders[:] = [n for n in folders if n not in skipped and n[0] != "."]
        yield from (Path(folder) / name for name in files if name.endswith(".py"))


def find_tagger(folders, allowed=None):
    """Return the start file of an installed WDTagger, whatever its folder is called.

    `allowed` lists the nodes that ComfyUI loads, or is None if it loads all of them.
    """
    found = []
    for folder in folders:
        try:
            nodes = sorted(Path(folder).iterdir())
        except OSError:
            continue
        for node in nodes:
            if node.name.endswith(".disabled") or (
                allowed is not None and node.name not in allowed
            ):
                continue  # ComfyUI does not load these.
            entry = node if node.suffix == ".py" else node / "__init__.py"
            files = [node] if entry == node else package_files(node)
            try:
                if entry.is_file() and any(map(defines_tagger, files)):
                    found.append(entry)
            except OSError:
                continue  # ComfyUI cannot read it either.
    return min(found, key=lambda path: path.parent.name not in NODE_NAMES, default=None)


def bundled_tagger(entry):
    """Return whether this is a copy of the bundled node, which needs our model."""
    source = entry.read_bytes()
    return b"def load_tags(" in source and b"\nMODEL = " in source


def plan_tagger(catalog):
    """Return the start file of the WDTagger to use, and whether it needs our model."""
    folders = catalog["custom_nodes"]
    allowed = (catalog["whitelist"] or []) if catalog["disabled_nodes"] else None
    if (entry := find_tagger(folders, allowed)) is not None:
        return entry, bundled_tagger(entry)
    # Our own node counts also if ComfyUI does not load it now. With a second copy,
    # both would register as soon as it does.
    if (unused := find_tagger(folders, NODE_NAMES)) is not None:
        name = unused.parent.name
        raise SetupError(
            f"The launch flags disable the installed WDTagger node. Add {name} to "
            "--whitelist-custom-nodes, then restart ComfyUI."
        )
    # A host can allow only the earlier name.
    name = next((n for n in NODE_NAMES if allowed is None or n in allowed), None)
    if name is None:
        raise SetupError("The current launch flags disable the bundled WDTagger node.")
    for path in (Path(folder) / known for folder in folders for known in NODE_NAMES):
        if (path / "__init__.py").exists() or (
            path.name != NODE_NAME
            and path.is_dir()
            and any(item.name[0] not in "._" for item in path.iterdir())
        ):
            raise AssetVerificationError(
                f"The existing {path.name} folder has no WDTagger. Review it first."
            )
    return Path(folders[0]) / name / "__init__.py", True


def has_tagger_packages(python, cwd, env):
    try:
        result = subprocess.run(
            [str(python), "-s", "-c", "import timm"],
            cwd=cwd,
            env=child_environment(env),
            capture_output=True,
            timeout=90,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def install_tagger(root, assets, entry, python, cwd, env, flags):
    for asset, target in assets:
        # Existing models may be a compatible local build. The loader probe
        # below verifies them without replacing them with the pinned download.
        if missing_file(target):
            install_asset(asset, target)
    source = root / "custom_nodes" / NODE_NAME
    if not has_tagger_packages(python, cwd, env):
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(python),
                "-r",
                str(source / "requirements.txt"),
            ],
            cwd=cwd,
            env=child_environment(env),
            check=True,
        )
    if not entry.exists():
        atomic_new(
            entry, lambda file: file.write((source / "__init__.py").read_bytes())
        )
    verify_tagger_installation(entry, source / "__init__.py", python, cwd, env, flags)


def verify_tagger_installation(entry, reference, python, cwd, env, flags):
    result = subprocess.run(
        [
            str(python),
            "-s",
            "-c",
            """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
entry, reference = sys.argv.pop(1), sys.argv.pop(1)
import comfy.options
comfy.options.enable_args_parsing()
from safetensors import safe_open
import torch
extension = runpy.run_path(entry)
if extension["WDTagger"].define_schema().node_id != "WDTagger":
    raise ValueError("Unexpected WDTagger schema")
tags = extension["load_tags"]()
if not tags or any(not name or not category for name, category in tags):
    raise ValueError("Invalid WDTagger CSV")
# An older installed copy has the same architecture but no exported factory.
build_model = extension.get("build_model")
if build_model is None:
    build_model = runpy.run_path(reference)["build_model"]
with torch.device("meta"):
    expected = {key: tuple(tensor.shape) for key, tensor in build_model(len(tags)).state_dict().items()}
with safe_open(str(extension["MODEL"]), framework="pt", device="cpu") as model:
    actual = {key: tuple(model.get_slice(key).get_shape()) for key in model.keys()}
if actual != expected:
    raise ValueError("WDTagger weights do not match the model and CSV")
""",
            str(workspace_path(cwd)),
            str(entry),
            str(reference),
            *flags,
        ],
        cwd=cwd,
        env=child_environment(env),
        capture_output=True,
        timeout=90,
    )
    if result.returncode:
        raise AssetVerificationError(
            "WDTagger could not load its existing node, model or tag CSV. "
            "Review the installed files before retrying."
        )


def say(text):
    """Print on any console. Its encoding can lack characters of a path or model."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(text.encode(encoding, "replace").decode(encoding))


def confirm(lines, yes):
    say("\n".join(lines))
    if not yes and input("Apply this host setup? [y/N] ").strip().casefold() != "y":
        raise SetupError("Setup left unchanged.")


@dataclass(frozen=True)
class OptionPlan:
    """What an optional part still needs, or the error that keeps it from working."""

    items: tuple = ()
    size: int = 0
    installed: bool = False
    error: Exception | None = field(default=None, compare=False)


@dataclass(frozen=True)
class SetupPlan:
    items: tuple
    updates: dict
    # Optional parts that are not installed, and why.
    failures: dict = field(default_factory=dict, compare=False)
    # The same plan in parts. The space has an error for each choice that does not fit.
    base: tuple = ()
    size: int = 0
    options: dict = field(default_factory=dict, compare=False)
    space: dict = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class Repair:
    """What is wrong with the generation workflow, and what can take its place."""

    kind: str  # rebuild, checkpoint or upscaler
    cause: str = ""  # Why it must be rebuilt: missing, encoding, format, nodes or names
    old: str = ""  # The model that is not there.
    # The installed models, each with whether it is known to work with the Bot.
    models: tuple = ()
    upscaler: str | None = None  # What a rebuilt workflow uses.
    # The default model, if it can be downloaded.
    asset: object = field(default=None, compare=False)
    error: Exception | None = field(default=None, compare=False)  # Or why it cannot.
    others: tuple = ()  # Other models that are missing as well.
    digest: str | None = None  # The file that this is about.


def digest(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def read_workflow(path):
    """Return the bytes of the workflow, or None without one."""
    try:
        return None if missing_file(path) else path.read_bytes()
    except OSError as error:
        raise WorkflowAccessError(
            f"{path.name} could not be read ({type(error).__name__})."
        ) from None


def parse_workflow(data, works):
    """Return a workflow that the Bot can use, or why there is none."""
    try:
        workflow = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        for encoding in ("utf-8-sig", "utf-16"):
            try:
                if works(json.loads(data.decode(encoding))):
                    return None, "encoding"
            except (ValueError, RecursionError):
                pass
        return None, "format"
    if works(workflow):
        try:
            workflow_models(workflow)
        except ValueError:
            return None, "names"
        return workflow, ""
    canvas = isinstance(workflow, dict) and isinstance(workflow.get("nodes"), list)
    return None, "nodes" if canvas else "format"


def workflow_models(workflow):
    """Return the names of the models by their kind, or raise ValueError."""
    checkpoint = get_widget(find_node(workflow, "CheckpointLoaderSimple"), "ckpt_name")
    upscalers = [
        get_widget(node, "model_name")
        for node in upscale_loaders(workflow, include_custom_outputs=True)
    ]
    extra = workflow.get("extra") or {}
    if not isinstance(extra, dict):
        raise ValueError("Unexpected extra data")
    if not upscalers and extra.get(HIRES_UPSCALER) is not None:
        upscalers = [extra[HIRES_UPSCALER]]
    for name in (checkpoint, *upscalers):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A model has no name")
    return {
        "checkpoint": {checkpoint},
        "upscaler": set(upscalers) - {UPSCALER_PLACEHOLDER},
    }


def refuse_shared(path):
    """Stop if another file of the Bot would change together with the workflow."""
    kept = re.escape(path.name.removesuffix(".local.json")) + r"\.old-\d+\.local\.json"
    try:
        others = linked_files(path)
    except OSError as error:
        raise WorkflowAccessError(
            f"The folder of {path.name} cannot be listed ({type(error).__name__})."
        ) from None
    for other in others:
        # The next copy gets a new number if this one is only a link.
        if not (other.is_symlink() and re.fullmatch(kept, other.name)):
            raise WorkflowAccessError(f"{other.name} and {path.name} are one file.")


def find_repair(path, loaders, models, works, missing):
    """Return the first repair that the workflow needs, or None if it works.

    A missing file counts only if it was there before, which the caller knows.
    """
    data = read_workflow(path)
    if data is None and not missing:
        return None
    usable = {
        kind: [
            name for name, file in sorted(files.items()) if file and usable_model(file)
        ]
        for kind, files in loaders.items()
    }
    known = {
        name
        for name in usable["checkpoints"]
        if compatible_checkpoint(Path(loaders["checkpoints"][name]))
    }

    def default(asset):
        """Return the model to download, or the error that prevents it."""
        target = models / asset.kind / asset.name
        try:
            if not missing_file(target):  # Nothing replaces a file that is there.
                raise AssetVerificationError(f"Move the existing {asset.name} away.")
            check_space([(target.parent, asset.size)])
        except SetupError as error:
            return {"error": error}
        return {"asset": asset}

    def choices(kind):
        """Return the installed models of a kind. Those known to work come first."""
        folder, asset = {
            "checkpoint": ("checkpoints", CHECKPOINT),
            "upscaler": ("upscale_models", UPSCALER),
        }[kind]
        names = sorted(
            (kind == "upscaler" or name in known, name) for name in usable[folder]
        )
        names.sort(key=lambda item: not item[0])
        found = {"models": tuple((name, sure) for sure, name in names)}
        return found if asset.name in usable[folder] else {**found, **default(asset)}

    workflow, cause = (None, "missing") if data is None else parse_workflow(data, works)
    if workflow is None:
        found = Repair(
            "rebuild",
            cause,
            upscaler=next(iter(usable["upscale_models"]), None),
            digest=digest(data),
            **choices("checkpoint"),
        )
    else:
        names = workflow_models(workflow)
        gone = [
            (kind, name)
            for kind, folder in (
                ("checkpoint", "checkpoints"),
                ("upscaler", "upscale_models"),
            )
            for name in sorted(names[kind])
            if name not in usable[folder]
        ]
        if not gone:
            return None
        kind, old = gone[0]
        found = Repair(
            kind,
            old=old,
            others=tuple(name for _, name in gone[1:]),
            digest=digest(data),
            **choices(kind),
        )
    refuse_shared(path)
    if data is not None and not os.access(path, os.W_OK):
        raise WorkflowAccessError(f"{path.name} is read-only.")
    return found


def repaired_workflow(repair, model, data, template, works):
    """Return the new workflow. Nothing is written before it is known to work."""
    if repair.kind == "rebuild":
        workflow = json.loads(template.read_text(encoding="utf-8"))
        fill_models(workflow, checkpoint=model, upscaler=repair.upscaler)
        if repair.upscaler is None:
            omit_example_hires(workflow)
    else:
        workflow = json.loads(data.decode("utf-8"))
        if repair.kind == "checkpoint":
            node = find_node(workflow, "CheckpointLoaderSimple")
            rename_model(node, "ckpt_name", repair.old, model)
        else:
            rename_upscaler(workflow, repair.old, model)
    if (
        repair.kind != "rebuild"
        and repair.old in workflow_models(workflow)[repair.kind]
    ):
        raise SetupError("The old model is still in the workflow.")
    if not works(workflow):
        raise SetupError("The repaired workflow would not work.")
    return workflow


def write_repair(path, workflow, original, works):
    """Write a workflow and read it again. If it does not work, put the old one back."""
    kept = None if original is None else keep_copy(path, original)
    if original is None:
        json_new(path, workflow)
    else:
        json_replace(path, workflow, original)
    written = json_bytes(workflow)
    try:
        now = path.read_bytes()
        if works(json.loads(now.decode("utf-8"))):
            return kept
    except (OSError, ValueError):
        now = None
    try:
        if (now or path.read_bytes()) != written:  # Someone else saved it meanwhile.
            raise RepairChangedError(f"{path.name} changed during the repair.")
        if original is None:
            path.unlink()
        else:
            replace_bytes(path, original, written)
    except OSError:
        if kept is None:
            raise
        raise RestoreError(kept) from None
    raise SetupError("The repaired workflow did not work. The old one is back.")


def failure_text(error):
    # Subprocess exception arguments can contain host-specific environment details.
    return str(error) if isinstance(error, SetupError) else type(error).__name__


def asset_label(asset):
    return f"{asset.name} ({asset.size:,} bytes)"


def setup(args, root=ROOT, *, preview=False, progress=None):
    from upgrade import unfinished_upgrade

    place = getattr(args, "files", None) or data_folder(root)
    config = root / ".env"
    original = config.read_bytes() if config.is_file() else None
    values = read_settings(config)
    try:
        port = configured_port(values.get("COMFYUI_PORT"))
    except ValueError as error:
        raise SetupError(str(error)) from None
    # The next start would replace what is chosen here.
    unfinished = SetupError(
        "The upgrade is not finished. Correct or remove the old workflow settings "
        "that TeleChant named at its start, then restart it."
    )
    if unfinished_upgrade(place, values, (WORKFLOW,)):
        raise unfinished
    configured = values.get("COMFYUI_DIR")
    requested = args.workspace or configured
    if not requested or requested == "/path/to/ComfyUI":
        raise SetupError(
            "Specify --workspace with the installed ComfyUI path or a new destination."
        )
    workspace = workspace_path(Path(requested).expanduser().resolve())
    if (
        configured
        and configured != "/path/to/ComfyUI"
        and workspace_path(Path(configured).expanduser().resolve()) != workspace
    ):
        raise SetupError(
            "The configured ComfyUI workspace differs from --workspace. Review .env first."
        )
    if config.is_symlink():
        raise SetupError("Use a regular .env file in this TeleChant installation.")
    template = root / "examples" / "text-to-image-hires.json"
    workflow_file = place / WORKFLOW
    marker = install_marker(workspace)
    flags = parse_launch_args(values.get("COMFY_LAUNCH_ARGS") or "")
    lines = [f"ComfyUI workspace: {workspace}"]
    inspected = None
    failures = {}  # Optional parts that are skipped. Nothing is added back later.
    offered = None  # The downloads that were confirmed before installing ComfyUI.
    confirmed = args.yes
    cpu_flag = False
    if marker.exists() or not (workspace / "main.py").is_file():
        restore = marker.is_file()
        if restore:
            receipt = json.loads(marker.read_text(encoding="utf-8"))
            backend = receipt.get("backend")
            if (
                receipt != {"commit": COMFY_COMMIT, "backend": backend}
                or backend not in GPU_FLAGS
            ):
                raise SetupError(
                    "Unexpected setup marker. Review the destination before retrying."
                )
        else:
            backend = host_backend(platform.system(), platform.machine(), args.backend)
        if workspace.exists() and (
            not restore
            or git_value(workspace, "config", "--get", "remote.origin.url")
            != COMFY_SOURCE
        ):
            raise SetupError(
                "Choose a new workspace. Setup will not install over an existing directory."
            )
        cpu_flag = backend == "cpu"
        if cpu_flag and "--cpu" not in flags:
            flags.append("--cpu")
        if (
            restore
            and (workspace / "main.py").is_file()
            and git_value(workspace, "rev-parse", "HEAD") == COMFY_COMMIT
        ):
            try:
                inspected = inspect_workspace(workspace, flags, port)
            except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
                pass
        if inspected is None:
            if getattr(getattr(args, "repairs", None), "chosen", None) is not None:
                raise RepairChangedError("ComfyUI is not installed any more.")
            environment = choose_environment(workspace)
            # ComfyUI reports its folders only after it is installed. Until then, a
            # model is counted only if nothing else can turn up to be used instead.
            base, unknown = model_folders(workspace, flags)
            new_models = base / "models"
            _, new_output = comfy_folders(workspace, flags)

            def new_files(*assets):
                return missing_files(
                    [(a, new_models / a.kind / a.name) for a in assets]
                )

            def own_checkpoint():
                return has_models(
                    new_models / "checkpoints", new_output / "checkpoints"
                )

            def own_upscaler():
                return has_models(new_models / "upscale_models")

            def own_tagger():
                entry = find_tagger([base / "custom_nodes"])
                return entry is not None and not bundled_tagger(entry)

            downloads = {}
            certain = {}
            for name, wanted, assets, own in (
                (None, True, (CHECKPOINT,), own_checkpoint),
                ("Upscaler", args.upscale, (UPSCALER,), own_upscaler),
                ("WDTagger", args.tagger, TAGGER_ASSETS, own_tagger),
            ):
                if not wanted:
                    continue
                try:
                    downloads[name] = new_files(*assets)
                    certain[name] = not unknown and not own()
                except OSError as error:
                    if name is None:
                        raise
                    failures[name] = error
            sizes = {
                name: file_sizes(files) if certain[name] else []
                for name, files in downloads.items()
                if name not in failures
            }
            present = folder_size(workspace, workspace / "models", new_models)
            engine_space = max(0, ENGINE_SPACE[backend] - present)
            base_sizes = [(workspace, engine_space), *sizes.pop(None)]

            def labels(name):
                note = "" if certain[name] else ", if missing"
                return tuple(asset_label(asset) + note for asset, _ in downloads[name])

            option_plans = {
                name: (
                    OptionPlan(error=failures[name])
                    if name in failures
                    else OptionPlan(labels(name), total_size(downloads[name]))
                )
                for name in downloads.keys() | failures.keys()
                if name is not None
            }
            failures.update(options_without_space(base_sizes, sizes))
            offered = set()
            planned_items = []
            for name, files in downloads.items():
                if name in failures:
                    continue
                offered.update(asset for asset, _ in files)
                planned_items += labels(name)
            space = f"about {engine_space / GIB:.1f} GiB of disk space"
            engine = f"ComfyUI v{COMFY_VERSION} ({backend}; {space})"
            if preview:
                return SetupPlan(
                    (engine, *planned_items),
                    {},
                    failures,
                    (engine, *labels(None)),
                    total_size(downloads[None]),
                    option_plans,
                    missing_space(base_sizes, sizes),
                )
            confirm(
                [
                    *lines,
                    f"Install official {engine}",
                    *[f"Download: {item}" for item in planned_items],
                    *[
                        f"Skip {name}: {failure_text(error)}"
                        for name, error in failures.items()
                    ],
                ],
                confirmed,
            )
            confirmed = True
            workspace.parent.mkdir(parents=True, exist_ok=True)
            if not restore:
                json_new(marker, {"commit": COMFY_COMMIT, "backend": backend})
            if progress is not None:
                progress("setup_progress", item=f"ComfyUI v{COMFY_VERSION}")
            install_comfy(workspace, backend, environment, restore=workspace.exists())

    python, cwd, process_env, catalog = inspected or inspect_workspace(
        workspace, flags, port
    )
    models = Path(catalog["models"])
    loaders = catalog["loaders"]

    def install(asset, target):
        if progress is not None:
            progress("setup_progress", item=asset_label(asset))
        install_asset(asset, target)

    if repairs := getattr(args, "repairs", None):
        # A new installation has no workflow yet, so that is nothing to repair.
        expected = repairs.expected and not marker.exists()
        found = find_repair(workflow_file, loaders, models, repairs.works, expected)
        if repairs.chosen is not None:
            if found is None:
                return SetupPlan((), {})  # Someone else repaired it.
            if found != repairs.chosen:
                raise RepairChangedError("The workflow or the models changed.")
            repairs.authorize()
            model = repairs.model
            if model is None:
                if found.error is not None:
                    raise found.error
                asset = found.asset
                for file, target in missing_files(
                    [(asset, models / asset.kind / asset.name)]
                ):
                    install(file, target)
                model = asset.name
                if not usable_model(models / asset.kind / asset.name):
                    raise AssetVerificationError("The new model cannot be used.")
                if model == found.old:
                    return SetupPlan((), {})  # The workflow names it already.
            data = read_workflow(workflow_file)
            if digest(data) != found.digest:
                raise RepairChangedError("The workflow changed.")
            refuse_shared(workflow_file)  # The download can take long.
            workflow = repaired_workflow(found, model, data, template, repairs.works)
            kept = write_repair(workflow_file, workflow, data, repairs.works)
            return SetupPlan((kept.name,) if kept else (), {})
        if found is not None:
            raise RepairNeeded(found)
    available = {
        name: path
        for name, path in loaders["checkpoints"].items()
        if path and usable_model(path)
    }
    original_workflow = workflow_file.read_bytes() if workflow_file.exists() else None
    try:
        workflow = json.loads(
            (original_workflow or template.read_bytes()).decode("utf-8")
        )
    except ValueError:
        raise SetupError(
            f"{workflow_file.name} is not valid JSON in UTF-8. Save it again as UTF-8."
        ) from None
    current = get_widget(find_node(workflow, "CheckpointLoaderSimple"), "ckpt_name")
    from_example = original_workflow is None
    if args.upscale and not from_example:
        # Setup leaves out hires until there is an upscaler. Add it to an unedited file.
        example = json.loads(template.read_text(encoding="utf-8"))
        fill_models(example, checkpoint=current)
        plain = deepcopy(example)
        omit_example_hires(plain)
        if workflow in (plain, earlier_example(plain)):
            workflow, from_example = example, True
    if (
        original_workflow is not None
        and current in available
        and args.checkpoint
        and args.checkpoint != current
    ):
        raise SetupError(
            "Setup does not replace checkpoints configured in an existing custom workflow."
        )
    checkpoint = choose_checkpoint(available, current, args.checkpoint)
    todo = []
    if not checkpoint:
        checkpoint = CHECKPOINT.name
        target = models / CHECKPOINT.kind / CHECKPOINT.name
        check_existing(target)
        todo.append((CHECKPOINT, target))
    available_upscalers = {
        name
        for name, path in loaders["upscale_models"].items()
        if path and usable_model(path)
    }
    # The workflow also names the upscaler for the Hires button.
    selected_upscalers = {
        get_widget(node, "model_name")
        for node in upscale_loaders(workflow, include_custom_outputs=True)
    } or {(workflow.get("extra") or {}).get(HIRES_UPSCALER, UPSCALER_PLACEHOLDER)}
    if missing := selected_upscalers - available_upscalers - {UPSCALER_PLACEHOLDER}:
        raise MissingUpscalerError(missing)
    if not args.upscale and any(
        get_widget(node, "model_name") == UPSCALER_PLACEHOLDER
        for node in upscale_loaders(workflow, include_custom_outputs=True)
    ):
        # Images without hires need a workflow that works without this path.
        plain = deepcopy(workflow)
        try:
            omit_example_hires(plain)
            left = upscale_loaders(plain, include_custom_outputs=True)
        except (KeyError, ValueError):
            left = True
        if left:
            raise SetupError(
                "The workflow needs an upscaler. Choose one in the workflow."
            )
    upscaler = None
    tagger = None
    bundled = False
    tag_workflow = place / TAGGER_WORKFLOW

    def plan_upscaler():
        nonlocal upscaler
        upscaler = next(iter(sorted(available_upscalers)), None)
        if upscaler is not None:
            return []
        upscaler = UPSCALER.name
        target = models / UPSCALER.kind / UPSCALER.name
        check_existing(target)
        return [(UPSCALER, target)]

    def plan_wd_tagger():
        nonlocal tagger, bundled
        if unfinished_upgrade(place, values, (TAGGER_WORKFLOW,)):
            raise unfinished
        tagger, bundled = plan_tagger(catalog)
        if not bundled:
            return []
        return [(asset, models / asset.kind / asset.name) for asset in TAGGER_ASSETS]

    def to_download(files):
        """Return what is missing. Every download of setup passes this check."""
        files = missing_files(files)
        if new := [
            a.name for a, _ in files if offered is not None and a not in offered
        ]:
            raise SetupError(
                f"The confirmed list did not include {', '.join(new)}. "
                "Start setup again to review the new list."
            )
        return files

    todo = to_download(todo)
    # What each option still has to download. Skipped options are not in here.
    options = {}
    for name, wanted, plan_option in (
        (
            "Upscaler",
            args.upscale and UPSCALER_PLACEHOLDER in selected_upscalers,
            plan_upscaler,
        ),
        ("WDTagger", args.tagger, plan_wd_tagger),
    ):
        if wanted and name not in failures:
            try:
                options[name] = to_download(plan_option())
            except (SetupError, OSError) as error:
                failures[name] = error
    wanted_files = dict(options)  # Also those that do not fit on the disk.
    option_sizes = {name: file_sizes(files) for name, files in options.items()}
    full = options_without_space(file_sizes(todo), option_sizes)
    failures.update(full)
    for name in full:
        del options[name]

    def with_models(upscaler):
        filled = deepcopy(workflow)
        fill_models(
            filled,
            checkpoint=checkpoint,
            missing=() if current in available else (current,),
            upscaler=upscaler,
        )
        if (
            from_example
            and upscaler is None
            and UPSCALER_PLACEHOLDER in selected_upscalers
        ):
            omit_example_hires(filled)
        return filled

    planned_upscaler = upscaler if "Upscaler" in options else None

    def file_name(model):
        return PureWindowsPath(str(model)).name  # Groups see this too.

    changes = []
    if original_workflow is not None:
        filled = with_models(None)
        new = get_widget(find_node(filled, "CheckpointLoaderSimple"), "ckpt_name")
        if new != current:
            changes.append(
                f"{WORKFLOW} checkpoint: {file_name(current)} -> {file_name(new)}"
            )

    def upscaler_changes(name):
        if original_workflow is None or with_models(name) == with_models(None):
            return []
        return [f"{WORKFLOW} upscaler: {file_name(name)}"]

    described_upscalers = sorted(
        selected_upscalers - {UPSCALER_PLACEHOLDER}
        | ({planned_upscaler} if planned_upscaler else set())
    )
    selected = [
        *lines,
        f"Checkpoint: {checkpoint}",
        "Upscaler: " + (", ".join(described_upscalers) or "not selected"),
    ]
    for files in (todo, *options.values()):
        for asset, target in files:
            selected.append(f"Download {asset_label(asset)} -> {target}")
    if "WDTagger" in options:
        selected.append(
            f"Check WDTagger and install missing node/dependencies in {python.parent.parent}; dependency size varies."
            if bundled
            else f"Use the installed WDTagger: {tagger}"
        )
    selected += [
        f"Change {change} (the old file is kept)"
        for change in (*changes, *upscaler_changes(planned_upscaler))
    ]
    selected += [
        f"Skip {name}: {failure_text(error)}" for name, error in failures.items()
    ]
    selected.append(f"Save first-image setup in {place}.")
    updates = {
        "COMFYUI_DIR": (
            requested if configured and configured != "/path/to/ComfyUI" else workspace
        ),
    }
    if cpu_flag and "--cpu" not in parse_launch_args(
        values.get("COMFY_LAUNCH_ARGS") or ""
    ):
        updates["COMFY_LAUNCH_ARGS"] = (
            values.get("COMFY_LAUNCH_ARGS")
            or "--listen 127.0.0.1 --preview-method auto"
        ) + " --cpu"
    if preview:
        base = [asset_label(asset) for asset, _ in todo]
        if marker.is_file():
            base.append("TeleChant installation configuration")
        if not workflow_file.exists():
            base.append("TeleChant default workflow")
        base += changes

        def tagger_items():
            files = wanted_files["WDTagger"]
            items = [asset_label(asset) for asset, _ in files]
            if bundled:
                if not tagger.is_file() or not has_tagger_packages(
                    python, cwd, process_env
                ):
                    items.append("WDTagger node / dependencies (sizes vary)")
                elif not files:
                    reference = root / "custom_nodes" / NODE_NAME / "__init__.py"
                    verify_tagger_installation(
                        tagger, reference, python, cwd, process_env, flags
                    )
            if not tag_workflow.exists():
                items.append("WDTagger workflow")
            elif repairs and not repairs.tagger_works():
                raise TaggerWorkflowError(f"{tag_workflow.name} does not work.")
            return items

        def upscaler_items():
            files = wanted_files["Upscaler"]
            return [
                *(asset_label(asset) for asset, _ in files),
                *upscaler_changes(upscaler),
            ]

        option_plans = {}
        for name, wanted, describe in (
            ("Upscaler", args.upscale, upscaler_items),
            ("WDTagger", args.tagger, tagger_items),
        ):
            if not wanted:
                continue
            if name in wanted_files:
                try:
                    items = tuple(describe())
                except (SetupError, OSError, subprocess.SubprocessError) as error:
                    failures[name] = error
                    del wanted_files[name]
                else:
                    option_plans[name] = OptionPlan(
                        items,
                        total_size(wanted_files[name]),
                        installed=name == "WDTagger" and not items,
                    )
                    continue
            # Without a plan or an error, the workflow already has its upscaler.
            error = failures.get(name)
            option_plans[name] = OptionPlan(installed=error is None, error=error)
        return SetupPlan(
            (
                *base,
                *(
                    item
                    for name, option in option_plans.items()
                    if name not in failures
                    for item in option.items
                ),
            ),
            updates,
            failures,
            tuple(base),
            total_size(todo),
            option_plans,
            missing_space(
                file_sizes(todo),
                {name: option_sizes[name] for name in wanted_files},
            ),
        )

    confirm(selected, confirmed)
    prepare_data(place)
    saved_workflow = original_workflow

    def save_workflow(value):
        nonlocal saved_workflow
        if saved_workflow is None:
            json_new(workflow_file, value)
        elif value == json.loads(saved_workflow):
            return
        elif saved_workflow == original_workflow:
            replace_workflow(workflow_file, value, saved_workflow)
        else:  # This run wrote the file, and already kept an older one.
            json_replace(workflow_file, value, saved_workflow)
        saved_workflow = workflow_file.read_bytes()

    for asset, target in todo:
        install(asset, target)
    save_workflow(with_models(None))
    if progress is not None:
        progress("setup_configuring")
    # The base is complete here. Whatever happens to an option, it stays.
    write_env(config, original, updates)
    marker.unlink(missing_ok=True)

    def prepare_upscaler():
        for asset, target in options["Upscaler"]:
            install(asset, target)
        save_workflow(with_models(upscaler))

    def prepare_tagger():
        if progress is not None:
            progress("setup_progress", item="WDTagger")
        if bundled:
            install_tagger(
                root, options["WDTagger"], tagger, python, cwd, process_env, flags
            )
        if not tag_workflow.exists():
            example = root / "examples" / "image-to-text.json"
            json_new(tag_workflow, json.loads(example.read_text(encoding="utf-8")))

    for name, prepare in (("Upscaler", prepare_upscaler), ("WDTagger", prepare_tagger)):
        if name in options:
            try:
                prepare()
            except Exception as error:
                failures[name] = error
    say(
        "Host setup complete. Supply TELEGRAM_BOT_TOKEN in .env if needed, then start TeleChant."
    )
    if "WDTagger" in options and "WDTagger" not in failures:
        say(
            "Restart ComfyUI when convenient if it was running before WDTagger was installed."
        )
    return SetupPlan((), updates, failures)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workspace", help="An existing ComfyUI workspace or a new installation path"
    )
    parser.add_argument(
        "--backend",
        choices=GPU_FLAGS,
        help="Override GPU detection for a new installation",
    )
    parser.add_argument(
        "--checkpoint", help="Select an installed checkpoint by its ComfyUI loader name"
    )
    parser.add_argument(
        "--upscale", action="store_true", help="Prepare an optional upscaler"
    )
    parser.add_argument(
        "--tagger", action="store_true", help="Prepare the optional WDTagger"
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Confirm the advertised host installation (automation)",
    )
    args = parser.parse_args()
    from upgrade import upgrade_settings

    try:
        with file_lock(HOST_LOCK, timeout=0):
            files = prepare_data(data_folder(ROOT))
            for message in upgrade_settings(ROOT, read_settings(ROOT / ".env"), files):
                say(message)
            failures = setup(args).failures
    except DataFolderError as error:
        raise SystemExit(f"Setup failed: {error}") from None
    except (
        SetupError,
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        StopIteration,
        subprocess.SubprocessError,
    ) as error:
        raise SystemExit(f"Setup failed: {failure_text(error)}") from None
    except (KeyboardInterrupt, EOFError):
        raise SystemExit("Setup interrupted.") from None
    if failures:
        # Scripts must notice that something they asked for is missing.
        raise SystemExit(
            "\n".join(
                f"Not installed: {name}. {failure_text(error)}"
                for name, error in failures.items()
            )
        )


if __name__ == "__main__":
    main()
