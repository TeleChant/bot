"""Forum onboarding for the host's fixed ComfyUI installation."""

import logging
import os
import time
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from http.client import HTTPException
from queue import Empty, SimpleQueue
from urllib.error import HTTPError, URLError
from uuid import uuid4

from setup_host import (
    HOST_LOCK,
    AssetVerificationError,
    EnvironmentsError,
    MissingUpscalerError,
    SetupCliUnavailable,
    SetupError,
    SetupPlan,
    SpaceError,
    failure_text,
    file_lock,
    setup,
)
from telegram_api import telegram_error
from topic_sessions import positive_id


@dataclass
class StartRequest:
    group: object
    message: dict
    reply: dict
    owner: int | None
    failures: dict = field(default_factory=dict)  # Optional parts, and why.


@dataclass
class InstallOffer:
    start: StartRequest
    deadline: float
    plan: SetupPlan


class SetupDenied(RuntimeError):
    pass


class HostSetupBusy(TimeoutError):
    pass


@dataclass
class ProgressUpdate:
    group: object
    fields: dict | None
    due: float = 0
    attempts: int = 0


def host_setup(root, plan=None, authorize=None, progress=None):
    from bot import COMFY_CLI

    if not COMFY_CLI:
        raise SetupCliUnavailable
    workspace = os.environ.get("COMFYUI_DIR")
    args = Namespace(
        workspace=(
            workspace
            if workspace and workspace != "/path/to/ComfyUI"
            else root / "ComfyUI"
        ),
        backend=None,
        checkpoint=None,
        upscale=os.environ.get("COMFY_SETUP_WITH_UPSCALE") == "1",
        tagger=os.environ.get("COMFY_SETUP_WITH_TAGGER") == "1",
        yes=True,
    )
    with ExitStack() as locks:
        try:
            locks.enter_context(file_lock(HOST_LOCK, timeout=0))
        except TimeoutError:
            raise HostSetupBusy from None
        current = setup(args, root, preview=True)
        if plan is None:
            return current
        if current != plan:
            raise SetupError("Host setup changed after confirmation.")
        if not authorize():
            raise SetupDenied
        return setup(args, root, progress=progress)


