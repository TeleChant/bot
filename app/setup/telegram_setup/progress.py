"""Show setup progress in Telegram."""

import logging
import time
from http.client import HTTPException
from urllib.error import HTTPError

from app.messaging.telegram_api import telegram_error
from app.setup.telegram_setup.requests import ProgressUpdate, StartRequest


class ProgressMessages:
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
