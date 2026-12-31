"""Find, install and verify the WDTagger node."""

import ast
import os
import subprocess
import sys
from pathlib import Path

from app.comfy.comfy_launch import (
    child_environment,
    python_output_environment,
    workspace_path,
)
from app.host.run_log import installer_output
from app.status import status
from app.setup.engine import run_install_command
from app.setup.assets import AssetVerificationError, install_asset, missing_file
from app.setup.releases import uv_environment
from app.storage.files import SetupError, atomic_new

NODE_NAME = "telechant_wd_tagger"
NODE_NAMES = (NODE_NAME, "telecomfy_wd_tagger")  # The earlier name stays in use.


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


def install_tagger(asset_root, assets, entry, python, cwd, env, flags):
    for asset, target in assets:
        # Existing models may be a compatible local build. The loader probe
        # below verifies them without replacing them with the pinned download.
        if missing_file(target):
            install_asset(asset, target)
    source = asset_root / "custom_nodes" / NODE_NAME
    if not has_tagger_packages(python, cwd, env):
        if status.installation is not None:
            status.installation.update("packages")
        with installer_output() as output:
            run_install_command(
                [
                    sys.executable,
                    "-I",
                    "-m",
                    "uv",
                    "pip",
                    "install",
                    "--no-config",
                    "--no-python-downloads",
                    "--python",
                    str(Path(python).absolute()),
                    "-r",
                    str(source / "requirements.txt"),
                ],
                cwd=cwd,
                env=uv_environment(child_environment(env)),
                check=True,
                **output,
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
        env=python_output_environment(child_environment(env)),
        capture_output=True,
        timeout=90,
    )
    if result.returncode:
        raise AssetVerificationError(
            "WDTagger could not load its existing node, model or tag CSV. "
            "Review the installed files before retrying."
        )
