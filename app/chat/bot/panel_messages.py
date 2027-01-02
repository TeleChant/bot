"""Track the Telegram messages that belong to group settings."""

import logging
import time
from http.client import HTTPException
from urllib.error import HTTPError

from app.chat.panels import SETTINGS, STATUS
from app.messaging.telegram_api import request as telegram_request
from app.messaging.telegram_api import telegram_error
from app.messaging.topic_sessions import positive_id

PANEL_KINDS = ("status", "settings", "negative", "threshold", "started")
NETWORK_WAIT = 30
RECORD_KINDS = (*PANEL_KINDS, "filter_terms", "filter_prompts")
REQUEST_ERRORS = (HTTPException, OSError, KeyError, TypeError, ValueError)
SETTINGS_REFRESH_DISCARD_PREFIX = "settings_refresh:"


def is_filter_error(kind):
    if not isinstance(kind, str):
        return False
    label, _, owner = kind.partition(":")
    return (
        label == "filter_error"
        and owner.isascii()
        and owner.isdecimal()
        and not owner.startswith("0")
    )


def load_panel_messages(saved, chat_id):
    records = saved.get("panel_messages")
    if saved.get("chat_id", chat_id) != chat_id or not isinstance(records, list):
        return {}
    return {
        (thread, kind): tuple(dict.fromkeys(ids))
        for row in records
        if isinstance(row, list) and len(row) == 3
        for thread, kind, ids in (row,)
        if (thread is None or positive_id(thread))
        and (kind in RECORD_KINDS or is_filter_error(kind))
        and isinstance(ids, list)
        and ids
        and (
            all(positive_id(message_id) for message_id in ids)
            or (
                is_filter_error(kind)
                and len(ids) == 2
                and ids[0] is None
                and positive_id(ids[1])
            )
        )
        and (kind not in PANEL_KINDS or len(ids) == 1)
        and (not is_filter_error(kind) or len(ids) <= 2)
    }


