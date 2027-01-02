"""Prepare TeleChant on the host. This entry point never contacts Telegram."""

import errno
import json
import os
import platform
import shutil
import subprocess
import sys
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from tempfile import gettempdir
from time import monotonic

from app.cli import BotArguments, version
from app.setup import gpu_selection, gpus, portable_git
from app.comfy.comfy_launch import (
    comfy_folders,
    configured_port,
    model_folders,
    parse_launch_args,
    workspace_path,
)
from app.comfy.desktop import (
    DESKTOP_TAGGER,
    FOLDER_SETTING,
    SETTING,
    DesktopError,
    desktop_folder,
    desktop_workspace,
    node_options,
    selected_desktop,
    tagger_available,
    without_inactive_hires,
)
from app.paths import ASSETS, HOME, command, require_home
from app.setup.assets import (
    AssetVerificationError,
    CHECKPOINT,
    TAGGER_ASSETS,
    UPSCALER,
    asset_label,
    check_existing,
    choose_checkpoint,
    digest,
    file_sizes,
    has_models,
    install_asset,
    missing_files,
    total_size,
    usable_model,
)
from app.setup.engine import (
    COMFY_COMMIT,
    COMFY_SOURCE,
    COMFY_VERSION,
    ENGINE_SPACE,
    GPU_FLAGS,
    GPUChoiceRequired,
    WorkspaceStartError,
    choose_environment,
    git_value,
    host_backend,
    inspect_workspace,
    install_comfy,
    install_marker,
    check_workspace_start,
)
from app.setup.install_report import Report
from app.setup.install_progress import ProgressWarning, check_install_stop
from app.setup.releases import is_link
from app.setup.repair import (
    RepairChangedError,
    RepairNeeded,
    find_repair,
    find_model_repair,
    workflow_models,
    read_workflow,
    refuse_shared,
    repaired_workflow,
    write_repair,
)
from app.setup.setting_files import (
    json_new,
    json_replace,
    read_settings,
    replace_workflow,
    write_env,
)
from app.setup.space import GIB, folder_size, missing_space, options_without_space
from app.translations import system_language, translate
from app.setup.tagger_node import (
    NODE_NAME,
    bundled_tagger,
    find_tagger,
    has_tagger_packages,
    install_tagger,
    plan_tagger,
    verify_tagger_installation,
)
from app.storage.data_files import (
    DataFolderError,
    check_data_format,
    data_folder,
    prepare_data,
)
from app.status import status
from app.storage.files import SetupError
from app.workflow.workflow_defaults import (
    HIRES_UPSCALER,
    TAGGER_WORKFLOW,
    UPSCALER_PLACEHOLDER,
    WORKFLOW,
    earlier_example,
    fill_models,
    find_node,
    get_widget,
    omit_example_hires,
    upscale_loaders,
)

HOST_LOCK = Path(gettempdir()) / "telechant-host-setup.lock"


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


class TaggerWorkflowError(SetupError):
    pass


class SetupCliUnavailable(SetupError):
    def __init__(self):
        super().__init__(
            "Install comfy-cli in the Bot environment with `uv sync --locked`."
        )


