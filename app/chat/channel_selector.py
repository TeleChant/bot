"""The registered owner's private confirmation and Channel picker."""

from concurrent.futures import CancelledError
from dataclasses import dataclass
from http.client import HTTPException
from secrets import randbelow, token_hex
from urllib.error import HTTPError

from app.chat.channel_access import CHANNEL_RIGHTS, user_id
from app.chat.jobs_channel import private_chat_id
from app.chat.jobs_topic import message_id
from app.messaging.telegram_api import button
from app.translations import CATALOGS, DEFAULT_LANGUAGE, translate

START_PARAMETER = "channel-setup"
CALLBACK = "channel-setup:"
PICKER_RIGHTS = dict.fromkeys(
    (
        "is_anonymous",
        "can_change_info",
        "can_manage_video_chats",
        "can_restrict_members",
        "can_promote_members",
        "can_pin_messages",
        "can_post_stories",
        "can_edit_stories",
        "can_delete_stories",
        "can_manage_topics",
        "can_manage_direct_messages",
        "can_send_welcome_messages",
    ),
    False,
) | dict.fromkeys(("can_manage_chat", *CHANNEL_RIGHTS), True)


def notification_button(username, language):
    return {
        "text": translate(language, "channel_setup_entry"),
        "url": f"https://t.me/{username}?start={START_PARAMETER}",
    }


@dataclass
class Selection:
    owner: int
    language: str
    token: str
    view: tuple
    request_id: int | None = None
    keyboard_id: int | None = None

    def tr(self, key):
        return translate(self.language, key)


