"""Prepare TeleComfy on the host. This entry point never contacts Telegram."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from importlib.metadata import version
from math import prod
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile, TemporaryDirectory, gettempdir
from urllib.request import urlopen

from dotenv import set_key
from dotenv.main import DotEnv

from comfy_launch import (
    interpreter,
    launch_environment,
    parse_launch_args,
    probe_backend,
    workspace_path,
)
from workflow_defaults import (
    HIRES_UPSCALER,
    UPSCALER_PLACEHOLDER,
    fill_models,
    find_node,
    get_widget,
    omit_example_hires,
    upscale_loaders,
)

ROOT = Path(__file__).resolve().parent
COMFY_SOURCE = "https://github.com/Comfy-Org/ComfyUI"
COMFY_VERSION = "0.50.0"
COMFY_COMMIT = "908b255d84823bcd8449ce149bdd1ef3706a6490"
CLI_VERSION = "1.33.0"
GPU_FLAGS = {"mac": "--m-series", "nvidia": "--nvidia", "amd": "--amd", "cpu": "--cpu"}
NODE_NAME = "telecomfy_wd_tagger"
WORKFLOW = "workflow.local.json"
TAGGER_WORKFLOW = "tagger.local.json"
HOST_LOCK = Path(gettempdir()) / "telecomfy-host-setup.lock"

REMOTE = "https://huggingface.co"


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
INSTALL = """
import sys
from comfy_cli import constants
config = sys.argv.pop(1)
constants.DEFAULT_CONFIG = dict.fromkeys(constants.DEFAULT_CONFIG, config)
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
            f"The workflow needs an upscaler that ComfyUI does not have: {self.models}. "
            "Install it, or choose another one in the workflow."
        )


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
            dir=target.parent, prefix=".telecomfy-", delete=False
        ) as file:
            temp = Path(file.name)
            write(file)
            file.flush()
            os.fsync(file.fileno())
        if os.name == "nt":
            temp.rename(target)  # Windows rename fails if the destination exists.
        else:
            os.link(temp, target)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def verify_asset(path, asset):
    if not path.is_file() or path.stat().st_size != asset.size:
        return False
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest() == asset.sha256


def install_asset(asset, target):
    if target.exists() or target.is_symlink():
        if not verify_asset(target, asset):
            raise AssetVerificationError(
                f"Existing file does not match the pinned download: {target}"
            )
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