@contextmanager
def file_lock(path, *, timeout):
    # All setup and restart callers try once. Keep the old lock file and byte
    # range so separate Bot processes and versions still exclude one another.
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if hasattr(os, "fchmod"):
            with suppress(OSError):
                os.fchmod(fd, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if isinstance(error, BlockingIOError) or (
                os.name == "nt" and error.errno in (errno.EACCES, errno.EAGAIN)
            ):
                raise TimeoutError(
                    f"failed to acquire lock within {timeout}s"
                ) from None
            raise
        yield
    finally:
        os.close(fd)


def say(text):
    """Print on any console. Its encoding can lack characters of a path or model."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(text.encode(encoding, "replace").decode(encoding), flush=True)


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
    # Version, backend and disk bytes for the Telegram description of the first item.
    engine: tuple[str, str, int] | None = field(default=None, compare=False)
    gpu: gpus.GPU | None = field(default=None, compare=False)
    gpu_incomplete: bool = field(default=False, compare=False)
    gpu_overridden: bool = field(default=False, compare=False)
    gpu_unavailable: tuple[gpus.GPU, ...] = field(default=(), compare=False)


def failure_text(error):
    if isinstance(error, DesktopError):
        return translate(system_language(), str(error), **error.values)
    # Subprocess exception arguments can contain host-specific environment details.
    return str(error) if isinstance(error, SetupError) else type(error).__name__


def setup(args, root=HOME, *, asset_root=ASSETS, preview=False, progress=None):
    tracker = status.installation if not preview else None
    result = "failed"
    try:
        plan = _setup(
            args, root, asset_root=asset_root, preview=preview, progress=progress
        )
        result = "failed" if plan.failures else "finished"
        return plan
    except (KeyboardInterrupt, EOFError):
        result = "interrupted"
        raise
    finally:
        if tracker is not None:
            tracker.finish_report(result)


def _setup(args, root, *, asset_root, preview, progress):
    tracker = status.installation if not preview else None
    warn = tracker.warn if tracker is not None else ProgressWarning()

    def report(key, **values):
        check_install_stop()
        if progress is not None:
            try:
                progress(key, **values)
            except Exception:
                warn()

    def engine_progress(step, amount):
        tracker.engine_events = True
        tracker.update(step, amount)

    def save_gpu(result, card, *, explicit=False):
        try:
            gpus.remember_choice(place, result, card, explicit=explicit)
        except OSError:
            language = system_language()
            if card.id is None:
                say(translate(language, "gpu_clear_failed"))
            else:
                say(
                    translate(
                        language, "gpu_save_failed_install", command=command("setup")
                    )
                )

    place = getattr(args, "files", None) or data_folder(root)
    config = root / ".env"
    original = config.read_bytes() if config.is_file() else None
    system = platform.system()
    values = read_settings(
        config,
        case_insensitive=(gpus.WINDOWS_DEVICE_SETTINGS if system == "Windows" else ()),
    )
    try:
        port = configured_port(values.get("COMFYUI_PORT"))
    except ValueError as error:
        raise SetupError(str(error)) from None
    configured = values.get("COMFYUI_DIR")
    requested_workspace = args.workspace or configured
    if not requested_workspace or requested_workspace == "/path/to/ComfyUI":
        raise SetupError(
            "Specify --workspace with the installed ComfyUI path or a new destination."
        )
    workspace = workspace_path(Path(requested_workspace).expanduser().resolve())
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
    template = asset_root / "examples" / "text-to-image-hires.json"
    workflow_file = place / WORKFLOW
    if (
        values.get(SETTING) == "1"
        or desktop_workspace(workspace)
        or desktop_folder(Path(requested_workspace).expanduser().resolve())
    ):
        if values.get(SETTING) != "1" or not configured:
            raise DesktopError()
        instance = selected_desktop(workspace, port, values.get(FOLDER_SETTING))
        return setup_desktop(
            args, instance, place, template, asset_root, preview, report
        )
    marker = install_marker(workspace)
    flags = parse_launch_args(values.get("COMFY_LAUNCH_ARGS") or "")
    overridden, vendor_hint = gpus.device_override(
        flags,
        {key: value for key, value in values.items() if value is not None},
        system,
    )
    gpu_id = getattr(args, "gpu", None)
    gpu_overridden = overridden and gpu_id is not None
    lines = [f"ComfyUI workspace: {workspace}"]
    failures = {}  # Optional parts that are skipped. Nothing is added back later.
    offered = None  # The downloads that were confirmed before installing ComfyUI.
    confirmed = args.yes
    cpu_flag = False
    selected_gpu = None
    resumed_gpu = None
    # Set device overrides on ComfyUI's children without loading .env globally.
    device_env = {
        key: value
        for key, value in gpus.device_variables(values, system).items()
        if value is not None
    }
    launch_options = {}
    if device_env:
        env = {
            key: value
            for key, value in os.environ.items()
            if (key.upper() if system == "Windows" else key) not in device_env
        }
        launch_options["env"] = env | device_env
    gpu_card = None
    gpu_result = None

    def use_gpu_for_checks(card):
        if not overridden:
            # Leave the saved selection alone while checking the requested card.
            launch_options["env"] = os.environ.copy() | {
                gpus.VISIBILITY[card.vendor]: card.id
            }

    def check_start():
        if tracker is not None:
            tracker.update("check", at=monotonic())
        report("setup_startup_check")
        language = system_language()
        say(
            translate(language, "setup_startup_check")
            + " "
            + translate(language, "setup_startup_cancel")
        )
        try:
            check_workspace_start(workspace, flags, data=place, **launch_options)
        except Exception:
            if tracker is not None:
                tracker.finish_step("failed")
            raise
        else:
            if tracker is not None:
                tracker.finish_step("finished")

    if marker.exists() or is_link(marker) or not (workspace / "main.py").is_file():
        if is_link(marker) or (marker.exists() and not marker.is_file()):
            raise SetupError(
                "Unexpected setup marker. Review the destination before retrying."
            )
        if tracker is not None:
            try:
                tracker.report = Report(
                    place,
                    version(),
                    COMFY_VERSION,
                    secret=values.get("TELEGRAM_BOT_TOKEN") or "",
                )
                tracker.save_running(monotonic())
            except Exception:
                pass
        package = portable_git.check_git(root)
        git = (package, root) if package is not None else ()
        restore = marker.is_file()
        if restore:
            marker_text = marker.read_text(encoding="utf-8")
            try:
                receipt = json.loads(marker_text)
            except ValueError:
                receipt = None
            backend = receipt.get("backend") if isinstance(receipt, dict) else None
            if (
                receipt != {"commit": COMFY_COMMIT, "backend": backend}
                or backend not in GPU_FLAGS
            ):
                raise SetupError(
                    "Unexpected setup marker. Review the destination before retrying."
                )
            if gpu_id is not None:
                gpu_result = gpus.query_gpus(system)
                gpu_card = GPUChoiceRequired(gpu_result).select(gpu_id)
                if gpu_card.vendor != backend:
                    raise SetupError(
                        "The unfinished ComfyUI installation is for a different type of graphics card."
                    )
        else:
            interactive_gpu = getattr(args, "interactive_gpu", False)
            gpu_card = getattr(args, "gpu_card", None)
            if not args.backend and not gpu_card and system in {"Windows", "Linux"}:
                gpu_result = gpus.query_gpus(system)
            observed = gpu_result or getattr(args, "gpu_inventory", None)
            if observed and len(observed.usable) >= 2 and overridden:
                gpu_overridden = True
            wanted_backend = gpu_card.vendor if gpu_card else args.backend
            if gpu_overridden and gpu_result and gpu_id is None and not wanted_backend:
                wanted_backend = gpus.installation_vendor(
                    gpu_result.usable, vendor_hint
                )
                if wanted_backend is None and getattr(
                    args, "use_terminal_vendor", False
                ):
                    terminal_vendor = gpus.terminal_install_vendor(place)
                    if any(
                        card.vendor == terminal_vendor for card in gpu_result.usable
                    ):
                        wanted_backend = terminal_vendor
            if (
                tracker is not None
                and tracker.report is not None
                and observed is not None
            ):
                tracker.report.cards = observed.cards
            try:
                backend = host_backend(
                    system,
                    platform.machine(),
                    wanted_backend,
                    data=None if gpu_overridden else place,
                    gpu_id=gpu_id,
                    result=gpu_result,
                )
            except GPUChoiceRequired as error:
                if gpu_id is not None:
                    gpu_card = error.select(gpu_id)
                elif interactive_gpu:
                    gpu_card = (
                        choose_install_gpu(error.result, backend_only=True)
                        if gpu_overridden
                        else choose_install_gpu(error.result)
                    )
                else:
                    if gpu_overridden:
                        error.args = (
                            translate(system_language(), "gpu_overridden")
                            + "\n"
                            + str(error),
                        )
                    raise
                if not gpu_overridden or gpu_id is not None:
                    selected_gpu = error.result, gpu_card
                backend = gpu_card.vendor
            if gpu_id is not None and gpu_result and selected_gpu is None:
                # An explicit card counts also when it is the only usable one.
                gpu_card = gpu_card or GPUChoiceRequired(gpu_result).select(gpu_id)
                selected_gpu = gpu_result, gpu_card
            if gpu_result and gpu_card is None and not gpu_overridden:
                usable = gpu_result.usable
                if len(usable) == 1:
                    gpu_card = usable[0]
                elif usable:
                    saved = gpus.read_choice(place)
                    gpu_card = next(
                        (card for card in usable if saved and saved.matches(card)), None
                    )

        if tracker is not None and tracker.report is not None:
            tracker.report.header["backend"] = backend
            tracker.report.selected = (
                gpu_card
                if gpu_card is not None
                and gpu_card.id is not None
                and not gpu_overridden
                else None
            )
            if restore and gpu_result is not None:
                tracker.report.cards = gpu_result.cards
            tracker.save_running(monotonic())

        if workspace.exists() and (
            not restore
            or git_value(workspace, "config", "--get", "remote.origin.url", git=git)
            != COMFY_SOURCE
        ):
            raise SetupError(
                "Choose a new workspace. Setup will not install over an existing directory."
            )
        cpu_flag = backend == "cpu"
        if cpu_flag and "--cpu" not in flags:
            flags.append("--cpu")
        ready = False
        rebuild = False
        venv = workspace / ".venv"
        if is_link(venv):
            raise SetupError(
                f"Cannot rebuild {venv} because it is a link. Move it aside, then retry setup."
            )
        if restore and gpu_card is not None:
            resumed_gpu = gpu_result, gpu_card
            use_gpu_for_checks(gpu_card)
        if (
            restore
            and (workspace / "main.py").is_file()
            and git_value(workspace, "rev-parse", "HEAD", git=git) == COMFY_COMMIT
        ):
            try:
                check_start()
            except WorkspaceStartError:
                rebuild = venv.exists()
            else:
                ready = True
        if not ready:
            if getattr(getattr(args, "repairs", None), "chosen", None) is not None:
                raise RepairChangedError("ComfyUI is not installed any more.")
            environment = venv if rebuild else choose_environment(workspace)
            # ComfyUI reports its folders only after it is installed. Until then, a
            # model is counted only if nothing else can turn up to be used instead.
            model_base, unknown = model_folders(workspace, flags)
            new_models = model_base / "models"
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
                entry = find_tagger([model_base / "custom_nodes"])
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
                    engine=(COMFY_VERSION, backend, engine_space),
                    gpu=None if gpu_overridden else gpu_card,
                    gpu_unavailable=(
                        tuple(card for card in gpu_result.cards if card.reason)[:3]
                        if gpu_result is not None and len(gpu_result.usable) == 1
                        else ()
                    ),
                    gpu_incomplete=bool(gpu_result and gpu_result.incomplete),
                    gpu_overridden=gpu_overridden,
                )
            confirm(
                [
                    *lines,
                    f"Install official {engine}",
                    *(
                        [translate(system_language(), "gpu_overridden")]
                        if gpu_overridden and not restore
                        else []
                    ),
                    *(
                        [translate(system_language(), "gpu_no_id")]
                        if selected_gpu is not None and gpu_card.id is None
                        else []
                    ),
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
            if selected_gpu is not None:
                save_gpu(*selected_gpu, explicit=gpu_id is not None)
            if not restore:
                json_new(marker, {"commit": COMFY_COMMIT, "backend": backend})
                if gpu_overridden:
                    gpus.forget_terminal_install_vendor(place)
            if rebuild:
                if (
                    is_link(marker)
                    or not marker.is_file()
                    or marker.read_text(encoding="utf-8") != marker_text
                    or is_link(venv)
                    or venv.resolve() != venv
                    or os.path.ismount(venv)
                    or not venv.is_dir()
                ):
                    raise SetupError(
                        f"Cannot safely rebuild {venv}. Move it aside, then retry setup."
                    )
                try:
                    shutil.rmtree(venv)
                except OSError as error:
                    raise SetupError(
                        f"Could not remove {venv}: {error}. Close programs using it or move it aside, then retry setup."
                    ) from None
            if tracker is not None:
                tracker.backend = backend
            report("setup_progress", item=f"ComfyUI v{COMFY_VERSION}")
            say(
                translate(
                    system_language(),
                    "install_comfy_source",
                    version=COMFY_VERSION,
                    commit=COMFY_COMMIT,
                    source=COMFY_SOURCE,
                    license=f"{COMFY_SOURCE}/blob/{COMFY_COMMIT}/LICENSE",
                )
            )
            install_comfy(
                workspace,
                backend,
                environment,
                restore=workspace.exists(),
                **({"git": git} if git else {}),
                **({"progress": engine_progress, "warn": warn} if tracker else {}),
            )
            check_start()
            if tracker is not None:
                tracker.engine_done = True

    save_after_confirm = False
    if gpu_id is not None and gpu_card is None and not preview:
        # ComfyUI is installed already, but the card can still be changed.
        gpu_result = gpus.query_gpus(system)
        gpu_card = GPUChoiceRequired(gpu_result).select(gpu_id)
        installed_vendor = gpu_selection.installed_backend(workspace, flags, build=True)
        if installed_vendor is not None and gpu_card.vendor != installed_vendor:
            raise SetupError(translate(system_language(), "gpu_reinstall"))
        save_after_confirm = True
        use_gpu_for_checks(gpu_card)
        if not overridden:
            launch_options["gpu_backend"] = gpu_card.vendor

    python, cwd, process_env, catalog = inspect_workspace(
        workspace, flags, port, data=place, **launch_options
    )
    models = Path(catalog["models"])
    loaders = catalog["loaders"]

    def install(asset, target):
        report("setup_progress", item=asset_label(asset))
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
            configured if configured and configured != "/path/to/ComfyUI" else workspace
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
                    reference = asset_root / "custom_nodes" / NODE_NAME / "__init__.py"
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
    if save_after_confirm:
        if overridden:
            say(translate(system_language(), "gpu_overridden"))
        save_gpu(gpu_result, gpu_card, explicit=True)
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
    report("setup_configuring")
    # The base is complete here. Whatever happens to an option, it stays.
    file_updates = updates.copy()
    file_values = read_settings(config, include_environment=False)
    if file_values.get("COMFYUI_DIR") == updates["COMFYUI_DIR"]:
        del file_updates["COMFYUI_DIR"]
    if system == "Windows" and "COMFY_LAUNCH_ARGS" in file_updates:
        for key, value in file_values.items():
            if key.upper() == "COMFY_LAUNCH_ARGS" and value is not None:
                file_updates[key] = file_updates.pop("COMFY_LAUNCH_ARGS")
                break
    write_env(config, original, file_updates)
    marker.unlink(missing_ok=True)

    def prepare_upscaler():
        for asset, target in options["Upscaler"]:
            install(asset, target)
        save_workflow(with_models(upscaler))

    def prepare_tagger():
        report("setup_progress", item="WDTagger")
        if bundled:
            install_tagger(
                asset_root, options["WDTagger"], tagger, python, cwd, process_env, flags
            )
        if not tag_workflow.exists():
            example = asset_root / "examples" / "image-to-text.json"
            json_new(tag_workflow, json.loads(example.read_text(encoding="utf-8")))

    for name, prepare in (("Upscaler", prepare_upscaler), ("WDTagger", prepare_tagger)):
        if name in options:
            try:
                prepare()
            except Exception as error:
                failures[name] = error
                if tracker is not None:
                    tracker.failures[name] = tracker.current, monotonic()
                    tracker.finish_step("failed")
    check_install_stop()
    if resumed_gpu is not None and not failures:
        if overridden:
            say(translate(system_language(), "gpu_overridden"))
        save_gpu(*resumed_gpu, explicit=True)
    say(
        "Host setup complete. Supply TELEGRAM_BOT_TOKEN in .env if needed, then start TeleChant."
    )
    if "WDTagger" in options and "WDTagger" not in failures:
        say(
            "Restart ComfyUI when convenient if it was running before WDTagger was installed."
        )
    return SetupPlan((), updates, failures)


def setup_desktop(args, instance, place, template, asset_root, preview, report):
    """Prepare TeleChant workflows using only the running Desktop catalog."""
    catalog = instance.catalog()
    checkpoints = sorted(node_options(catalog, "CheckpointLoaderSimple", "ckpt_name"))
    upscalers = sorted(node_options(catalog, "UpscaleModelLoader", "model_name"))
    checkpoint_error = DesktopError("setup_desktop_models")

    def option_error(name):
        return DesktopError("setup_desktop_option", option=name)

    workflow_file = place / WORKFLOW
    original = read_workflow(workflow_file)
    repairs = getattr(args, "repairs", None)
    # The live loader confirms availability. It does not expose checkpoint architecture.
    known = {CHECKPOINT.name}.intersection(checkpoints)
    if repairs:

        def no_download(asset):
            return {
                "error": (
                    checkpoint_error
                    if asset == CHECKPOINT
                    else option_error("Upscaler")
                )
            }

        found = (
            find_model_repair(
                workflow_file,
                original,
                {"checkpoints": checkpoints, "upscale_models": upscalers},
                known,
                no_download,
                repairs.works,
                inactive_hires=without_inactive_hires,
            )
            if original is not None or repairs.expected
            else None
        )
        if repairs.chosen is not None:
            if found is None:
                return SetupPlan((), {})
            if found != repairs.chosen or repairs.model not in {
                name for name, _ in found.models
            }:
                raise RepairChangedError("The workflow or the models changed.")
            repairs.authorize()
            workflow = repaired_workflow(
                found, repairs.model, original, template, repairs.works
            )
            recheck_desktop_setup(instance, catalog)
            refuse_shared(workflow_file)
            kept = write_repair(workflow_file, workflow, original, repairs.works)
            return SetupPlan((kept.name,) if kept else (), {})
        if found is not None:
            raise RepairNeeded(found)

    workflow = json.loads(original if original is not None else template.read_bytes())
    current = get_widget(find_node(workflow, "CheckpointLoaderSimple"), "ckpt_name")
    if original is None:
        checkpoint = args.checkpoint or (
            current
            if current in checkpoints
            else next(iter(known), checkpoints[0] if checkpoints else None)
        )
    else:
        checkpoint = current
        if args.checkpoint and args.checkpoint != current:
            raise SetupError(
                "Choose the checkpoint in the existing TeleChant workflow."
            )
    if checkpoint not in checkpoints:
        raise checkpoint_error

    tag_workflow = place / TAGGER_WORKFLOW
    tag_example = asset_root / "examples/image-to-text.json"
    # Only the unedited shipped example can acquire or omit its Hires branch.
    example = json.loads(template.read_bytes())
    fill_models(example, checkpoint=checkpoint)
    plain = deepcopy(example)
    omit_example_hires(plain)
    selected = workflow_models(workflow)["upscaler"]
    missing = selected.difference(upscalers)
    if original is not None and missing.intersection(
        workflow_models(without_inactive_hires(workflow))["upscaler"]
    ):
        raise option_error("Upscaler")

    base = (
        (f"TeleChant default workflow · {PureWindowsPath(checkpoint).name}",)
        if original is None
        else ()
    )
    options, failures = {}, {}
    upgraded = None
    if args.upscale:
        if missing:
            failures["Upscaler"] = error = option_error("Upscaler")
            options["Upscaler"] = OptionPlan(error=error)
        elif selected:
            options["Upscaler"] = OptionPlan(installed=True)
        elif upscalers and (
            original is None or workflow in (plain, earlier_example(plain))
        ):
            upgraded = example
            fill_models(upgraded, checkpoint=checkpoint, upscaler=upscalers[0])
            options["Upscaler"] = OptionPlan(
                (f"{WORKFLOW} Hires · {PureWindowsPath(upscalers[0]).name}",)
            )
        else:
            error = (
                option_error("Upscaler")
                if not upscalers
                else SetupError(
                    "Choose an available upscaler in the existing TeleChant workflow."
                )
            )
            failures["Upscaler"] = error
            options["Upscaler"] = OptionPlan(error=error)
    if args.tagger:
        if not tagger_available(catalog):
            failures["WDTagger"] = error = option_error(DESKTOP_TAGGER)
            options["WDTagger"] = OptionPlan(error=error)
        elif tag_workflow.exists():
            options["WDTagger"] = (
                OptionPlan(
                    error=TaggerWorkflowError(f"{tag_workflow.name} does not work.")
                )
                if repairs and not repairs.tagger_works()
                else OptionPlan(installed=True)
            )
            if options["WDTagger"].error:
                failures["WDTagger"] = options["WDTagger"].error
        else:
            options["WDTagger"] = OptionPlan(("WDTagger workflow",))

    items = (*base, *(item for option in options.values() for item in option.items))
    plan = SetupPlan(items, {}, failures, base, options=options)
    if preview:
        return plan
    if items:
        confirm(
            [
                translate(system_language(), "host_comfy_desktop_writes"),
                *items,
                *(failure_text(error) for error in failures.values()),
            ],
            args.yes,
        )
        report("setup_configuring")
        recheck_desktop_setup(instance, catalog)
        prepare_data(place)
        if original is None:
            json_new(workflow_file, upgraded or plain)
        elif upgraded is not None:
            replace_workflow(workflow_file, upgraded, original)
        if args.tagger and options["WDTagger"].items:
            json_new(tag_workflow, json.loads(tag_example.read_bytes()))
    return plan


def recheck_desktop_setup(instance, catalog):
    checked = instance.selection.connect()
    current = checked.catalog()
    for node in (
        "CheckpointLoaderSimple",
        "UpscaleModelLoader",
        "WDTagger",
        "PreviewAny",
    ):
        if current.get(node) != catalog.get(node):
            raise RepairChangedError("The Desktop model or node options changed.")


def choose_install_gpu(result, *, backend_only=False):
    language = system_language()
    if backend_only:
        print(translate(language, "gpu_overridden"))
    print(translate(language, "gpu_choose_backend" if backend_only else "gpu_choose"))
    for index, card in enumerate(result.usable, 1):
        print(f"{index}. {card.label(language)}")
    while True:
        selected = input(
            translate(language, "host_setup_confirm")
            + " [1–"
            + str(len(result.usable))
            + "] "
        ).strip()
        if not selected:
            raise SetupError("Setup left unchanged.")
        if (
            selected.isascii()
            and selected.isdecimal()
            and len(selected) <= len(str(len(result.usable)))
        ):
            index = int(selected)
            if 1 <= index <= len(result.usable):
                return result.usable[index - 1]


def main(argv=None):
    parser = BotArguments(prog=command("install"), description=__doc__)
    parser.add_argument(
        "--workspace", help="An existing ComfyUI workspace or a new installation path"
    )
    device = parser.add_mutually_exclusive_group()
    device.add_argument(
        "--backend",
        choices=GPU_FLAGS,
        help="Override GPU detection for a new installation",
    )
    device.add_argument("--gpu", help="Select a graphics card by its listed ID")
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
    args = parser.parse_args(argv)
    args.interactive_gpu = not args.yes and sys.stdin.isatty() and sys.stdout.isatty()

    require_home()
    data = data_folder(HOME)
    check_data_format(data)
    try:
        with file_lock(HOST_LOCK, timeout=0):
            prepare_data(data)
            with status.installing():
                failures = setup(args, HOME).failures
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
