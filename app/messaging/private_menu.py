"""Manage the Telegram messages used by private settings."""

import logging
from http.client import HTTPException
from urllib.error import HTTPError

from app.messaging.telegram_api import telegram_error


def discard_message(api, request, chat_id, message_id, *, menu=False):
    fields = {"chat_id": chat_id, "message_id": message_id}
    try:
        request(api, "deleteMessage", fields)
    except (OSError, HTTPException) as error:
        if isinstance(error, HTTPError):
            error.close()
    else:
        return
    if menu:
        clear_buttons(api, request, fields)


def discard_messages(api, request, chat_id, message_ids):
    """Delete messages with one short request, because the main loop waits for it."""
    fields = {"chat_id": chat_id, "message_ids": message_ids[-100:]}
    try:
        request(api, "deleteMessages", fields, timeout=5)
    except (OSError, HTTPException) as error:
        if isinstance(error, HTTPError):
            error.close()


def clear_buttons(api, request, fields):
    try:
        request(
            api,
            "editMessageReplyMarkup",
            {**fields, "reply_markup": {"inline_keyboard": []}},
        )
    except (OSError, HTTPException) as error:
        if isinstance(error, HTTPError):
            error.close()


def update_menu(api, request, fields, message_id):
    """Return the ID of the edited menu or its replacement."""
    address = {"chat_id": fields["chat_id"], "message_id": message_id}
    edit = {key: value for key, value in fields.items() if key != "message_thread_id"}
    try:
        request(api, "editMessageText", {**edit, **address})
    except HTTPError as error:
        with error:
            description, _ = telegram_error(error)
        if error.code == 400 and "message is not modified" in description:
            return message_id
    except (OSError, HTTPException):
        pass
    else:
        return message_id
    replacement = request(api, "sendMessage", fields)["result"]["message_id"]
    clear_buttons(api, request, address)
    return replacement


class PrivateMenu:
    def __init__(self, api, request):
        self.api = api
        self.request = request
        self.current = {}
        self.temporary = {}
        self.temporary_view = {}
        self.keyboards = {}

    def track_temporary(self, user_id, message_id):
        self.temporary.setdefault(user_id, []).append(message_id)

    def accepts_callback(self, user_id, message_id):
        # After a restart there is no current menu yet.
        if self.current.setdefault(user_id, message_id) == message_id:
            return True
        discard_message(self.api, self.request, user_id, message_id, menu=True)
        return False

    def send(self, user_id, text, reply_markup=None, *, temporary=False):
        fields = {"chat_id": user_id, "text": text}
        if reply_markup is not None:
            fields["reply_markup"] = reply_markup
        message = self.request(self.api, "sendMessage", fields)["result"]
        if temporary:
            self.track_temporary(user_id, message["message_id"])
        return message

    def show(
        self,
        user_id,
        text,
        reply_markup=None,
        *,
        message_id=None,
        replace_old=False,
        temporary_view=False,
    ):
        if not temporary_view and user_id in self.temporary_view:
            self.clean_input(user_id)
        markup = {"inline_keyboard": []} if reply_markup is None else reply_markup
        if message_id is None:
            current = self.send(user_id, text, reply_markup)["message_id"]
        else:
            current = update_menu(
                self.api,
                self.request,
                {"chat_id": user_id, "text": text, "reply_markup": markup},
                message_id,
            )
        if replace_old and message_id is not None and current != message_id:
            discard_message(self.api, self.request, user_id, message_id, menu=True)
        previous = self.current.get(user_id)
        self.current[user_id] = current
        if temporary_view:
            self.temporary_view[user_id] = current
        if previous is not None and previous not in (current, message_id):
            discard_message(self.api, self.request, user_id, previous, menu=True)

    def show_keyboard(self, user_id, text, markup, closed):
        self.clean_input(user_id)
        self.send(user_id, text, markup, temporary=True)
        self.keyboards[user_id] = closed

    def clean_input(self, user_id, *, reply_id=None):
        self.temporary_view.pop(user_id, None)
        if user_id in self.keyboards:
            closed = self.keyboards[user_id]
            try:
                self.send(user_id, closed, {"remove_keyboard": True}, temporary=True)
            except (OSError, HTTPException) as error:
                if isinstance(error, HTTPError):
                    error.close()
                logging.warning(
                    "Could not remove the private keyboard (%s)", type(error).__name__
                )
            else:
                del self.keyboards[user_id]
        messages = self.temporary.pop(user_id, [])
        if reply_id is not None:
            messages.append(reply_id)
        for message_id in messages:
            discard_message(self.api, self.request, user_id, message_id)
