"""Check Telegram group requirements before starting host setup."""

import json
import logging
import time
from dataclasses import dataclass, replace
from functools import partial
from http.client import HTTPException
from urllib.error import HTTPError

from app.messaging.telegram_api import button, reply_target, target, telegram_error
from app.messaging.topic_sessions import positive_id
from app.translations import LANGUAGES, translate

GROUP_REQUEST_ID = 51952
GROUP_TYPES = ("group", "supergroup")
ADMIN_STATUSES = ("administrator", "creator")
ABSENT_STATUSES = ("left", "kicked")
PICK_GROUP = "group-join:pick"
RECHECK_GROUP = "group-join:check:"
GROUP_RECHECK = "group-join:recheck"
RECHECK_LANGUAGES = {f"{GROUP_RECHECK}:{code}": code for code in LANGUAGES}
LOOKUP_ERRORS = (OSError, HTTPException, KeyError, TypeError, ValueError)


def join_link(username):
    return f"https://t.me/{username}?startgroup=setup&admin=manage_topics+delete_messages+manage_tags"


def start_reply(message):
    return reply_target(message) if "message_id" in message else target(message)


def group_id(value):
    return type(value) is int and value < 0


def human(sender):
    return positive_id(sender.get("id")) and not sender.get("is_bot")


def absent(member):
    return member["status"] in ABSENT_STATUSES or (
        member["status"] == "restricted" and not member.get("is_member")
    )


@dataclass(frozen=True)
class JoinResult:
    status: str
    missing: tuple = ()
    chat_id: int | None = None
    joined: bool = False


