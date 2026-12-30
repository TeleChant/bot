"""Forum onboarding for the host's fixed ComfyUI installation."""

import logging
import os
import threading
import time
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, replace
from http.client import HTTPException
from pathlib import PureWindowsPath
from queue import Empty, SimpleQueue
from urllib.error import HTTPError, URLError
from uuid import uuid4

from app.comfy import state
from app.comfy.tagger import tag_workflow_configured
from app.messaging.telegram_api import button, telegram_error
from app.messaging.topic_sessions import positive_id
from app.setup.setup_host import (
    HOST_LOCK,
    AssetVerificationError,
    EnvironmentsError,
    RepairChangedError,
    RepairNeeded,
    RestoreError,
    SetupCliUnavailable,
    SetupError,
    SetupPlan,
    SpaceError,
    TaggerWorkflowError,
    WorkflowAccessError,
    failure_text,
    file_lock,
    setup,
)
from app.translations import translate, user_language
from app.workflow.settings import workflow_works

# The bits of a choice in the buttons, with the keys of the texts.
OPTIONS = ((1, "Upscaler", "upscaler"), (2, "WDTagger", "tagger"))
OFFER_SECONDS = 300
RETRY_SECONDS = 24 * 60 * 60
MODELS_PER_PAGE = 8
RESTART_SECONDS = 5  # Between two looks at a ComfyUI that is in use.
# ComfyUI must not start while an installation changes its files.
HOST_BUSY = threading.Lock()
# What the owner reads if the Bot leaves ComfyUI alone.
STEPS = {
    "external": ("setup_restart",),
    "changed": ("launch_changed", "setup_restart"),
    "address": ("launch_address", "setup_restart_again"),
}


def chosen_names(choice):
    return [name for bit, name, _ in OPTIONS if choice & bit]


def clip(text, limit=200):
    """Keep a message within Telegram's limit, whatever a model is called."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def short(name, limit=60):
    """Shorten a model name in the middle, where names differ the least.

    A workflow can name a model by its path on the host, which nobody may see.
    """
    path = PureWindowsPath(name)  # It knows both kinds of separators.
    if path.anchor or ".." in path.parts or name.startswith("~"):
        name = path.name or "?"
    half = (limit - 1) // 2
    return name if len(name) <= limit else f"{name[:half]}…{name[-half:]}"


def size_text(size):
    return f"{size / 1e9:.2f} GB" if size >= 1e9 else f"{size / 1e6:.1f} MB"


@dataclass
class StartRequest:
    group: object
    message: dict
    reply: dict
    owner: int | None
    # The options have a message of their own, which activating a group leaves alone.
    optional: bool = False
    quiet: bool = False  # Nobody asked, so only what can be installed is shown.
    choice: int = 0
    after: object = None  # What to show once the group is active.
    # Whether ComfyUI must restart: "own" if the Bot can do it, or a key of STEPS.
    restart: str | None = None
    note: str = ""  # What was repaired. The next messages in this place repeat it.

    @property
    def panel(self):
        chat_id = self.group.chat_id
        return (chat_id, "options") if self.optional else chat_id


@dataclass
class InstallOffer:
    start: StartRequest
    deadline: float
    plan: SetupPlan | None  # Without a plan, the offer is to check the host again.
    restart: object = None  # The restart that this message offers or waits for.
    repair: object = None  # The repair that this message offers.
    model: str | None = None  # The chosen one. None stands for the default model.
    picked: bool = False  # Whether the message asks to confirm this one.


@dataclass
class Restart:
    """A message that waits until the Bot's own ComfyUI has loaded the image tagger."""

    start: StartRequest
    text: str
    retry: int = 0  # The options that failed in the same message.
    state: str = "wait"
    blocker: str | None = None  # Why the Bot does not restart it.


class SetupDenied(RuntimeError):
    pass


class HostSetupBusy(TimeoutError):
    pass


@dataclass
class ProgressUpdate:
    group: object
    panel: object
    fields: dict | None
    due: float = 0
    attempts: int = 0


def host_setup(
    root, plan=None, choice=0, authorize=None, progress=None, repairs=None, files=None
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
        checkpoint=None,
        upscale=plan is None or "Upscaler" in names,
        tagger=plan is None or "WDTagger" in names,
        yes=True,
        repairs=repairs,
        files=files,
    )
    with ExitStack() as locks:
        locks.enter_context(HOST_BUSY)  # A restart ends soon.
        try:
            locks.enter_context(file_lock(HOST_LOCK, timeout=0))
        except TimeoutError:
            raise HostSetupBusy from None
        if repairs is not None and repairs.chosen is not None:
            return setup(args, root, progress=progress)
        current = setup(args, root, preview=True)
        if plan is None:
            return current
        if current.base != plan.base or any(
            current.options.get(name) != plan.options.get(name) for name in names
        ):
            raise SetupError("Host setup changed after confirmation.")
        if error := current.space.get(frozenset(names)):
            raise error  # Without this, setup would leave out what does not fit.
        if not authorize():
            raise SetupDenied
        return setup(args, root, progress=progress)


