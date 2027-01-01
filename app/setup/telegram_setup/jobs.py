"""Queue and run Telegram host setup jobs."""

import logging
import time
from argparse import Namespace
from queue import Empty
from urllib.error import HTTPError

from app.comfy import state
from app.comfy.tagger import tag_workflow_configured
from app.setup.engine import GPUChoiceRequired, GPUUnavailable
from app.setup.install_progress import install_stopping
from app.setup.repair import RepairNeeded, WorkflowAccessError
from app.setup.setup_host import failure_text
from app.setup.telegram_setup.host_run import SetupDenied, failure_reason, host_setup
from app.setup.telegram_setup.texts import OFFER_SECONDS, chosen_names
from app.status import status
from app.storage.files import SetupError
from app.workflow.settings import workflow_works


class SetupJobs:
    def poll_timeout(self):
        if self.job is not None and self.job[1]:
            return 5
        return (
            2
            if (
                self.job
                or self.progress
                or self.activations
                or self.waiting
                or self.restarting
                or self.gpu_pending
            )
            else 25
        )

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
            track=lambda tracker: setattr(start, "installation", tracker),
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
            self.root,
            plan,
            choice,
            authorize,
            progress,
            repairs,
            self.files,
            **(
                {"gpu_card": start.gpu_card, "gpu_inventory": start.gpu_inventory}
                if start.gpu_card is not None
                else {}
            ),
        )
        if plan is None:
            tagger = result.options.get("WDTagger")
            installed = tagger is not None and tagger.installed
        else:
            names = set(chosen_names(choice)) - result.failures.keys()
            installed = "WDTagger" in names
            if installed:
                try:
                    progress("setup_checking")
                except Exception:
                    logging.warning(
                        "Could not report installation progress",
                        extra={"notice": False},
                    )
        return result, (
            self.look_at_engine() if installed and not state.desktop_mode() else None
        )

    def look_at_engine(self):
        """Return the need for a restart, as in StartRequest.restart."""
        try:
            if self.tagger_waits():
                return self.restart_blocker() or "own"
        except Exception as error:  # The owner can still restart it by hand.
            logging.warning("Could not look at ComfyUI (%s)", type(error).__name__)
            return "external"
        return None

    def tick(self):
        now = time.monotonic()
        for chat_id, (start, due, attempts) in list(self.activations.items()):
            if now >= due:
                del self.activations[chat_id]
                self.finish_activation(start, retry=True, attempts=attempts)
        self.cooldown = {chat: due for chat, due in self.cooldown.items() if now < due}
        if install_stopping.is_set():
            return
        gpu_blocker = self.gpu_settings_blocker()
        latest = None
        while True:
            try:
                latest = self.events.get_nowait()
            except Empty:
                break
        if latest is not None and self.job is not None and not self.job[2].done():
            start, key, values = latest
            self.install_text = key, values
        if self.job is not None and self.job[1] and not self.job[2].done():
            start = self.job[0]
            self.show_installation(
                start, start.installation.current if start.installation else None
            )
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
        self.tick_gpu_settings(now, gpu_blocker)
        self.check_next()
        self.tick_restart(now)

    def finish_job(self, start, installed, future):
        # Reading the error does not raise it, so waiting adds no tracebacks.
        if (error := future.exception()) is not None:
            self.job = None
            if (
                not isinstance(error, KeyboardInterrupt)
                and not install_stopping.is_set()
            ):
                self.finish_failure(start, installed, error)
            return
        if (result := future.result())[0] is None:
            self.finish_repair(start, *result[1])
            return
        plan, start.restart = result
        for name, error in plan.failures.items():
            logging.warning("%s is not installed (%s)", name, failure_text(error))
        if not installed and not (start.optional or start.retry_options) and plan.base:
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
                if installed:
                    status.failed("setup_failed")
                self.job = None
                self.discard_offer(start)
                self.show_failure(start, installed, "setup_failed")
                return
        self.job = None
        if installed and plan.failures:
            reason, values = failure_reason(next(iter(plan.failures.values())))
            status.failed("setup_failed" if values else reason)
        if not installed:
            if start.optional or start.retry_options:
                self.show_offer(start, plan)
            else:
                start.after = ("offer", plan)
                self.finish_activation(start)
            return
        self.discard_offer(start)
        if start.optional or start.retry_options:
            self.show_result(start, plan.failures)
        else:
            administrator = (
                start.group.admin_status(start.owner) if self.owns(start) else False
            )
            if administrator:
                start.after = ("result", plan.failures)
                self.finish_activation(start)
            else:
                denied = (
                    "setup_try_start_again"
                    if administrator is None
                    else "setup_denied" if self.has_owner() else "setup_needs_owner"
                )
                self.show_result(start, plan.failures, permission=denied)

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
        if isinstance(error, (GPUChoiceRequired, GPUUnavailable)) and not installed:
            if self.allowed(start):
                self.show_install_gpus(start, error.result)
            elif not start.quiet:
                self.show_denied(start)
            return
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
        if (installed or not start.quiet) and reason != "setup_denied":
            status.failed("setup_failed" if values else reason)
        if start.quiet:
            # Nobody asked for this check. Only a problem that stops images matters.
            if not isinstance(error, WorkflowAccessError) or not self.allowed(start):
                return
            self.drop_panel(start)
            start.quiet = False
        keyboard = ()
        if (start.optional or start.retry_options) and reason != "setup_denied":
            keyboard = self.retry_button(start, start.choice)
        self.show_failure(start, installed, reason, keyboard=keyboard, **values)