class GroupJoin:
    def __init__(
        self,
        api,
        request,
        username,
        bot_id,
        groups,
        create,
        setup,
        *,
        menu,
        languages,
        access=None,
    ):
        self.api = api
        self.request = request
        self.username = username
        self.bot_id = bot_id
        self.groups = groups
        self.create = create
        self.setup = setup
        self.retry_at = 0
        self.last_shared = 0
        self.menu = menu
        self.languages = languages
        self.access = access

    def active(self, chat_id):
        group = self.groups.get(chat_id)
        return group is not None and group.initialized

    def lookup(self, method, chat_id, **fields):
        return self.request(
            self.api, method, {"chat_id": chat_id, **fields}, timeout=5
        )["result"]

    def get_chat(self, chat_id):
        try:
            return self.lookup("getChat", chat_id), chat_id
        except HTTPError as error:
            if error.code == 403:
                error.close()
                return {}, chat_id
            if error.code != 400:
                raise
            with error:
                details = json.load(error)
            if not isinstance(details, dict):
                raise ValueError("Invalid Telegram error response") from None
            migrated = (details.get("parameters") or {}).get("migrate_to_chat_id")
            if group_id(migrated) and migrated != chat_id:
                return None, migrated
            reason = str(details.get("description", "")).casefold()
            if "chat not found" in reason or "not a member" in reason:
                return {}, chat_id
            raise ValueError("Telegram rejected the group lookup") from None

    def lookup_failed(self, error):
        if isinstance(error, HTTPError):
            with error:
                if error.code == 429:
                    _, delay = telegram_error(error)
                    self.retry_at = max(self.retry_at, time.monotonic() + delay)
        logging.warning("Could not check group requirements (%s)", type(error).__name__)

    def requirements(self, chat, actor):
        chat_id = chat["id"]
        if chat["type"] not in GROUP_TYPES:
            return JoinResult("unmanageable")
        member = self.lookup("getChatMember", chat_id, user_id=self.bot_id)
        missing_bot = absent(member)
        try:
            admin = self.lookup("getChatMember", chat_id, user_id=actor["id"])
        except HTTPError as error:
            if member["status"] in ADMIN_STATUSES or error.code not in (400, 403):
                raise
            error.close()
            if missing_bot:
                return JoinResult("missing", ("group_join_add",))
            # Telegram only guarantees getChatMember for other users when the Bot is an admin.
            admins = self.lookup("getChatAdministrators", chat_id)
            admin = next(
                (entry for entry in admins if entry["user"]["id"] == actor["id"]), {}
            )
        if admin.get("status") not in ADMIN_STATUSES or admin.get("is_anonymous"):
            return JoinResult("unmanageable")
        if missing_bot:
            return JoinResult("missing", ("group_join_add",))
        missing = []
        if not chat.get("is_forum"):
            missing.append("group_join_topics")
        for right in ("manage_topics", "delete_messages"):
            if member["status"] != "creator" and (
                member["status"] != "administrator" or not member.get(f"can_{right}")
            ):
                missing.append(f"group_join_{right}")
        return (
            JoinResult("missing", tuple(missing), joined=True)
            if missing
            else JoinResult("ready", joined=True)
        )

    def note_join(self, result, actor, source):
        if (
            self.access is not None
            and result.joined
            and self.setup.is_owner(actor["id"])
        ):
            self.access.sources.setdefault(result.chat_id, source)
            self.access.close_window("group joined")

    def assess(self, chat_id, actor):
        if not group_id(chat_id) or not human(actor):
            return JoinResult("unmanageable", chat_id=chat_id)
        if time.monotonic() < self.retry_at:
            return JoinResult("retry", chat_id=chat_id)
        try:
            original = chat_id
            chat, chat_id = self.get_chat(original)
            if chat_id != original and self.access is not None:
                self.access.migrated(original, chat_id)
            if chat is None:
                chat = self.lookup("getChat", chat_id)
            if not chat:
                return JoinResult("missing", ("group_join_add",), chat_id)
            chat_id = chat["id"]
            return replace(self.requirements(chat, actor), chat_id=chat_id)
        except LOOKUP_ERRORS as error:
            self.lookup_failed(error)
            return JoinResult("retry", chat_id=chat_id)

    def start(self, result, actor):
        chat_id = result.chat_id
        if result.status in ("ready", "missing") and any(
            start.owner == actor["id"] for start in self.setup.pending(chat_id)
        ):
            return JoinResult("started", chat_id=chat_id)
        if result.status != "ready":
            return result
        if not self.active(chat_id):
            if self.setup.installs_elsewhere(chat_id):
                return JoinResult("busy", chat_id=chat_id)
            group = self.groups.get(chat_id) or self.create(chat_id)
            group.bot_id = self.bot_id
            message = {"chat": {"id": chat_id}, "from": actor, "text": "/start"}
            self.setup.begin(group, message, start_reply(message))
        return JoinResult("started", chat_id=chat_id)

    def group_language(self, group, actor, language):
        if language is None or group.has_saved_language:
            self.setup.prepare_group_language(
                group, actor.get("id") if human(actor) else None
            )
            return group.language
        return language

    def group_result(self, actor, result, *, message_id=None, language=None):
        chat_id = result.chat_id
        group = self.groups.get(chat_id) or self.create(chat_id)
        language = self.group_language(group, actor, language)
        tr = partial(translate, language)
        text = (
            "\n".join(
                [
                    *(tr(key) for key in result.missing),
                    (
                        tr("group_join_continue", link=join_link(self.username))
                        if self.can_show_link()
                        else tr("group_join_again")
                    ),
                ]
            )
            if result.missing
            else tr(f"group_join_{result.status}")
        )
        if result.status in ("retry", "unmanageable"):
            text += "\n" + tr("group_join_group_retry")
        rows = (
            []
            if result.status == "started"
            else [[button(tr("group_join_check"), f"{GROUP_RECHECK}:{language}")]]
        )
        fields = {
            "chat_id": chat_id,
            "text": text,
            "reply_markup": {"inline_keyboard": rows},
        }
        try:
            if message_id is None:
                self.request(self.api, "sendMessage", fields, timeout=5)
            else:
                self.request(
                    self.api,
                    "editMessageText",
                    dict(fields, message_id=message_id),
                    timeout=5,
                )
        except LOOKUP_ERRORS as error:
            self.lookup_failed(error)

    def start_from_group(self, chat_id, actor):
        if self.active(chat_id) or not human(actor):
            return True
        result = self.assess(chat_id, actor)
        self.note_join(result, actor, "link")
        result = self.start(result, actor)
        if result.status == "unmanageable":
            return False
        if result.status in ("missing", "retry", "busy") and not self.setup.pending(
            result.chat_id
        ):
            self.group_result(actor, result)
        return True

    def shared_update(self, message):
        shared, chat = message["chat_shared"], message["chat"]
        chat_id = shared.get("chat_id")
        if self.access is not None and group_id(chat_id):
            self.access.shared(chat_id)
        actor = message.get("from") or {}
        if (
            chat["type"] != "private"
            or not human(actor)
            or message.get("sender_chat")
            or chat["id"] != actor["id"]
            or not self.setup.is_owner(actor["id"])
            or shared.get("request_id") != GROUP_REQUEST_ID
            or message["message_id"] <= self.last_shared
        ):
            return
        self.menu.clean_input(actor["id"], reply_id=message["message_id"])
        self.show_result(chat_id, actor)
        self.last_shared = message["message_id"]

    def private_translator(self, actor):
        return partial(translate, self.languages.for_user(actor))

    def link_button(self, tr):
        return {"text": tr("group_join_link"), "url": join_link(self.username)}

    def buttons(self, tr):
        return [[button(tr("group_join_choose"), PICK_GROUP)]]

    def can_show_link(self):
        return self.access is None or self.access.can_show_link()

    def private_callback(self, actor, query):
        data = query.get("data", "")
        if data != PICK_GROUP and not data.startswith(RECHECK_GROUP):
            return False
        user_id = actor["id"]
        if not self.setup.is_owner(user_id):
            return True
        try:
            self.request(
                self.api,
                "answerCallbackQuery",
                {"callback_query_id": query["id"]},
                timeout=5,
            )
        except (OSError, HTTPException) as error:
            if isinstance(error, HTTPError):
                error.close()
        message_id = query["message"]["message_id"]
        if data == PICK_GROUP:
            if not self.menu.accepts_callback(user_id, message_id):
                return True
            tr = self.private_translator(actor)
            if self.access is not None and (error := self.access.open_for_group()):
                key, values = error
                self.menu.show(
                    user_id,
                    tr(f"group_access_{key}", **values),
                    {
                        "inline_keyboard": [
                            *self.buttons(tr),
                            [button(tr("back"), "force:groups")],
                        ]
                    },
                    message_id=message_id,
                    replace_old=True,
                )
                return True
            rights = {
                "is_anonymous": False,
                "can_manage_chat": True,
                "can_change_info": False,
                "can_manage_video_chats": False,
                "can_restrict_members": False,
                "can_invite_users": False,
                "can_promote_members": False,
                "can_post_stories": False,
                "can_edit_stories": False,
                "can_delete_stories": False,
                "can_manage_topics": True,
                "can_delete_messages": True,
                "can_pin_messages": False,
                "can_post_messages": False,
                "can_edit_messages": False,
                "can_manage_direct_messages": False,
                "can_send_welcome_messages": False,
            }
            # Telegram grants can_manage_tags even when omitted. Requiring it can
            # hide groups where the user doesn't have that permission.
            request_chat = {
                "request_id": GROUP_REQUEST_ID,
                "chat_is_channel": False,
                "chat_is_forum": True,
                "bot_administrator_rights": rights,
                "user_administrator_rights": dict(
                    rights, can_invite_users=True, can_promote_members=True
                ),
            }
            self.menu.show_keyboard(
                user_id,
                tr("group_join_picker", link=join_link(self.username)),
                {
                    "keyboard": [
                        [
                            {
                                "text": tr("group_join_choose"),
                                "request_chat": request_chat,
                            }
                        ]
                    ],
                    "one_time_keyboard": True,
                    "resize_keyboard": True,
                },
                tr("group_join_keyboard_closed"),
            )
            if self.access is not None:
                self.menu.show(
                    user_id,
                    tr("group_join_again"),
                    {
                        "inline_keyboard": [
                            *self.buttons(tr),
                            [button(tr("back"), "force:groups")],
                        ]
                    },
                    message_id=message_id,
                    replace_old=True,
                )
        else:
            value = data.removeprefix(RECHECK_GROUP)
            if (
                not value.startswith("-")
                or not value[1:].isascii()
                or not value[1:].isdecimal()
            ):
                return True
            chat_id = int(value)
            if group_id(chat_id):
                self.menu.clean_input(user_id)
                self.show_result(chat_id, actor, message_id=message_id)
        return True

    def result_view(self, result, actor):
        tr = self.private_translator(actor)
        rows = []
        text = (
            "\n".join(
                tr("group_join_add_selected" if key == "group_join_add" else key)
                for key in result.missing
            )
            if result.missing
            else tr(f"group_join_{result.status}")
        )
        if self.can_show_link() and (result.missing or result.status == "unmanageable"):
            rows.append([self.link_button(tr)])
        if result.status in ("missing", "retry", "busy"):
            rows.append(
                [button(tr("group_join_check"), f"{RECHECK_GROUP}{result.chat_id}")]
            )
        rows.append(
            [
                button(tr("group_join_choose"), PICK_GROUP),
                button(tr("back"), "force:groups"),
            ]
        )
        return {"text": text, "reply_markup": {"inline_keyboard": rows}}

    def show_result(self, chat_id, actor, *, message_id=None):
        user_id = actor["id"]
        menu_id = (
            message_id if message_id is not None else self.menu.current.get(user_id)
        )

        result = self.assess(chat_id, actor)
        self.note_join(result, actor, "button")
        result = self.start(result, actor)
        self.menu.show(
            user_id,
            **self.result_view(result, actor),
            message_id=menu_id,
            replace_old=True,
        )

    def handle_update(self, update):
        if query := update.get("callback_query"):
            message = query.get("message") or {}
            chat = message.get("chat") or {}
            data = query.get("data")
            language = RECHECK_LANGUAGES.get(data)
            if chat.get("type") not in GROUP_TYPES or (
                data != GROUP_RECHECK and language is None
            ):
                return False
            actor = query.get("from") or {}
            chat_id = chat["id"]
            cooldown = time.monotonic() < self.retry_at
            result = self.assess(chat_id, actor)
            fields = {"callback_query_id": query["id"]}
            if result.chat_id != chat_id:
                feedback = "group_join_migrated"
                fields["show_alert"] = True
            elif result.status == "unmanageable" or (
                cooldown and result.status == "retry"
            ):
                feedback = f"group_join_{result.status}"
            else:
                feedback = None
                self.note_join(result, actor, "link")
                result = self.start(result, actor)
            if feedback:
                group = self.groups.get(result.chat_id) or self.create(result.chat_id)
                fields["text"] = translate(
                    self.group_language(group, actor, language), feedback
                )
            try:
                self.request(self.api, "answerCallbackQuery", fields, timeout=5)
            except LOOKUP_ERRORS as error:
                self.lookup_failed(error)
            if not feedback:
                self.group_result(
                    actor, result, message_id=message["message_id"], language=language
                )
            return True
        message = update.get("message")
        if message and "chat_shared" in message:
            self.shared_update(message)
            return True
        if not message or message["chat"]["type"] not in GROUP_TYPES:
            return False
        actor = message.get("from") or {}
        if (
            self.access is not None
            and not message.get("sender_chat")
            and human(actor)
            and self.setup.is_owner(actor["id"])
            and any(
                member.get("id") == self.bot_id
                for member in message.get("new_chat_members", ())
            )
        ):
            self.access.close_window("group joined")
        parts = message.get("text", "").split(maxsplit=1)
        if not self.is_setup_link(parts):
            return False
        if message.get("sender_chat") is not None:
            return False
        return self.start_from_group(message["chat"]["id"], actor)

    def is_setup_link(self, parts):
        return (
            len(parts) == 2
            and parts[1].strip() == "setup"
            and parts[0].casefold() in ("/start", f"/start@{self.username.casefold()}")
        )