class PanelMessages:
    initial_gpu_panel = None

    def save_panel_messages(self):
        try:
            self.save_rooms()
        except OSError as error:
            logging.warning(
                "Could not save group panel records (%s)",
                type(error).__name__,
                extra={"notice": False},
            )

    def panel_ids(self, thread, kind):
        return self.panel_messages.get((thread, kind), ())

    def record_panel(self, thread, kind, ids):
        if ids:
            self.panel_messages[thread, kind] = tuple(ids)
        else:
            self.panel_messages.pop((thread, kind), None)
        self.save_panel_messages()

    def forget_panel_topic(self, thread):
        removed = [key for key in self.panel_messages if key[0] == thread]
        for prompt in self.panel_ids(thread, "filter_prompts"):
            self.filter_inputs.pop(prompt, None)
        for key in removed:
            del self.panel_messages[key]
        if removed:
            self.save_panel_messages()

    def current_panel(self, thread, kind, fallback=None):
        ids = self.panel_ids(thread, kind)
        return ids[0] if ids else fallback if positive_id(fallback) else None

    def accepts_panel(self, message, kind, *, fallback=None):
        if message.get("chat", {}).get("id") != self.chat_id:
            return False
        thread = message.get("message_thread_id")
        message_id = message.get("message_id")
        current = self.current_panel(thread, kind, fallback)
        return (current is None or current == message_id) and not any(
            other != thread and label == kind and message_id in ids
            for (other, label), ids in self.panel_messages.items()
        )

    def gpu_panel_prefix(self, message):
        started = self.panel_ids(message.get("message_thread_id"), "started")
        return "started:" if message.get("message_id") in started else ""

    def accepts_gpu_panel(self, message):
        thread = message.get("message_thread_id")
        message_id = message.get("message_id")
        if message.get("chat", {}).get("id") != self.chat_id or not positive_id(
            message_id
        ):
            return False
        newer_start = any(
            label == "started" and ids[0] > message_id
            for (_, label), ids in self.panel_messages.items()
        )
        if self.initial_gpu_panel == (thread, message_id):
            return True
        status = self.rooms.get(STATUS, {})
        for kind in ("status", "settings", "started"):
            fallback = (
                status.get("panel")
                if kind == "status" and thread == status.get("thread")
                else None
            )
            if message_id != self.current_panel(thread, kind, fallback):
                continue
            if kind == "started" and newer_start:
                continue
            if self.accepts_panel(message, kind, fallback=fallback):
                return True
        return False

    def discard_request(self, method, fields):
        if time.monotonic() < self.discard_after:
            return None
        try:
            result = telegram_request(
                self.api, method, {"chat_id": self.chat_id, **fields}, timeout=5
            )
        except HTTPError as error:
            with error:
                if error.code in (400, 429):
                    description, delay = telegram_error(error)
                    if error.code == 429:
                        self.discard_after = time.monotonic() + delay
                    elif (
                        method == "deleteMessage"
                        and "message to delete not found" in description
                    ):
                        return True
            return None if error.code == 429 or error.code >= 500 else False
        except (OSError, HTTPException):
            # Each try can hold up all groups for five seconds.
            self.discard_after = time.monotonic() + NETWORK_WAIT
            return None
        except (KeyError, TypeError, ValueError):
            return False
        return isinstance(result, dict) and bool(result.get("result"))

    def discard_message(self, message_id, *, bot_owned=False, settings_refresh=False):
        """Delete one message and defer transient failures to normal cleanup."""
        deleted = self.discard_request("deleteMessage", {"message_id": message_id})
        if deleted is None:
            kind = "bot" if bot_owned else "user"
            if settings_refresh:
                kind = SETTINGS_REFRESH_DISCARD_PREFIX + kind
            self.pending_discards.setdefault(message_id, kind)
            self.trim_pending_discards()

    def protect_settings_refresh_sources(self, source_ids):
        for message_id in source_ids:
            kind = self.pending_discards.get(message_id, "")
            if kind.startswith(SETTINGS_REFRESH_DISCARD_PREFIX):
                del self.pending_discards[message_id]

    def trim_pending_discards(self):
        for message_id in list(self.pending_discards)[:-100]:
            del self.pending_discards[message_id]

    def discard(self, ids=(), *, menus=(), bot_ids=()):
        """Use individual deletes for keyboards so failures can remove their buttons.

        What Telegram refuses is kept for the next cleanup of the settings topic.
        """
        refused = set()
        pending = self.pending_discards
        self.pending_discards = {}
        for message_id in dict.fromkeys(menus):
            if not positive_id(message_id):
                continue
            pending.pop(message_id, None)
            fields = {"message_id": message_id}
            deleted = self.discard_request("deleteMessage", fields)
            if deleted is None:
                self.pending_discards[message_id] = "menu"
            if deleted is False:
                refused.add(message_id)
            if deleted is not True:
                self.clear_panel_buttons(message_id)
        # An explicit cleanup request still applies if it overlaps a refresh retry.
        for message_id in ids:
            if positive_id(message_id):
                kind = pending.get(message_id, "user")
                pending[message_id] = kind.removeprefix(SETTINGS_REFRESH_DISCARD_PREFIX)
        for message_id in bot_ids:
            if positive_id(message_id):
                kind = pending.get(message_id, "bot")
                pending[message_id] = kind.removeprefix(SETTINGS_REFRESH_DISCARD_PREFIX)
        messages = list(pending)
        for offset in range(0, len(messages), 100):
            batch = messages[offset : offset + 100]
            deleted = self.discard_request("deleteMessages", {"message_ids": batch})
            if deleted is False:
                owned = [
                    message_id
                    for message_id in batch
                    if pending[message_id].removeprefix(SETTINGS_REFRESH_DISCARD_PREFIX)
                    != "user"
                ]
                if owned and owned != batch:
                    deleted = self.discard_request(
                        "deleteMessages", {"message_ids": owned}
                    )
                    refused.update(set(batch) - set(owned))
                    batch = owned
                if deleted is False:
                    refused.update(batch)
                    for message_id in owned:
                        if pending[message_id] == "menu":
                            self.clear_panel_buttons(message_id)
            if deleted is None:
                self.pending_discards.update(
                    (message_id, pending[message_id]) for message_id in batch
                )
        self.trim_pending_discards()
        if refused and SETTINGS in self.rooms:
            room = self.rooms[SETTINGS]
            kept = dict.fromkeys((*room.get("refused", []), *sorted(refused)))
            room["refused"] = list(kept)[-300:]
            self.save_panel_messages()

    def retry_discards(self):
        """Delete what waited for a limit or a lost connection to end."""
        if self.pending_discards and time.monotonic() >= self.discard_after:
            self.discard()

    def clear_panel_buttons(self, message_id):
        self.discard_request(
            "editMessageReplyMarkup",
            {"message_id": message_id, "reply_markup": {"inline_keyboard": []}},
        )

    def setting_message_id(self, message, thread):
        if (
            message.get("chat", {}).get("id") == self.chat_id
            and message.get("message_thread_id") == thread
            and positive_id(message.get("message_id"))
        ):
            return message["message_id"]

    def sent_panel_id(self, result, thread):
        message = {
            "chat": {"id": self.chat_id},
            "message_thread_id": thread,
            **result,
        }
        message_id = self.setting_message_id(message, thread)
        if message_id is None:
            raise ValueError("Unexpected Telegram panel address")
        return message_id

    def replace_panel(
        self,
        kind,
        place,
        *cards,
        room=None,
        trigger=None,
        legacy=None,
        retain=(),
        activating=False,
    ):
        """Publish a complete replacement before retiring the previous IDs."""
        if place.get("chat_id") != self.chat_id:
            return
        destination = place.get("message_thread_id")
        thread = destination
        ids = (
            () if trigger is None else (self.setting_message_id(trigger, destination),)
        )
        sent = []
        try:
            for fields in cards:
                payload = {**place, **fields}
                result = (
                    self.send_room(room, fields, timeout=5)
                    if room is not None
                    else telegram_request(self.api, "sendMessage", payload, timeout=5)[
                        "result"
                    ]
                )
                if room is not None:
                    thread = self.rooms[room]["thread"]
                sent.append(self.sent_panel_id(result, thread))
        except REQUEST_ERRORS as error:
            if activating:
                if isinstance(error, HTTPError):
                    error.activation_panel = True
                raise
            if isinstance(error, HTTPError):
                with error:
                    description, _ = telegram_error(error)
                if error.code == 400 and "thread not found" in description:
                    self.forget_panel_topic(thread)
            self.discard(bot_ids=sent)
            logging.warning(
                "Could not send group panel (%s)",
                type(error).__name__,
                extra={"notice": False},
            )
            return

        old = self.panel_ids(thread, kind)
        if not old and thread == destination and positive_id(legacy):
            old = (legacy,)
        old = tuple(message_id for message_id in old if message_id not in sent)
        if kind == "status" and thread is None:
            # An application URL may only be added after this exact ID is on disk.
            status_room = self.rooms[STATUS]
            previous_panel = status_room.get("panel")
            previous_ids = self.panel_ids(thread, kind)
            status_room["panel"] = sent[0]
            self.panel_messages[thread, kind] = tuple(sent)
            try:
                self.save_rooms()
            except OSError:
                if previous_panel is None:
                    status_room.pop("panel", None)
                else:
                    status_room["panel"] = previous_panel
                if previous_ids:
                    self.panel_messages[thread, kind] = previous_ids
                else:
                    del self.panel_messages[thread, kind]
                if activating:
                    raise
                self.discard(bot_ids=sent)
                return
        elif kind == "status":
            self.rooms[STATUS]["panel"] = sent[0]
        if kind != "status" or thread is not None:
            self.record_panel(thread, kind, (*sent, *retain))
        if kind == "started":
            self.initial_gpu_panel = None
        if kind in PANEL_KINDS:
            self.discard(ids, menus=old)
        elif is_filter_error(kind):
            self.discard(old[1:], bot_ids=old[:1])
        else:
            self.discard(ids, bot_ids=old)
        return sent[0]
