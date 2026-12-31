"""Check setup permissions and activate Telegram groups."""

import logging
import time
from dataclasses import replace
from http.client import HTTPException
from urllib.error import HTTPError

from app.messaging.telegram_api import telegram_error
from app.messaging.topic_sessions import positive_id
from app.setup.telegram_setup.progress import installation_failure
from app.setup.telegram_setup.requests import StartRequest


class Groups:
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
            if installed:
                progress = start.installation.current if start.installation else None
                self.show(
                    start,
                    text=installation_failure(
                        start,
                        key,
                        values,
                        bool(keyboard),
                        progress=progress,
                        stopped=(
                            start.installation.finished if start.installation else None
                        ),
                    ),
                    keyboard=keyboard,
                )
            else:
                self.show(start, key, keyboard=keyboard, **values)
        elif installed:
            denied = "setup_denied" if self.has_owner() else "setup_needs_owner"
            self.show(start, text=installation_failure(start, denied, {}))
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

    def refuses(self, start, busy=True):
        """Return why this person cannot change the host now, or None."""
        status = start.group.admin_status(start.owner)
        if status is None:
            return start.group.tr("setup_try_again")
        if not status:
            return start.group.tr("setup_denied")
        return start.group.tr("setup_busy") if busy and self.job is not None else None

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
        activated = False
        try:
            activated = self.activate(
                start.group,
                start.message,
                retry=retry and start.group.initialized,
                progress_id=self.panels.get(chat_id),
            )
        except HTTPError as error:
            initialized = start.group.initialized
            if error.code == 429 and (
                initialized or getattr(error, "activation_panel", False)
            ):
                with error:
                    _, delay = telegram_error(error)
                due = time.monotonic() + max(1, delay)
                self.cooldown[chat_id] = max(self.cooldown.get(chat_id, 0), due)
                if attempts < 3:
                    self.activations[chat_id] = (start, due, attempts + 1)
                    if initialized:
                        self.show(start, "setup_activation_wait")
                    return
            self.show(
                start,
                "setup_activation_reply_failed" if initialized else "setup_failed",
            )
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
            if activated and start.after and start.after[0] == "result":
                _, failures = start.after
                start.after = None
                self.show_result(start, failures)
            else:
                self.show(start, None if activated else "setup_failed")
        self.show_after(start)
        self.activation_finished(
            start.group, activated and not start.group.start_panel_pending
        )
