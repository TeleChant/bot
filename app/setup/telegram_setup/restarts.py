"""Coordinate ComfyUI restarts during Telegram setup."""

import logging
from contextlib import ExitStack

from app.comfy.api import ComfyError
from app.messaging.telegram_api import button
from app.setup.setup_host import HOST_LOCK, file_lock
from app.setup.telegram_setup.host_run import HOST_BUSY
from app.setup.telegram_setup.texts import RETRY_SECONDS, STEPS
from app.status import status

RESTART_SECONDS = 5  # Between two looks at a ComfyUI that is in use.


class Restarts:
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
            try:
                return engine(self.may_restart, self.commit)
            except Exception as error:
                status.failed(
                    str(error)
                    if isinstance(error, ComfyError) and not error.values
                    else "setup_restart_failed"
                )
                raise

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