class TelegramSetup:
    def __init__(self, api, request, activate, apply_config, root, idle, is_owner):
        self.api = api
        self.request = request
        self.activate = activate
        self.apply_config = apply_config
        self.root = root
        self.idle = idle
        self.is_owner = is_owner
        self.executor = ThreadPoolExecutor(1, thread_name_prefix="host-setup")
        self.offers = {}
        self.panels = {}
        self.progress = {}
        self.cooldown = {}
        self.events = SimpleQueue()
        self.activations = {}
        self.job = None

    def restore_completed_progress(self, group):
        if (
            group.initialized
            and not group.start_panel_pending
            and group.start_progress_id
        ):
            self.panels[group.chat_id] = group.start_progress_id
            self.show(group)

    def show(self, group, key=None, *, keyboard=None, **values):
        chat_id = group.chat_id
        fields = (
            None
            if key is None
            else {
                "text": group.tr(key, **values),
                "reply_markup": {"inline_keyboard": [keyboard] if keyboard else []},
            }
        )
        queued = self.progress.get(chat_id)
        due = max(queued.due if queued else 0, self.cooldown.get(chat_id, 0))
        self.progress[chat_id] = ProgressUpdate(group, fields, due)
        self.pump_progress(chat_id)

    def pump_progress(self, chat_id):
        update = self.progress[chat_id]
        if time.monotonic() < update.due:
            return
        panel = self.panels.get(chat_id)
        payload = {"chat_id": chat_id}
        if panel is not None:
            payload["message_id"] = panel
        if update.fields is None:
            if panel is None:
                del self.progress[chat_id]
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
                self.panels.pop(chat_id, None)
                update.due = time.monotonic() + 1
                return
            if (
                method == "deleteMessage"
                and error.code == 400
                and "not found" in reason
            ):
                self.panels.pop(chat_id, None)
                if update.group.start_progress_id == panel:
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
                self.panels[chat_id] = sent_id
                if update.group.start_progress_id is not None:
                    update.group.save_start_progress(sent_id)
            elif method == "deleteMessage":
                self.panels.pop(chat_id, None)
                if update.group.start_progress_id == panel:
                    update.group.save_start_progress(None)
        del self.progress[chat_id]

    def allowed(self, start):
        return (
            start.owner is not None
            and self.is_owner(start.owner)
            and start.group.is_admin(start.owner)
        )

    def show_failure(self, start, installed, reason, **values):
        """Tell what went wrong. Only someone who may install learns about the host."""
        # A lost connection also ends the check for administrators. An installation
        # already passed that check, so the owner still learns why it stopped.
        if not self.allowed(start) and not (
            installed and start.owner is not None and self.is_owner(start.owner)
        ):
            reason, values = "setup_denied", {}
        self.show(start.group, reason, **values)

    def begin(self, group, message, reply, *, resume=False):
        sender = message.get("from") or {}
        owner = sender.get("id")
        start = StartRequest(
            group,
            message,
            reply,
            (
                owner
                if (
                    positive_id(owner)
                    and not sender.get("is_bot")
                    and not message.get("sender_chat")
                )
                else None
            ),
        )
        if group.chat_id in self.activations:
            return
        if resume:
            if group.start_progress_id:
                self.panels[group.chat_id] = group.start_progress_id
            due = self.cooldown.get(group.chat_id, 0)
            if time.monotonic() < due:
                self.activations[group.chat_id] = (start, due, 0)
            else:
                self.finish_activation(start, retry=True)
            return
        if self.job is not None:
            if self.job[0].group.chat_id != group.chat_id:
                self.request(
                    self.api,
                    "sendMessage",
                    {**start.reply, "text": group.tr("setup_busy")},
                    timeout=5,
                )
            return
        if any(
            offer.start.group.chat_id == group.chat_id
            and time.monotonic() < offer.deadline
            and offer.start.owner != start.owner
            for offer in self.offers.values()
        ) and not self.allowed(start):
            return
        self.discard_offer(start)
        self.show(start.group, "setup_checking")
        self.job = (start, False, self.executor.submit(host_setup, self.root))

    def confirm(self, query):
        token = query["data"].removeprefix("host-setup:")
        offer = self.offers.get(token)
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        user = query.get("from") or {}
        text = "This installation confirmation has expired. Send /start again."
        started = None
        active = (
            offer is not None
            and self.job is not None
            and self.job[:2] == (offer.start, True)
        )
        if offer and (active or time.monotonic() < offer.deadline):
            start = offer.start
            text = start.group.tr("setup_denied")
            if (
                message.get("date", 0)
                and chat.get("is_forum")
                and chat.get("id") == start.group.chat_id
                and message.get("message_thread_id") in (None, 1)
                and positive_id(message.get("message_id"))
                and message["message_id"] == self.panels.get(start.group.chat_id)
                and user.get("id") == start.owner
                and not user.get("is_bot")
                and self.allowed(start)
            ):
                if self.job is not None:
                    text = start.group.tr(
                        "setup_installing"
                        if self.job[:2] == (start, True)
                        else "setup_busy"
                    )
                else:
                    self.job = (
                        start,
                        True,
                        self.executor.submit(
                            host_setup,
                            self.root,
                            offer.plan,
                            lambda: self.allowed(start),
                            lambda key, **values: self.events.put((start, key, values)),
                        ),
                    )
                    started = start
                    text = start.group.tr("setup_installing")
        try:
            self.request(
                self.api,
                "answerCallbackQuery",
                {"callback_query_id": query["id"], "text": text},
                timeout=5,
            )
        finally:
            if started is not None:
                self.show(started.group, "setup_installing")

    def discard_offer(self, start):
        self.offers = {
            token: offer
            for token, offer in self.offers.items()
            if offer.start.group.chat_id != start.group.chat_id
        }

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
                self.show(start.group, "setup_failed")
                return
            if error.code == 429:
                _, delay = telegram_error(error)
                due = time.monotonic() + max(1, delay)
                self.cooldown[chat_id] = max(self.cooldown.get(chat_id, 0), due)
                if attempts < 3:
                    self.activations[chat_id] = (start, due, attempts + 1)
                    self.show(start.group, "setup_activation_wait")
                    return
            self.show(start.group, "setup_activation_reply_failed")
        except (OSError, HTTPException, KeyError, ValueError) as error:
            logging.warning(
                "Could not finish group activation (%s)", type(error).__name__
            )
            self.show(
                start.group,
                (
                    "setup_activation_reply_failed"
                    if start.group.initialized
                    else "setup_failed"
                ),
            )
        else:
            if activated and start.failures:
                self.show(
                    start.group,
                    "setup_options_failed",
                    items=self.failed_options(start),
                )
            else:
                self.show(start.group, None if activated else "setup_failed")

    @staticmethod
    def failed_options(start):
        lines = []
        for name, error in start.failures.items():
            if isinstance(error, SpaceError):
                name += start.group.tr("setup_option_space", missing=error.missing)
            lines.append(name)
        return "\n".join(lines)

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
            self.show(start.group, key, **values)
        for chat_id in list(self.progress):
            self.pump_progress(chat_id)
        self.offers = {
            token: offer
            for token, offer in self.offers.items()
            if now < offer.deadline
            or (self.job is not None and self.job[:2] == (offer.start, True))
        }
        if self.job is None:
            return
        start, installed, future = self.job
        if not future.done():
            return
        try:
            result = future.result()
        except Exception as error:
            self.job = None
            if installed:
                self.discard_offer(start)
            detail = type(error).__name__
            if isinstance(error, SetupError):
                detail = str(error)
            elif isinstance(error, HTTPError):
                detail = f"HTTP {error.code} from installer"
            logging.warning("Host setup failed (%s)", detail)
            values = {}
            if isinstance(error, SetupDenied):
                reason = "setup_denied"
            elif isinstance(error, SetupCliUnavailable):
                reason = "setup_needs_cli"
            elif isinstance(error, HostSetupBusy):
                reason = "setup_failed_busy"
            elif isinstance(error, MissingUpscalerError):
                reason, values = "setup_failed_upscaler", {"models": error.models}
            elif isinstance(error, EnvironmentsError):
                reason = "setup_failed_python"
                values = {"environments": error.names, "needed": error.needed}
            elif isinstance(error, SpaceError):
                reason, values = "setup_failed_space", {"missing": error.missing}
            elif isinstance(error, AssetVerificationError):
                reason = "setup_failed_asset"
            elif isinstance(
                error, (URLError, HTTPException, ConnectionError, TimeoutError)
            ):
                reason = "setup_failed_download"
            else:
                reason = "setup_failed"
            self.show_failure(start, installed, reason, **values)
            return
        if not installed and result.items:
            self.job = None
            if not self.allowed(start):
                self.show(start.group, "setup_denied")
                return
            token = uuid4().hex
            self.offers[token] = InstallOffer(start, now + 300, result)
            self.show(
                start.group,
                "setup_offer",
                items="\n".join(result.items),
                keyboard=[
                    {
                        "text": start.group.tr("setup_confirm"),
                        "callback_data": f"host-setup:{token}",
                    }
                ],
            )
            return
        try:
            if not self.apply_config(result.updates, self.idle):
                return
        except Exception as error:  # Do not try again on every tick.
            logging.error("Could not apply host setup (%s)", type(error).__name__)
            self.job = None
            self.discard_offer(start)
            self.show_failure(start, installed, "setup_failed")
            return
        self.job = None
        for name, error in result.failures.items():
            logging.warning("%s is not installed (%s)", name, failure_text(error))
        if installed:
            self.discard_offer(start)
            if not self.allowed(start):
                self.show(start.group, "setup_denied")
                return
        if result.failures and self.allowed(start):
            start.failures = result.failures
        self.finish_activation(start)