def failure_reason(error):
    """Return the text for an error, without details that only the host may know."""
    if isinstance(error, SetupDenied):
        return "setup_denied", {}
    if isinstance(error, SetupCliUnavailable):
        return "setup_needs_cli", {}
    if isinstance(error, HostSetupBusy):
        return "setup_failed_busy", {}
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
    if isinstance(error, (URLError, HTTPException, ConnectionError, TimeoutError)):
        return "setup_failed_download", {}
    return "setup_failed", {}


class TelegramSetup:
    def __init__(
        self,
        api,
        request,
        activate,
        apply_config,
        root,
        idle,
        is_owner,
        has_owner=lambda: True,
        tagger_waits=lambda: False,
        restart=None,
        restart_blocker=lambda: "external",
        files=None,
        initial_language=lambda user: None,
    ):
        self.api = api
        self.request = request
        self.activate = activate
        self.initial_language = initial_language
        self.apply_config = apply_config
        self.root = root
        self.files = files
        self.idle = idle
        self.is_owner = is_owner
        self.has_owner = has_owner
        self.tagger_waits = tagger_waits
        self.submit_restart = restart
        self.restart_blocker = restart_blocker
        self.executor = ThreadPoolExecutor(1, thread_name_prefix="host-setup")
        self.offers = {}
        self.panels = {}
        self.progress = {}
        self.cooldown = {}
        self.events = SimpleQueue()
        self.activations = {}
        self.waiting = {}
        self.job = None  # The request, whether it installs, and its future.
        self.restarting = {}  # The messages that wait for the one restart.
        self.restart = None  # Its future.
        self.restart_due = 0
        self.checked = []  # Those whose rights the restart looked at,
        self.approved = []  # and those who have them.
        self.committed = False  # From here on, nobody can give up.
        self.committing = threading.Lock()

    # The messages

    def restore_completed_progress(self, group):
        if (
            group.initialized
            and not group.start_panel_pending
            and group.start_progress_id
        ):
            self.panels[group.chat_id] = group.start_progress_id
            self.show(StartRequest(group, {}, {}, None))

    def show(self, start, key=None, *, text=None, keyboard=(), **values):
        """Write the message of a request, or delete it without a text."""
        if key is not None:
            text = start.group.tr(key, **values)
        if start.note:
            text = f"{start.note}\n\n{text}" if text else start.note
        fields = (
            None
            if text is None
            else {"text": text, "reply_markup": {"inline_keyboard": list(keyboard)}}
        )
        queued = self.progress.get(start.panel)
        due = max(
            queued.due if queued else 0, self.cooldown.get(start.group.chat_id, 0)
        )
        self.progress[start.panel] = ProgressUpdate(
            start.group, start.panel, fields, due
        )
        self.pump_progress(start.panel)

    def pump_progress(self, key):
        update = self.progress[key]
        if time.monotonic() < update.due:
            return
        chat_id = update.group.chat_id
        remembered = key == chat_id  # The group remembers this one for a restart.
        panel = self.panels.get(key)
        payload = {"chat_id": chat_id}
        if panel is not None:
            payload["message_id"] = panel
        if update.fields is None:
            if panel is None:
                del self.progress[key]
                return
            method = "deleteMessage"
        else:
            payload.update(update.fields)
            method = "editMessageText" if panel is not None else "sendMessage"
        try:
            response = self.request(self.api, method, payload, timeout=5)
        except HTTPError as error:
            reason, retry = telegram_error(error)
            if error.code == 429 or (error.code >= 500 and panel is not None):
                update.attempts += 1
                update.due = time.monotonic() + (retry or 5)
                if error.code == 429:
                    self.cooldown[chat_id] = update.due
                if update.attempts <= 3:
                    return
            if error.code == 400 and "message to edit not found" in reason:
                self.panels.pop(key, None)
                update.due = time.monotonic() + 1
                return
            if (
                method == "deleteMessage"
                and error.code == 400
                and "not found" in reason
            ):
                self.panels.pop(key, None)
                if remembered and update.group.start_progress_id == panel:
                    update.group.save_start_progress(None)
            if "message is not modified" not in reason:
                logging.warning(
                    "Could not update host setup progress (HTTP %s)", error.code
                )
        except (OSError, HTTPException, ValueError) as error:
            logging.warning(
                "Could not update host setup progress (%s)", type(error).__name__
            )
        else:
            if method == "sendMessage":
                sent_id = response["result"]["message_id"]
                self.panels[key] = sent_id
                if remembered and update.group.start_progress_id is not None:
                    update.group.save_start_progress(sent_id)
            elif method == "deleteMessage":
                self.panels.pop(key, None)
                if remembered and update.group.start_progress_id == panel:
                    update.group.save_start_progress(None)
        del self.progress[key]

    def drop_panel(self, start):
        """Remove an old message, so that the next one appears at the end."""
        self.progress.pop(start.panel, None)
        panel = self.panels.pop(start.panel, None)
        if panel is None:
            return
        try:
            self.request(
                self.api,
                "deleteMessage",
                {"chat_id": start.group.chat_id, "message_id": panel},
                timeout=5,
            )
        except (OSError, HTTPException, ValueError) as error:
            logging.warning(
                "Could not delete the old host setup message (%s)",
                type(error).__name__,
            )

    # Permission

    def owns(self, start):
        return start.owner is not None and self.is_owner(start.owner)

    def allowed(self, start):
        return self.owns(start) and start.group.is_admin(start.owner)

    def show_denied(self, start):
        self.show(start, "setup_denied" if self.has_owner() else "setup_needs_owner")

    def show_failure(self, start, installed, key, *, keyboard=(), **values):
        """Tell what went wrong. Only someone who may install learns about the host."""
        # A lost connection also ends the check for administrators. An installation
        # already passed that check, so the owner still learns why it stopped.
        if (installed and self.owns(start)) or self.allowed(start):
            self.show(start, key, keyboard=keyboard, **values)
        else:
            self.show_denied(start)

    # Requests

    @staticmethod
    def request_of(group, message, reply, **options):
        sender = message.get("from") or {}
        owner = sender.get("id")
        known = (
            positive_id(owner)
            and not sender.get("is_bot")
            and not message.get("sender_chat")
        )
        return StartRequest(group, message, reply, owner if known else None, **options)

    def prepare_group_language(self, group, user_id):
        if (
            not group.initialized
            and not group.rooms
            and not group.rooms_file.exists()
            and (language := self.initial_language(user_id)) is not None
        ):
            group.language = language

    def pending(self, chat_id):
        """Return in-progress starts for this group's main setup panel."""
        now = time.monotonic()
        starts = [self.job[0]] if self.job is not None else []
        starts.extend(self.waiting.values())
        starts.extend(start for start, _, _ in self.activations.values())
        starts.extend(restart.start for restart in self.restarting.values())
        starts.extend(
            offer.start for offer in self.offers.values() if now < offer.deadline
        )
        return [start for start in starts if start.panel == chat_id]

    def installs_elsewhere(self, chat_id):
        return (
            self.job is not None
            and self.job[1]
            and self.job[0].group.chat_id != chat_id
        )

    def begin(self, group, message, reply, *, resume=False):
        start = self.request_of(group, message, reply)
        if start.owner is not None and "message_id" in message:
            for other in self.pending(group.chat_id):
                if other.owner == start.owner and "message_id" not in other.message:
                    other.message, other.reply = message, reply
        chat_id = group.chat_id
        if chat_id in self.activations:
            return
        if resume:
            if group.start_progress_id:
                self.panels[chat_id] = group.start_progress_id
            due = self.cooldown.get(chat_id, 0)
            if time.monotonic() < due:
                self.activations[chat_id] = (start, due, 0)
            else:
                self.finish_activation(start, retry=True)
            return
        self.ask(start)

    def offer_options(self, group, message, reply):
        """Look for missing options after an active group already got its reply."""
        start = self.request_of(group, message, reply, optional=True, quiet=True)
        if self.owns(start):
            self.ask(start)

    # Whose turn it is. The host does one thing at a time, and every panel waits once.

    def ask(self, start):
        """Check the host now, or as soon as it is free."""
        if self.taken(start) or self.follows_restart(start):
            return
        if self.job is None:
            self.prepare_group_language(start.group, start.owner)
            self.check(start)
            return
        running, installs, future = self.job
        if running.panel == start.panel:
            if not installs and self.owns(start) and not self.owns(running):
                previous = running.group.language
                self.prepare_group_language(start.group, start.owner)
                self.job = (start, installs, future)  # The owner can use the result.
                if start.group.language != previous:
                    self.show(start, "setup_checking")
            return
        if installs and not start.optional:  # An installation can take long.
            self.request(
                self.api,
                "sendMessage",
                {**start.reply, "text": start.group.tr("setup_busy")},
                timeout=5,
            )
            return
        waiting = self.waiting.get(start.panel)
        if waiting is not None and not self.owns(start):
            return
        previous = waiting.group.language if waiting is not None else None
        self.prepare_group_language(start.group, start.owner)
        if not start.quiet and (waiting is None or start.group.language != previous):
            self.show(start, "setup_checking")
        self.waiting[start.panel] = start

    def check_next(self):
        while self.job is None and self.waiting:
            start = self.waiting.pop(next(iter(self.waiting)))
            if not self.taken(start):
                self.check(start)

    def taken(self, start):
        """Return whether someone else has buttons there that this person cannot use."""
        return any(
            offer.start.panel == start.panel
            and time.monotonic() < offer.deadline
            and offer.start.owner != start.owner
            for offer in self.offers.values()
        ) and not self.allowed(start)

    def check(self, start):
        if not start.quiet:  # Otherwise, the current buttons work until then.
            self.discard_offer(start)
            self.show(start, "setup_checking")
        self.job = (start, False, self.executor.submit(self.run_setup, start, None))

    @staticmethod
    def repairs(start, chosen=None, model=None, authorize=None):
        """Tell setup how to look for a broken workflow, and what was chosen."""
        return Namespace(
            works=workflow_works,
            tagger_works=tag_workflow_configured,
            expected=start.group.initialized,
            chosen=chosen,
            model=model,
            authorize=authorize,
        )

    def run_repair(self, start, repair, model, progress):
        def authorize():
            if not self.allowed(start):
                raise SetupDenied

        chosen = self.repairs(start, repair, model, authorize)
        kept = host_setup(
            self.root, progress=progress, repairs=chosen, files=self.files
        ).items
        return None, (repair, kept)

    def run_setup(self, start, plan, choice=0, authorize=None, progress=None):
        """Run the setup, then look at ComfyUI, which can be slow to answer."""
        repairs = self.repairs(start)
        result = host_setup(
            self.root, plan, choice, authorize, progress, repairs, self.files
        )
        if plan is None:
            tagger = result.options.get("WDTagger")
            installed = tagger is not None and tagger.installed
        else:
            names = set(chosen_names(choice)) - result.failures.keys()
            installed = "WDTagger" in names
            if installed:
                progress("setup_checking")
        return result, self.look_at_engine() if installed else None

    def look_at_engine(self):
        """Return the need for a restart, as in StartRequest.restart."""
        try:
            if self.tagger_waits():
                return self.restart_blocker() or "own"
        except Exception as error:  # The owner can still restart it by hand.
            logging.warning("Could not look at ComfyUI (%s)", type(error).__name__)
            return "external"
        return None

    def discard_offer(self, start):
        self.offers = {
            token: offer
            for token, offer in self.offers.items()
            if offer.start.panel != start.panel
        }

    # The choice

    def offer(self, start, plan, seconds=OFFER_SECONDS):
        self.discard_offer(start)
        token = uuid4().hex
        self.offers[token] = InstallOffer(start, time.monotonic() + seconds, plan)
        return token

    def show_choice(self, token, choice):
        """Every button says which choice it stands for, so an old message stays true."""
        offer = self.offers[token]
        plan, tr = offer.plan, offer.start.group.tr
        lines = [tr("setup_select")]
        if plan.base:
            lines += ["", tr("setup_select_base")]
            lines += [f"• {clip(item)}" for item in plan.base]
        size, keyboard = plan.size, []
        for bit, name, key in OPTIONS:
            option = plan.options.get(name)
            if option is None:
                continue
            lines += ["", f"{tr(f'setup_{key}')}: {tr(f'setup_{key}_use')}"]
            if option.installed and name == "WDTagger" and offer.restart:
                lines.append(tr("setup_state_restart"))
                if offer.restart.blocker:
                    lines += [tr(key) for key in STEPS[offer.restart.blocker]]
                else:
                    keyboard.append([self.restart_button(offer.start, token)])
            elif option.installed:
                lines.append(tr("setup_state_installed"))
            elif isinstance(option.error, TaggerWorkflowError):
                lines.append(tr("setup_tagger_workflow"))
            elif option.error is not None:
                lines.append(tr("setup_state_blocked"))
            else:
                lines.append(
                    tr("setup_state_size", size=size_text(option.size))
                    if option.size
                    else tr("setup_state_ready")
                )
                lines += [f"• {clip(item)}" for item in option.items]
                if choice & bit:
                    size += option.size
                keyboard.append(
                    [
                        button(
                            tr(f"setup_{key}"),
                            f"host-setup:{token}:s{choice ^ bit}",
                            bool(choice & bit),
                        )
                    ]
                )
        lines += ["", tr("setup_select_total", size=size_text(size))]
        last = []
        if error := plan.space.get(frozenset(chosen_names(choice))):
            lines.append(
                tr("setup_select_space", missing=error.missing)
                if isinstance(error, SpaceError)
                else tr("setup_state_blocked")
            )
        elif plan.base or choice:
            last.append(button(tr("setup_confirm"), f"host-setup:{token}:i{choice}"))
        last.append(button(tr("setup_cancel"), f"host-setup:{token}:x"))
        self.show(offer.start, text="\n".join(lines), keyboard=[*keyboard, last])

    # Repairing the generation workflow

    @staticmethod
    def rebuilds_at_once(repair):
        """Return whether a rebuilt workflow has a model that is known to work."""
        return repair.kind == "rebuild" and any(known for _, known in repair.models)

    def show_repair(self, token, page=0):
        """Say what is wrong and what can be done. The buttons belong to this list."""
        offer = self.offers[token]
        repair, tr = offer.repair, offer.start.group.tr
        prefix = f"host-setup:{token}:"
        keyboard = []
        if repair.kind == "rebuild":
            lines = [tr("repair_rebuild"), tr(f"repair_{repair.cause}")]
        else:
            lines = [tr(f"repair_{repair.kind}", model=short(repair.old, 200))]
        if repair.others:
            others = ", ".join(short(name) for name in repair.others[:3])
            lines.append(tr("repair_others", models=others))
        if self.rebuilds_at_once(repair):
            lines += ["", tr("repair_uses", model=short(repair.models[0][0], 200))]
            lines += ["", tr("repair_keeps")]
            keyboard.append([button(tr("repair_rebuild_button"), f"{prefix}w")])
        else:
            keyboard += self.model_buttons(repair, tr, prefix, page, lines)
        keyboard.append([button(tr("setup_cancel"), f"{prefix}x")])
        self.show(offer.start, text="\n".join(lines), keyboard=keyboard)

    @staticmethod
    def model_buttons(repair, tr, prefix, page, lines):
        """Return the buttons to choose a model, and explain them in the lines."""
        keyboard = []
        pages = max(1, -(-len(repair.models) // MODELS_PER_PAGE))
        page = min(page, pages - 1)
        first = page * MODELS_PER_PAGE
        shown = repair.models[first : first + MODELS_PER_PAGE]
        if shown:
            lines += ["", tr("repair_choose")]
        if not all(known for _, known in repair.models):
            lines.append(tr("repair_unknown"))
        for index, (name, known) in enumerate(shown, first):
            mark = "" if known else "❔ "
            keyboard.append([button(mark + short(name), f"{prefix}m{index}")])
        turn = []
        if page:
            turn.append(button(tr("previous"), f"{prefix}p{page - 1}"))
        if page + 1 < pages:
            turn.append(button(tr("next"), f"{prefix}p{page + 1}"))
        if turn:
            keyboard.append(turn)
        if (asset := repair.asset) is not None:
            size = size_text(asset.size)
            lines += ["", tr("repair_default", model=asset.name, size=size)]
            keyboard.append([button(tr("repair_download"), f"{prefix}d")])
        elif isinstance(repair.error, AssetVerificationError):
            lines += ["", tr("repair_default_broken")]
        elif repair.error is not None:
            reason, values = failure_reason(repair.error)
            lines += ["", tr("repair_no_default"), tr(reason, **values)]
        return keyboard

    def show_replacement(self, token):
        """Show what is going to change before anything does."""
        offer = self.offers[token]
        repair, tr = offer.repair, offer.start.group.tr
        name = offer.model or repair.asset.name
        new, keeps = short(name, 200), True
        if repair.kind == "rebuild":
            lines = [tr("repair_confirm_rebuild", model=new)]
        elif name == repair.old:
            lines, keeps = [tr("repair_confirm_again", model=new)], False
        else:
            lines = [tr("repair_confirm", old=short(repair.old, 200), new=new)]
        if offer.model is None:
            size = size_text(repair.asset.size)
            lines.append(tr("repair_default", model=new, size=size))
        elif not dict(repair.models)[offer.model]:
            lines.append(tr("repair_unknown"))
        if keeps:
            lines += ["", tr("repair_keeps")]
        self.show(
            offer.start,
            text="\n".join(lines),
            keyboard=[
                [button(tr("repair_replace"), f"host-setup:{token}:w")],
                [button(tr("back"), f"host-setup:{token}:p0")],
            ],
        )

    def press_repair(self, token, offer, kind, index):
        """Return the answer to a button of a repair, and what to show after it."""
        start, repair = offer.start, offer.repair
        tr = start.group.tr
        models = [name for name, _ in repair.models]
        at_once = self.rebuilds_at_once(repair)
        if (
            kind not in ("p", "m", "d", "w")
            or (kind == "m" and index >= len(models))
            or (kind == "d" and repair.asset is None)
            or (at_once if kind != "w" else not (at_once or offer.picked))
        ):
            return tr("setup_expired"), None
        if kind != "w":
            offer.deadline = time.monotonic() + OFFER_SECONDS
            if kind != "p":
                # A new token, so that an older message cannot confirm another model.
                token = self.replace_token(token)
            offer.picked = kind != "p"
            offer.model = models[index] if kind == "m" else None
            if kind == "p":
                return None, lambda: self.show_repair(token, index)
            return None, lambda: self.show_replacement(token)
        if refused := self.refuses(start):
            return refused, None
        self.job = (
            start,
            True,
            self.executor.submit(
                self.run_repair,
                start,
                repair,
                models[0] if at_once else offer.model,
                lambda key, **values: self.events.put((start, key, values)),
            ),
        )
        return tr("repair_running"), lambda: self.show(start, "repair_running")

    def replace_token(self, token):
        new = uuid4().hex
        self.offers[new] = self.offers.pop(token)
        return new

    def refuses(self, start, busy=True):
        """Return why this person cannot change the host now, or None."""
        status = start.group.admin_status(start.owner)
        if status is None:
            return start.group.tr("setup_try_again")
        if not status:
            return start.group.tr("setup_denied")
        return start.group.tr("setup_busy") if busy and self.job is not None else None

    @staticmethod
    def available(plan, choice):
        """Return whether every chosen option is still missing and can be installed."""
        return all(
            (option := plan.options.get(name)) is not None
            and not option.installed
            and option.error is None
            for name in chosen_names(choice)
        )

    def confirm(self, query):
        _, token, action = (*query["data"].split(":"), "", "")[:3]
        offer = self.offers.get(token)
        started = None
        text = translate(
            user_language((query.get("from") or {}).get("language_code")),
            "setup_expired",
        )
        if offer is not None:
            text, started = self.press(query, token, offer, action)
        try:
            self.request(
                self.api,
                "answerCallbackQuery",
                {
                    "callback_query_id": query["id"],
                    **({"text": clip(text)} if text else {}),
                },
                timeout=5,
            )
        finally:
            if started is not None:
                started()

    def press(self, query, token, offer, action):
        """Return the answer to a button, and what to show after it."""
        start, tr = offer.start, offer.start.group.tr
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        user = query.get("from") or {}
        if (
            not message.get("date")
            or not chat.get("is_forum")
            or chat.get("id") != start.group.chat_id
            or message.get("message_thread_id") not in (None, 1)
            or not positive_id(message.get("message_id"))
            or message["message_id"] != self.panels.get(start.panel)
            or user.get("id") != start.owner
            or user.get("is_bot")
            or not self.owns(start)
        ):
            return tr("setup_denied"), None
        if self.job is not None and self.job[0] is start and self.job[1]:
            return tr("setup_installing"), None
        if time.monotonic() >= offer.deadline:
            return tr("setup_expired"), None
        kind, choice = action[:1], action[1:]
        index = int(choice) if choice.isdecimal() and choice.isascii() else 0
        choice = index if index < 4 else 0
        if kind == "x":
            self.discard_offer(start)
            return None, lambda: self.show(start)
        if offer.repair is not None:
            return self.press_repair(token, offer, kind, index)
        if kind == "s" and offer.plan is not None:
            offer.deadline = time.monotonic() + OFFER_SECONDS
            return None, lambda: self.show_choice(token, choice)
        if kind == "c" and self.waits(offer):
            with self.committing:
                if self.committed:
                    return tr("setup_restarting"), None
                del self.restarting[start.panel]
            return None, lambda: self.end_restart(offer.restart, "setup_restart")
        if (
            kind not in ("b", "i", "r")
            or (kind == "b" and (offer.restart is None or offer.restart.blocker))
            or (kind != "b" and (kind == "i") != (offer.plan is not None))
        ):
            return tr("setup_expired"), None
        if refused := self.refuses(start, busy=kind != "b"):
            return refused, None
        if kind == "b":
            return None, lambda: self.wait_for_restart(offer.restart)
        if kind == "r":
            return None, lambda: self.check(start)
        if (
            not (offer.plan.base or choice)
            or not self.available(offer.plan, choice)
            or offer.plan.space.get(frozenset(chosen_names(choice)))
        ):
            return tr("setup_expired"), None  # No message has such a button.
        start.choice, start.note = choice, ""
        self.job = (
            start,
            True,
            self.executor.submit(
                self.run_setup,
                start,
                offer.plan,
                choice,
                lambda: self.allowed(start),
                lambda key, **values: self.events.put((start, key, values)),
            ),
        )
        return tr("setup_installing"), lambda: self.show(start, "setup_installing")

    # Results

    def show_offer(self, start, plan):
        """Offer what is missing in a group that is active, if there is anything."""
        if self.follows_restart(start):  # The owner pressed during this check.
            return
        missing = [option for option in plan.options.values() if not option.installed]
        hidden = start.quiet and all(
            option.error is not None
            and not isinstance(option.error, TaggerWorkflowError)
            for option in missing
        )
        restart = None
        if start.restart:
            restart = Restart(start, start.group.tr("setup_tagger_present"))
            restart.blocker = start.restart if start.restart in STEPS else None
        if restart and (hidden or not missing) and self.allowed(start):
            if start.quiet:
                self.drop_panel(start)
                start.quiet = False
            self.offer_restart(restart)
            return
        if hidden:
            if any(offer.start.panel == start.panel for offer in self.offers.values()):
                self.discard_offer(start)  # Someone installed them on the host.
                self.drop_panel(start)
            return
        if not self.allowed(start):
            if not start.quiet:
                self.show_denied(start)
            return
        if not missing:
            self.show(start, "setup_all_installed")
            return
        if start.quiet:
            self.drop_panel(start)
            start.quiet = False
        token = self.offer(start, plan)
        self.offers[token].restart = restart
        choice = start.choice if self.available(plan, start.choice) else 0
        self.show_choice(token, choice)

    def show_result(self, start, failures):
        """List what was installed and what was not, with a button to try again."""
        if not start.choice or not self.owns(start):
            if start.optional:
                self.show(start)
            return
        tr, failed = start.group.tr, 0
        lines = [tr("setup_result")]
        for bit, name, key in OPTIONS:
            if not start.choice & bit:
                continue
            if (error := failures.get(name)) is None:
                lines += ["", f"✅ {tr(f'setup_{key}')}", tr(f"setup_{key}_done")]
            else:
                failed |= bit
                reason, values = failure_reason(error)
                lines += ["", f"❌ {tr(f'setup_{key}')}", tr(reason, **values)]
        if start.restart:
            waits = Restart(start, "\n".join(lines), failed)
            if start.restart in STEPS:
                self.end_restart(waits, *STEPS[start.restart])
            else:
                self.wait_for_restart(waits)
            return
        self.show(
            start,
            text="\n".join(lines),
            keyboard=self.retry_button(start, failed) if failed else (),
        )

    def retry_button(self, start, choice):
        start.choice = choice
        token = self.offer(start, None, RETRY_SECONDS)
        return [[button(start.group.tr("setup_retry"), f"host-setup:{token}:r")]]

    # Restarting the Bot's own ComfyUI. All messages wait for the same restart.

    @staticmethod
    def restart_button(start, token):
        return button(start.group.tr("setup_restart_button"), f"host-setup:{token}:b")

    def offer_restart(self, restart):
        """Offer to restart the Bot's own ComfyUI. Others get only the steps."""
        if restart.blocker:
            self.end_restart(restart, *STEPS[restart.blocker])
            return
        start = restart.start
        token = self.offer(start, None, RETRY_SECONDS)
        self.offers[token].restart = restart
        self.show(
            start,
            text=f"{restart.text}\n\n{start.group.tr('setup_restart_offer')}",
            keyboard=[[self.restart_button(start, token)]],
        )

    def wait_for_restart(self, restart):
        self.restarting[restart.start.panel] = restart
        self.show_restart(restart)

    def waits(self, offer):
        return (
            offer.restart is not None
            and self.restarting.get(offer.start.panel) is offer.restart
        )

    def show_restart(self, restart):
        """Show what the restart waits for, with a button to give up."""
        start, tr = restart.start, restart.start.group.tr
        token = self.offer(start, None)
        self.offers[token].restart = restart
        self.show(
            start,
            text=f"{restart.text}\n\n{tr(f'setup_restart_{restart.state}')}",
            keyboard=[[button(tr("setup_cancel"), f"host-setup:{token}:c")]],
        )

    def end_restart(self, restart, *keys, **values):
        """Show how it ended, and what the owner can do."""
        start, tr = restart.start, restart.start.group.tr
        self.discard_offer(start)
        self.show(
            start,
            text="\n\n".join([restart.text, *(tr(key, **values) for key in keys)]),
            keyboard=self.retry_button(start, restart.retry) if restart.retry else (),
        )

    def follows_restart(self, start):
        """Move the message about a restart to the end instead of checking the host."""
        restart = self.restarting.get(start.panel)
        if restart is None:
            return False
        self.drop_panel(start)
        self.show_restart(restart)
        return True

    def may_restart(self):
        """Return whether an owner still waits, or None if Telegram cannot tell."""
        self.checked = list(self.restarting.values())
        rights = [
            self.owns(restart.start)
            and restart.start.group.admin_status(restart.start.owner)
            for restart in self.checked
        ]
        self.approved = [
            restart for restart, right in zip(self.checked, rights) if right
        ]
        return bool(self.approved) or (None if None in rights else False)

    def commit(self):
        """Return whether someone with the rights still waits. If so, it goes ahead."""
        with self.committing:
            self.committed = any(
                self.restarting.get(restart.start.panel) is restart
                for restart in self.approved
            )
            return self.committed

    def run_restart(self, engine):
        """Restart ComfyUI, but never while an installation changes its files."""
        if not HOST_BUSY.acquire(blocking=False):
            return "unknown"
        with ExitStack() as locks:
            locks.callback(HOST_BUSY.release)
            try:
                locks.enter_context(file_lock(HOST_LOCK, timeout=0))
            except TimeoutError:
                return "unknown"
            return engine(self.may_restart, self.commit)

    def tick_restart(self, now):
        if self.restart is not None and self.restart.done():
            future, self.restart = self.restart, None
            self.committed = False
            self.finish_restart(now, future)
        if self.restart is None and self.restarting and now >= self.restart_due:
            self.restart = self.submit_restart(self.run_restart)

    def finish_restart(self, now, future):
        keys, values = ("setup_restart_ready",), {}
        if (error := future.exception()) is not None:
            reason = "setup_restart_failed"
            if hasattr(error, "values"):  # A ComfyError has a text of its own.
                reason, values = str(error), error.values
            logging.warning(
                "ComfyUI did not restart (%s: %s)", type(error).__name__, reason
            )
            keys = (reason, "setup_restart_again")
        elif (outcome := future.result()) in ("busy", "unknown"):
            self.restart_due = now + RESTART_SECONDS
            state = "web" if outcome == "busy" else "wait"
            for restart in self.restarting.values():
                if restart.state != state:
                    restart.state = state
                    self.show_restart(restart)
            return
        elif outcome in STEPS:
            keys = STEPS[outcome]
        elif outcome == "denied":
            for restart in self.checked:
                if self.restarting.get(restart.start.panel) is restart:
                    del self.restarting[restart.start.panel]
                    self.discard_offer(restart.start)
                    self.show_denied(restart.start)
            return
        self.idle.extend()  # A new ComfyUI may be running.
        waiting, self.restarting = self.restarting, {}
        for restart in waiting.values():
            self.end_restart(restart, *keys, **values)

    def show_after(self, start):
        """Continue with the options in a message of their own."""
        if start.after is None or not start.group.initialized:
            return
        kind, value = start.after
        start.after = None
        options = replace(start, optional=True, note="")
        self.drop_panel(options)
        if kind == "offer":
            options.quiet = True
            self.show_offer(options, value)
        elif options.choice:
            self.show_result(options, value)

    def finish_activation(self, start, *, retry=False, attempts=0):
        chat_id = start.group.chat_id
        try:
            activated = self.activate(
                start.group,
                start.message,
                retry=retry,
                progress_id=self.panels.get(chat_id),
            )
        except HTTPError as error:
            if not start.group.initialized:
                self.show(start, "setup_failed")
                return
            if error.code == 429:
                _, delay = telegram_error(error)
                due = time.monotonic() + max(1, delay)
                self.cooldown[chat_id] = max(self.cooldown.get(chat_id, 0), due)
                if attempts < 3:
                    self.activations[chat_id] = (start, due, attempts + 1)
                    self.show(start, "setup_activation_wait")
                    return
            self.show(start, "setup_activation_reply_failed")
        except (OSError, HTTPException, KeyError, ValueError) as error:
            logging.warning(
                "Could not finish group activation (%s)", type(error).__name__
            )
            self.show(
                start,
                (
                    "setup_activation_reply_failed"
                    if start.group.initialized
                    else "setup_failed"
                ),
            )
        else:
            self.show(start, None if activated else "setup_failed")
        self.show_after(start)

    def tick(self):
        now = time.monotonic()
        for chat_id, (start, due, attempts) in list(self.activations.items()):
            if now >= due:
                del self.activations[chat_id]
                self.finish_activation(start, retry=True, attempts=attempts)
        self.cooldown = {chat: due for chat, due in self.cooldown.items() if now < due}
        latest = None
        while True:
            try:
                latest = self.events.get_nowait()
            except Empty:
                break
        if latest is not None and self.job is not None and not self.job[2].done():
            start, key, values = latest
            self.show(start, key, **values)
        for key in list(self.progress):
            self.pump_progress(key)
        for offer in self.offers.values():
            if self.waits(offer):  # It can be given up as long as it waits.
                offer.deadline = now + OFFER_SECONDS
        self.offers = {
            token: offer
            for token, offer in self.offers.items()
            if now < offer.deadline
            or (self.job is not None and self.job[0] is offer.start and self.job[1])
        }
        if self.job is not None and self.job[2].done():
            self.finish_job(*self.job)
        self.check_next()
        self.tick_restart(now)

    def finish_job(self, start, installed, future):
        # Reading the error does not raise it, so waiting adds no tracebacks.
        if (error := future.exception()) is not None:
            self.job = None
            self.finish_failure(start, installed, error)
            return
        if (result := future.result())[0] is None:
            self.finish_repair(start, *result[1])
            return
        plan, start.restart = result
        for name, error in plan.failures.items():
            logging.warning("%s is not installed (%s)", name, failure_text(error))
        if not installed and not start.optional and plan.base:
            self.job = None
            if self.allowed(start):
                self.show_choice(self.offer(start, plan), 0)
            else:
                self.show_denied(start)
            return
        if installed or not start.optional:
            try:
                if not self.apply_config(plan.updates, self.idle):
                    return  # Try again when the current images are done.
            except Exception as error:  # Do not try again on every tick.
                logging.error("Could not apply host setup (%s)", type(error).__name__)
                self.job = None
                self.discard_offer(start)
                self.show_failure(start, installed, "setup_failed")
                return
        self.job = None
        if not installed:
            if start.optional:
                self.show_offer(start, plan)
            else:
                start.after = ("offer", plan)
                self.finish_activation(start)
            return
        self.discard_offer(start)
        if start.optional:
            self.show_result(start, plan.failures)
        elif self.allowed(start):
            start.after = ("result", plan.failures)
            self.finish_activation(start)
        else:
            self.show_denied(start)

    def finish_repair(self, start, repair, kept):
        """Say what was repaired, then look for what else is wrong or missing."""
        self.job = None
        tr = start.group.tr
        lines = [tr("repair_done")]
        lines += [tr("repair_kept", name=name) for name in kept]
        if repair.kind == "checkpoint":
            lines.append(tr("repair_groups"))
        start.note = "\n".join(lines)
        self.check(start)

    def finish_failure(self, start, installed, error):
        if installed:
            self.discard_offer(start)
        if isinstance(error, RepairNeeded):
            if self.follows_restart(start):  # The owner pressed during this check.
                return
            if not self.allowed(start):
                if not start.quiet:
                    self.show_denied(start)
                return
            if start.quiet:
                self.drop_panel(start)
                start.quiet = False
            token = self.offer(start, None)
            self.offers[token].repair = error.repair
            self.show_repair(token)
            return
        detail = type(error).__name__
        if isinstance(error, SetupError):
            detail = str(error)
        elif isinstance(error, HTTPError):
            detail = f"HTTP {error.code} from installer"
        logging.warning("Host setup failed (%s)", detail)
        reason, values = failure_reason(error)
        if start.quiet:
            # Nobody asked for this check. Only a problem that stops images matters.
            if not isinstance(error, WorkflowAccessError) or not self.allowed(start):
                return
            self.drop_panel(start)
            start.quiet = False
        keyboard = ()
        if start.optional and reason != "setup_denied":
            keyboard = self.retry_button(start, start.choice)
        self.show_failure(start, installed, reason, keyboard=keyboard, **values)