class ChannelSelector:
    """Keep menu state on the private dispatcher and send binding work to submit()."""

    def __init__(self, menu, access, is_owner, submit, *, repair=None):
        self.menu = menu
        self.access = access
        self.is_owner = is_owner
        self.submit = submit
        self.repair = repair
        self.entry = None
        self.flow = None
        self.job = None
        # Use a dedicated negative range, with a fresh starting point after restart.
        self.next_request = -(2**30 + randbelow(2**30))

    def entry_button(self, owner, language):
        """Build the entry immediately before one PrivateMenu.show() call."""
        if not user_id(owner) or self.is_owner(owner) is not True:
            return None
        token = token_hex(8)
        self.entry = owner, self.menu.revisions.get(owner, 0) + 1, token
        return button(
            translate(language, "channel_setup_entry"), f"{CALLBACK}open:{token}"
        )

    def entry_rows(self, owner, language):
        entry = self.entry_button(owner, language)
        if entry is None:
            return []
        rows = [[entry]]
        if self.repair is not None and self.access.binding is not None:
            rows.append(
                [
                    button(
                        translate(language, "channel_setup_repair"),
                        f"{CALLBACK}repair:{self.entry[2]}",
                    )
                ]
            )
        return rows

    def _private_owner(self, message, actor):
        chat = message.get("chat") or {}
        owner = actor.get("id")
        if (
            user_id(owner)
            and actor.get("is_bot") is False
            and chat.get("type") == "private"
            and type(chat.get("id")) is int
            and chat["id"] == owner
            and message.get("sender_chat") is None
            and self.is_owner(owner) is True
        ):
            return owner

    def _view(self, owner):
        return self.menu.current.get(owner), self.menu.revisions.get(owner, 0)

    def _current(self, flow):
        return (
            self.flow is flow
            and self._view(flow.owner) == flow.view
            and self.is_owner(flow.owner) is True
        )

    def _show(self, flow, key, buttons, *, temporary_view=False):
        self.menu.show(
            flow.owner,
            flow.tr(key),
            {"inline_keyboard": buttons},
            message_id=flow.view[0],
            replace_old=True,
            question=True,
            temporary_view=temporary_view,
        )
        flow.view = self._view(flow.owner)

    def _confirm(self, owner, language, *, message=None):
        self.entry = None
        language = language if language in CATALOGS else DEFAULT_LANGUAGE
        flow = self.flow = Selection(owner, language, token_hex(8), (message, 0))
        self._show(
            flow,
            "channel_setup_confirm",
            [
                [
                    button(
                        flow.tr("channel_setup_continue"),
                        f"{CALLBACK}confirm:{flow.token}",
                    )
                ],
                self._cancel_row(flow),
            ],
        )

    def open(self, message, language):
        """Open from an authenticated private /start channel-setup message."""
        owner = self._private_owner(message, message.get("from") or {})
        if owner is None:
            return False
        self._confirm(owner, language, message=self.menu.current.get(owner))
        return True

    @staticmethod
    def _cancel_row(flow):
        return [button(flow.tr("cancel"), f"{CALLBACK}cancel:{flow.token}")]

    def _picker(self, flow):
        request_id = self.next_request
        self.next_request += 1
        keyboard = self.menu.show_keyboard(
            flow.owner,
            flow.tr("channel_setup_picker"),
            {
                "keyboard": [
                    [
                        {
                            "text": flow.tr("channel_setup_choose"),
                            "request_chat": {
                                "request_id": request_id,
                                "chat_is_channel": True,
                                "chat_has_username": False,
                                "bot_administrator_rights": PICKER_RIGHTS,
                                "user_administrator_rights": dict(
                                    PICKER_RIGHTS, can_promote_members=True
                                ),
                            },
                        }
                    ]
                ],
                "one_time_keyboard": True,
                "resize_keyboard": True,
            },
            flow.tr("channel_setup_keyboard_closed"),
        )
        flow.request_id = request_id
        flow.keyboard_id = keyboard["message_id"]
        flow.token = token_hex(8)
        self._show(
            flow,
            "channel_setup_picker_open",
            [self._cancel_row(flow)],
            temporary_view=True,
        )

    def _result(self, flow, key):
        self.flow = None
        self._show(flow, key, self.entry_rows(flow.owner, flow.language))

    def _active_picker(self, flow):
        return self.menu.temporary_view.get(flow.owner) == flow.view[
            0
        ] and flow.keyboard_id in self.menu.temporary.get(flow.owner, ())

    def handle_callback(self, query, language=DEFAULT_LANGUAGE):
        data = query.get("data", "")
        if not isinstance(data, str) or not data.startswith(CALLBACK):
            return False
        message = query.get("message") or {}
        owner = self._private_owner(message, query.get("from") or {})
        if owner is None:
            return True
        try:
            self.menu.request(
                self.menu.api,
                "answerCallbackQuery",
                {"callback_query_id": query["id"]},
                timeout=5,
            )
        except (HTTPException, OSError) as error:
            if isinstance(error, HTTPError):
                error.close()

        number = message.get("message_id")
        view = self._view(owner)
        if not message_id(number) or view[0] != number:
            return True
        action, _, token = data[len(CALLBACK) :].partition(":")
        if action == "open" and self.entry == (owner, view[1], token):
            self._confirm(owner, language, message=number)
        elif (
            action == "repair"
            and self.entry == (owner, view[1], token)
            and self.repair is not None
        ):
            self.entry = None
            if self.repair(owner):
                flow = Selection(owner, language, token, view)
                self._result(flow, "channel_setup_repair_queued")
        elif (
            (flow := self.flow)
            and flow.owner == owner
            and self._current(flow)
            and token == flow.token
        ):
            if (
                action == "confirm"
                and flow.request_id is None
                and owner not in self.menu.keyboards
            ):
                self._picker(flow)
            elif action == "cancel" and (
                self._active_picker(flow)
                if flow.request_id is not None
                else owner not in self.menu.keyboards
            ):
                self._result(flow, "channel_setup_cancelled")
        return True

    def handle_shared(self, message):
        shared = message.get("chat_shared")
        flow = self.flow
        owner = self._private_owner(message, message.get("from") or {})
        number = message.get("message_id")
        if (
            not isinstance(shared, dict)
            or flow is None
            or flow.request_id is None
            or owner != flow.owner
            or not self._current(flow)
            or not self._active_picker(flow)
            or not message_id(number)
            or number <= flow.keyboard_id
            or type(shared.get("request_id")) is not int
            or shared["request_id"] != flow.request_id
        ):
            return False

        self.menu.clean_input(owner, reply_id=number)
        chat_id = shared.get("chat_id")
        if not private_chat_id(chat_id):
            self._result(flow, "channel_setup_failed")
        elif self.job is not None:
            self._result(flow, "channel_setup_busy")
        else:
            self._show(flow, "channel_setup_checking", [])
            try:
                self.job = flow, self.submit(
                    self.access.bind, owner, chat_id, language=flow.language
                )
            except RuntimeError:
                self._result(flow, "channel_setup_failed")
        return True

    def tick(self):
        """Run on the private dispatcher. Return a confirmed binding even after navigation."""
        if self.job is None or not self.job[1].done():
            return None
        flow, future = self.job
        self.job = None
        try:
            binding = future.result()
        except (CancelledError, HTTPException, OSError, RuntimeError, ValueError):
            binding = None
        if binding is not None and self.access.binding is not binding:
            return None
        if self._current(flow) and flow.owner not in self.menu.keyboards:
            self._result(
                flow, "channel_setup_saved" if binding else "channel_setup_failed"
            )
        return binding
