"""Plan and apply repairs to generation workflows."""

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from app.setup.assets import (
    AssetVerificationError,
    CHECKPOINT,
    UPSCALER,
    compatible_checkpoint,
    digest,
    missing_file,
    usable_model,
)
from app.setup.setting_files import (
    json_bytes,
    json_new,
    json_replace,
    keep_copy,
    linked_files,
    replace_bytes,
)
from app.setup.space import check_space
from app.storage.files import SetupError
from app.workflow.workflow_defaults import (
    HIRES_UPSCALER,
    UPSCALER_PLACEHOLDER,
    WORKFLOW,
    fill_models,
    find_node,
    get_widget,
    omit_example_hires,
    rename_model,
    rename_upscaler,
    upscale_loaders,
)


class WorkflowAccessError(SetupError):
    """The workflow is there, but setup cannot read it or write it."""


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

    return find_model_repair(path, data, usable, known, default, works)


def find_model_repair(
    path, data, usable, known, default, works, *, inactive_hires=None
):
    """Find a workflow repair using the available model names."""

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
        if inactive_hires is not None:
            names["upscaler"] = workflow_models(inactive_hires(workflow))["upscaler"]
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
