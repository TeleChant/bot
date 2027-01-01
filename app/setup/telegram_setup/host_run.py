"""Run host setup for Telegram and translate setup errors."""

import os
import threading
from argparse import Namespace
from contextlib import ExitStack
from http.client import HTTPException
from time import monotonic
from urllib.error import URLError

from app.comfy import state
from app.comfy.desktop import DesktopError
from app.host.run_log import installation_log
from app.paths import command
from app.setup.assets import AssetVerificationError
from app.setup.engine import (
    EnvironmentsError,
    InstallerCommandError,
    WorkspaceStartTimeout,
)
from app.setup.portable_git import GitRequired
from app.setup.repair import RepairChangedError, RestoreError, WorkflowAccessError
from app.setup.setup_host import (
    HOST_LOCK,
    SetupCliUnavailable,
    TaggerWorkflowError,
    file_lock,
    setup,
)
from app.setup.space import SpaceError
from app.setup.telegram_setup.texts import chosen_names
from app.status import status
from app.storage.data_files import data_folder
from app.storage.files import SetupError

# ComfyUI must not start while an installation changes its files.
HOST_BUSY = threading.Lock()


class SetupDenied(RuntimeError):
    pass


class HostSetupBusy(TimeoutError):
    pass


def host_setup(
    root,
    plan=None,
    choice=0,
    authorize=None,
    progress=None,
    repairs=None,
    files=None,
    *,
    gpu_card=None,
    gpu_inventory=None,
):
    """Check what the host can get, install the chosen parts of a plan, or repair."""
    if not state.COMFY_CLI:
        raise SetupCliUnavailable
    names = chosen_names(choice)
    workspace = os.environ.get("COMFYUI_DIR")
    args = Namespace(
        workspace=(
            workspace
            if workspace and workspace != "/path/to/ComfyUI"
            else root / "ComfyUI"
        ),
        backend=None,
        gpu_card=gpu_card,
        gpu_inventory=gpu_inventory,
        use_terminal_vendor=True,
        checkpoint=None,
        upscale=plan is None or "Upscaler" in names,
        tagger=plan is None or "WDTagger" in names,
        yes=True,
        repairs=repairs,
        files=files,
    )
    folder = files or data_folder(root)

    def install():
        with installation_log(folder), status.installing() as tracker:
            if track := getattr(repairs, "track", None):
                track(tracker)
            try:
                return setup(args, root, progress=progress)
            finally:
                tracker.finished = monotonic()

    with ExitStack() as locks:
        locks.enter_context(HOST_BUSY)  # A restart ends soon.
        try:
            locks.enter_context(file_lock(HOST_LOCK, timeout=0))
        except TimeoutError:
            raise HostSetupBusy from None
        if repairs is not None and repairs.chosen is not None:
            return install()
        current = setup(args, root, preview=True)
        if plan is None:
            return current
        if (
            current.base != plan.base
            or current.gpu_overridden != plan.gpu_overridden
            or any(
                current.options.get(name) != plan.options.get(name) for name in names
            )
        ):
            raise SetupError("Host setup changed after confirmation.")
        if error := current.space.get(frozenset(names)):
            raise error  # Without this, setup would leave out what does not fit.
        if not authorize():
            raise SetupDenied
        return install()


def failure_reason(error):
    """Return the text for an error, without details that only the host may know."""
    if isinstance(error, DesktopError):
        return str(error), error.values
    if isinstance(error, SetupDenied):
        return "setup_denied", {}
    if isinstance(error, SetupCliUnavailable):
        return "setup_needs_cli", {}
    if isinstance(error, GitRequired):
        return "setup_needs_git", {"command": command("setup")}
    if isinstance(error, HostSetupBusy):
        return "setup_failed_busy", {}
    if isinstance(error, WorkspaceStartTimeout):
        return "setup_startup_timeout", {}
    if isinstance(error, RepairChangedError):
        return "repair_changed", {}
    if isinstance(error, RestoreError):
        return "repair_restore_failed", {"kept": error.kept}
    if isinstance(error, WorkflowAccessError):
        return "repair_unavailable", {}
    if isinstance(error, TaggerWorkflowError):
        return "setup_tagger_workflow", {}
    if isinstance(error, EnvironmentsError):
        return "setup_failed_python", {
            "environments": error.names,
            "needed": error.needed,
        }
    if isinstance(error, SpaceError):
        return "setup_failed_space", {"missing": error.missing}
    if isinstance(error, AssetVerificationError):
        return "setup_failed_asset", {}
    if isinstance(
        error,
        (InstallerCommandError, URLError, HTTPException, ConnectionError, TimeoutError),
    ):
        return "setup_failed_download", {}
    return "setup_failed", {}