def install_comfy(workspace, backend, restore=False):
    if sys.prefix == sys.base_prefix or version("comfy-cli") != CLI_VERSION:
        raise SetupError(
            "Run setup in the separate TeleComfy virtual environment with the locked dependencies."
        )
    with TemporaryDirectory(prefix="telecomfy-cli-") as config:
        subprocess.run(
            [
                sys.executable,
                "-c",
                INSTALL,
                config,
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
        ["git", "-C", str(workspace), *args], text=True, stderr=subprocess.DEVNULL
    ).strip()


def inspect_workspace(workspace, args):
    python, environment, portable = interpreter(
        workspace, platform.system(), os.environ
    )
    env = launch_environment(os.environ, environment)
    cwd = workspace.parent if portable else workspace
    probe = probe_backend(python, cwd, args, env)
    if probe is None and "--cpu" not in args:
        raise SetupError(
            "The selected Python could not find a supported GPU. Check its PyTorch/driver or explicitly configure --cpu."
        )
    result = subprocess.run(
        [str(python), "-s", "-c", CATALOG, str(workspace), *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        timeout=60,
    )
    return python, cwd, env, json.loads(result.stdout.splitlines()[-1])


def read_settings(path):
    """Return the settings as the Bot gets them, also if they name other variables."""
    return {**DotEnv(path, override=False).dict(), **os.environ}


def write_env(path, original, updates):
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temp = Path(file.name)
            file.write(original)
        for key, value in updates.items():
            if value is not None:
                set_key(str(temp), key, str(value))
        if path.exists():
            if path.is_symlink() or path.read_bytes() != original:
                raise SetupError(".env changed during setup. Review it and retry.")
            temp.replace(path)
        else:
            atomic_new(path, lambda file: file.write(temp.read_bytes()))
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def json_new(path, value):
    atomic_new(
        path,
        lambda file: file.write(
            (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        ),
    )


def json_replace(path, value, original):
    """Replace a file at once if nobody changed it since it was read."""
    others = {
        other.resolve()
        for other in path.parent.glob("*.local.json")
        if other.name != path.name
    }
    if path.resolve() not in others:
        path = path.resolve()  # A link stays a link, unless it leads to a file in use.
    if not os.access(path, os.W_OK):
        raise SetupError(f"{path.name} is read-only.")
    with NamedTemporaryFile(
        "w", dir=path.parent, prefix=".telecomfy-", delete=False, encoding="utf-8"
    ) as file:
        temp = Path(file.name)
        try:
            file.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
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
    while (kept := path.with_name(f"{stem}.old-{number}.local.json")).exists():
        if kept.read_bytes() == original:
            break  # An earlier attempt kept it already.
        number += 1
    else:
        atomic_new(kept, lambda file: file.write(original))
    return kept


def replace_workflow(path, value, original):
    """Write a workflow and keep the previous file."""
    kept = keep_copy(path, original)
    json_replace(path, value, original)
    return kept


def install_tagger(root, assets, node, python, cwd, env, flags):
    for asset, target in assets:
        # Existing models may be a compatible local build. The loader probe
        # below verifies them without replacing them with the pinned download.
        if missing_tagger_asset(target):
            install_asset(asset, target)
    source = root / "custom_nodes" / NODE_NAME
    entry = node / "__init__.py"
    dependencies = subprocess.run(
        [str(python), "-s", "-c", "import timm"], cwd=cwd, env=env, capture_output=True
    )
    if dependencies.returncode:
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
            env=env,
            check=True,
        )
    if not entry.exists():
        atomic_new(entry, lambda file: file.write((source / entry.name).read_bytes()))
    verify_tagger_installation(entry, source / entry.name, python, cwd, env, flags)


def missing_tagger_asset(path):
    return not path.exists() and not path.is_symlink()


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
        env=env,
        capture_output=True,
        timeout=90,
    )
    if result.returncode:
        raise AssetVerificationError(
            "WDTagger could not load its existing node, model or tag CSV. "
            "Review the installed files before retrying."
        )


def confirm(lines, yes):
    print("\n".join(lines))
    if not yes and input("Apply this host setup? [y/N] ").strip().casefold() != "y":
        raise SetupError("Setup left unchanged.")


@dataclass(frozen=True)
class SetupPlan:
    items: tuple
    updates: dict


def asset_label(asset):
    return f"{asset.name} ({asset.size:,} bytes)"


def setup(args, root=ROOT, *, preview=False, progress=None):
    from upgrade import unfinished_upgrade

    config = root / ".env"
    original = config.read_bytes() if config.is_file() else b""
    values = read_settings(config)
    parts = (WORKFLOW, TAGGER_WORKFLOW) if args.tagger else (WORKFLOW,)
    if unfinished_upgrade(root, values, parts):
        # The next start would replace what is chosen here.
        raise SetupError(
            "The upgrade is not finished. Correct or remove the old workflow settings "
            "that TeleComfy named at its start, then restart it."
        )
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
        raise SetupError("Use a regular .env file in this TeleComfy installation.")
    template = root / "examples" / "text-to-image-hires.json"
    workflow_file = root / WORKFLOW
    marker = workspace.parent / f".{workspace.name}.telecomfy-install.json"
    flags = parse_launch_args(values.get("COMFY_LAUNCH_ARGS") or "")
    lines = [f"ComfyUI workspace: {workspace}"]
    inspected = None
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
                inspected = inspect_workspace(workspace, flags)
            except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
                pass
        if inspected is None:
            planned = [
                CHECKPOINT,
                *([UPSCALER] if args.upscale else []),
                *(TAGGER_ASSETS if args.tagger else ()),
            ]
            engine = f"ComfyUI v{COMFY_VERSION} ({backend}; dependency sizes vary)"
            if preview:
                return SetupPlan(
                    (engine, *(asset_label(asset) for asset in planned)), {}
                )
            confirm(
                [
                    *lines,
                    f"Install official ComfyUI v{COMFY_VERSION} ({backend}). Python dependencies vary by platform.",
                    *[
                        f"Download if missing: {asset.name} ({asset.size:,} bytes)"
                        for asset in planned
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
            install_comfy(workspace, backend, restore=workspace.exists())

    python, cwd, process_env, catalog = inspected or inspect_workspace(workspace, flags)
    models = Path(catalog["models"])
    loaders = catalog["loaders"]
    available = {
        name: path
        for name, path in loaders["checkpoints"].items()
        if path
        and Path(path).is_file()
        and (
            Path(path).suffix.lower() != ".safetensors"
            or safetensors_header(Path(path)) is not None
        )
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
        todo.append((CHECKPOINT, models / CHECKPOINT.kind / CHECKPOINT.name))
    available_upscalers = {
        name for name, path in loaders["upscale_models"].items() if path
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
        plain = json.loads(json.dumps(workflow))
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
    if args.upscale and UPSCALER_PLACEHOLDER in selected_upscalers:
        upscaler = next(iter(sorted(available_upscalers)), None)
        if upscaler is None:
            upscaler = UPSCALER.name
            todo.append((UPSCALER, models / UPSCALER.kind / UPSCALER.name))
    fill_models(
        workflow,
        checkpoint=checkpoint,
        missing=() if current in available else (current,),
        upscaler=upscaler,
    )
    if (
        original_workflow is None
        and upscaler is None
        and UPSCALER_PLACEHOLDER in selected_upscalers
    ):
        omit_example_hires(workflow)
    fills_workflow = original_workflow is not None and workflow != json.loads(
        original_workflow
    )

    tagger = None
    tagger_files = []
    tag_workflow = root / TAGGER_WORKFLOW
    if args.tagger:
        if catalog["disabled_nodes"] and NODE_NAME not in (catalog["whitelist"] or []):
            raise SetupError(
                "The current launch flags disable the bundled WDTagger node."
            )
        tagger = next(
            (
                Path(directory) / NODE_NAME
                for directory in catalog["custom_nodes"]
                if (Path(directory) / NODE_NAME / "__init__.py").is_file()
            ),
            Path(catalog["custom_nodes"][0]) / NODE_NAME,
        )
        tagger_files = [
            (asset, models / asset.kind / asset.name) for asset in TAGGER_ASSETS
        ]

    described_upscalers = sorted(
        selected_upscalers - {UPSCALER_PLACEHOLDER}
        | ({upscaler} if upscaler else set())
    )
    selected = [
        *lines,
        f"Checkpoint: {checkpoint}",
        "Upscaler: " + (", ".join(described_upscalers) or "not selected"),
    ]
    for asset, target in [*todo, *tagger_files]:
        if not target.exists():
            selected.append(f"Download {asset.name} ({asset.size:,} bytes) → {target}")
    if tagger is not None:
        selected.append(
            f"Check WDTagger and install missing node/dependencies in {python.parent.parent}; dependency size varies."
        )
    selected.append(
        f"Save first-image setup in {root}."
        + (
            f" Write the models into {WORKFLOW} and keep the old file."
            if fills_workflow
            else ""
        )
    )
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
        items = [asset_label(asset) for asset, _ in todo]
        tagger_downloads = [
            asset_label(asset)
            for asset, target in tagger_files
            if missing_tagger_asset(target)
        ]
        items.extend(tagger_downloads)
        if tagger is not None:
            entry = tagger / "__init__.py"
            if (
                entry.is_file()
                and tag_workflow.is_file()
                and subprocess.run(
                    [str(python), "-s", "-c", "import timm"],
                    cwd=cwd,
                    env=process_env,
                    capture_output=True,
                    timeout=90,
                ).returncode
                == 0
            ):
                if not tagger_downloads:
                    reference = root / "custom_nodes" / NODE_NAME / entry.name
                    verify_tagger_installation(
                        entry, reference, python, cwd, process_env, flags
                    )
            else:
                items.append("WDTagger node / dependencies (sizes vary)")
        if marker.is_file():
            items.append("TeleComfy installation configuration")
        if not workflow_file.exists():
            items.append("TeleComfy default workflow")
        if fills_workflow:
            items.append("Models in the TeleComfy workflow")
        return SetupPlan(tuple(items), updates)

    confirm(selected, confirmed)
    for asset, target in todo:
        if progress is not None:
            progress("setup_progress", item=asset_label(asset))
        install_asset(asset, target)
    if tagger is not None:
        if progress is not None:
            progress("setup_progress", item="WDTagger")
        install_tagger(root, tagger_files, tagger, python, cwd, process_env, flags)
        if not tag_workflow.exists():
            example = root / "examples" / "image-to-text.json"
            json_new(tag_workflow, json.loads(example.read_text(encoding="utf-8")))
    if original_workflow is None:
        json_new(workflow_file, workflow)
    elif fills_workflow:
        replace_workflow(workflow_file, workflow, original_workflow)
    if progress is not None:
        progress("setup_configuring")
    write_env(config, original, updates)
    marker.unlink(missing_ok=True)
    print(
        "Host setup complete. Supply TELEGRAM_BOT_TOKEN in .env if needed, then start TeleComfy."
    )
    if tagger is not None:
        print(
            "Restart ComfyUI when convenient if it was running before WDTagger was installed."
        )
    return updates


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
            for message in upgrade_settings(ROOT, read_settings(ROOT / ".env")):
                print(message)
            setup(args)
    except (
        SetupError,
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        StopIteration,
        subprocess.SubprocessError,
    ) as error:
        # Subprocess exception arguments can contain host-specific environment details.
        message = str(error) if isinstance(error, SetupError) else type(error).__name__
        raise SystemExit(f"Setup failed: {message}") from None
    except (KeyboardInterrupt, EOFError):
        raise SystemExit("Setup interrupted.") from None


if __name__ == "__main__":
    main()
