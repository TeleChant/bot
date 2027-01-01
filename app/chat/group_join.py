"""Check Telegram group requirements before starting host setup."""

import json
import logging
import stat
import time
from dataclasses import dataclass, replace
from functools import partial
from http.client import HTTPException
from urllib.error import HTTPError

from app.messaging.errors import RequestNotSent
from app.messaging.telegram_api import button, reply_target, target, telegram_error
from app.messaging.topic_sessions import positive_id
from app.storage.files import write_json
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
JOIN_NOTICE_WINDOW = 30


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


def membership_presence(member, bot_id):
    if isinstance(member, dict):
        user = member.get("user")
        if not isinstance(user, dict):
            return None
        user_id = user.get("id")
        if not positive_id(user_id) or user_id != bot_id:
            return None
        status = member.get("status")
        if status in ABSENT_STATUSES:
            return False
        if status in (*ADMIN_STATUSES, "member"):
            return True
        if status == "restricted" and type(member.get("is_member")) is bool:
            return member["is_member"]
    return None


class MembershipReceipts:
    """Remember confirmed notices until Telegram acknowledges their updates."""

    def __init__(self, path):
        self.path = path
        self.notices = set()
        self.seen = set()
        if path is not None:
            try:
                if stat.S_ISREG(path.lstat().st_mode):
                    items = json.loads(path.read_bytes())
                    if isinstance(items, list):
                        self.notices = {item for item in items if positive_id(item)}
            except FileNotFoundError:
                pass
            except (OSError, ValueError, RecursionError) as error:
                self.log_error(error)

    @staticmethod
    def log_error(error):
        logging.warning(
            "Could not store group join receipts (%s)", type(error).__name__
        )

    def save(self):
        if self.path is not None:
            try:
                write_json(self.path, sorted(self.notices))
            except OSError as error:
                self.log_error(error)

    def confirm_notice(self, update_id):
        self.notices.add(update_id)
        self.save()

    def acknowledge(self, offset):
        if not offset:
            return
        self.seen = {item for item in self.seen if item >= offset}
        remaining = {item for item in self.notices if item >= offset}
        if remaining != self.notices:
            self.notices = remaining
            self.save()


@dataclass(frozen=True)
class JoinResult:
    status: str
    missing: tuple = ()
    chat_id: int | None = None
    joined: bool = False
    retry_at: float = 0


@dataclass(frozen=True)
class JoinNotice:
    signature: tuple
    source: str
    confirmed: bool
    date: int | None
    received_at: float

    def overlaps(self, date, received_at):
        if positive_id(self.date) and positive_id(date):
            return abs(self.date - date) <= JOIN_NOTICE_WINDOW
        return received_at - self.received_at <= JOIN_NOTICE_WINDOW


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
        membership_file=None,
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
        self.membership = MembershipReceipts(membership_file)
        self.live_joins = set()
        self.join_notices = {}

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
        retry_at = 0
        if isinstance(error, HTTPError):
            with error:
                if error.code == 429:
                    _, delay = telegram_error(error)
                    self.retry_at = max(self.retry_at, time.monotonic() + delay)
                    retry_at = self.retry_at
        logging.warning("Could not check group requirements (%s)", type(error).__name__)
        return retry_at

    def requirements(self, chat, actor, *, require_membership=False):
        chat_id = chat["id"]
        if chat["type"] not in GROUP_TYPES:
            return JoinResult("unmanageable")
        member = self.lookup("getChatMember", chat_id, user_id=self.bot_id)
        missing_bot = absent(member)
        if missing_bot and require_membership:
            return JoinResult("missing", ("group_join_add",))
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
        return self.bot_requirements(chat, member)

    @staticmethod
    def bot_requirements(chat, member):
        if absent(member):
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

    def check_explicit_start(self, group, message, *, authorized):
        # The dispatcher's authorization applies to the original group only.
        chat_id = message["chat"]["id"]
        result = JoinResult("retry", chat_id=chat_id)
        if authorized and time.monotonic() >= self.retry_at:
            try:
                chat, current_id = self.get_chat(chat_id)
                if current_id == chat_id and chat is not None:
                    if not chat:
                        result = JoinResult("missing", ("group_join_add",), chat_id)
                    elif chat["id"] == chat_id and chat["type"] in GROUP_TYPES:
                        member = self.lookup(
                            "getChatMember", chat_id, user_id=self.bot_id
                        )
                        result = replace(
                            self.bot_requirements(chat, member), chat_id=chat_id
                        )
            except LOOKUP_ERRORS as error:
                self.lookup_failed(error)
        if result.status == "ready":
            return True
        self.group_result(message.get("from") or {}, result, manual=True, group=group)
        return False

    def note_join(self, result, actor, source):
        if (
            self.access is not None
            and result.joined
            and self.setup.is_owner(actor["id"])
        ):
            self.access.sources.setdefault(result.chat_id, source)
            self.access.close_window("group joined")

    def assess(self, chat_id, actor, *, require_membership=False):
        if not group_id(chat_id) or not human(actor):
            return JoinResult("unmanageable", chat_id=chat_id)
        if time.monotonic() < self.retry_at:
            return JoinResult("retry", chat_id=chat_id, retry_at=self.retry_at)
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
            return replace(
                self.requirements(chat, actor, require_membership=require_membership),
                chat_id=chat_id,
            )
        except LOOKUP_ERRORS as error:
            retry_at = self.lookup_failed(error)
            return JoinResult("retry", chat_id=chat_id, retry_at=retry_at)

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
                return replace(result, status="busy")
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

    def group_result(
        self, actor, result, *, message_id=None, language=None, manual=False, group=None
    ):
        chat_id = result.chat_id
        group = group or self.groups.get(chat_id) or self.create(chat_id)
        language = self.group_language(group, actor, language)
        tr = partial(translate, language)
        status = "group_busy" if result.status == "busy" else result.status
        text = (
            "\n".join(tr(key) for key in result.missing)
            if result.missing
            else tr(f"group_join_{status}")
        )
        if result.missing and not manual and self.can_show_link():
            text += "\n" + tr("group_join_continue", link=join_link(self.username))
        elif (
            result.missing
            or manual
            or result.status in ("busy", "retry", "unmanageable")
        ):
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
                try:
                    self.request(self.api, "sendMessage", fields, timeout=5)
                except RequestNotSent:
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
            return False
        return True

    def join_notice(self, update_id, actor, result, source, date, received_at):
        # An explicit link still checks current requirements before reusing a notice.
        signature = (result.status, result.missing, result.retry_at)
        previous = self.join_notices.pop(result.chat_id, None)
        if (
            previous
            and previous.signature == signature
            and previous.source != source
            and previous.overlaps(date, received_at)
        ):
            confirmed = previous.confirmed
        else:
            confirmed = self.group_result(actor, result, manual=source == "manual")
            if result.joined or result.status == "retry" or source == "manual":
                # Unconfirmed outcomes only suppress the opposite entry in this process.
                self.join_notices[result.chat_id] = JoinNotice(
                    signature, source, confirmed, date, received_at
                )
        if confirmed and positive_id(update_id):
            self.membership.confirm_notice(update_id)

    def start_from_group(self, update_id, chat_id, actor, date):
        received_at = time.monotonic()
        if (
            self.active(chat_id)
            or not human(actor)
            or (positive_id(update_id) and update_id in self.membership.notices)
        ):
            return True
        result = self.assess(chat_id, actor)
        self.note_join(result, actor, "link")
        result = self.start(result, actor)
        if result.status == "started":
            self.join_notices.pop(result.chat_id, None)
        if result.status == "unmanageable":
            return False
        if result.status in ("missing", "retry", "busy") and not self.setup.pending(
            result.chat_id
        ):
            self.join_notice(update_id, actor, result, "link", date, received_at)
        return True

    def handle_membership(self, update_id, change):
        received_at = time.monotonic()
        if not positive_id(update_id) or not isinstance(change, dict):
            return
        chat = change.get("chat")
        if not isinstance(chat, dict) or chat.get("type") not in GROUP_TYPES:
            return
        chat_id = chat.get("id")
        if not group_id(chat_id) or update_id in self.membership.seen:
            return
        before = membership_presence(change.get("old_chat_member"), self.bot_id)
        after = membership_presence(change.get("new_chat_member"), self.bot_id)
        if before is None or after is None or before == after:
            return
        actor = change.get("from")
        if not isinstance(actor, dict) or not positive_id(actor.get("id")):
            return
        self.membership.seen.add(update_id)
        if not after:
            self.live_joins.discard(chat_id)
            self.join_notices.pop(chat_id, None)
            return
        if chat_id in self.live_joins:
            return
        self.live_joins.add(chat_id)
        if (
            update_id in self.membership.notices
            or not human(actor)
            or self.active(chat_id)
            or self.setup.pending(chat_id)
        ):
            return
        result = self.assess(chat_id, actor, require_membership=True)
        if (
            (not result.joined and result.status != "retry")
            or self.active(result.chat_id)
            or self.setup.pending(result.chat_id)
        ):
            return
        self.note_join(result, actor, "manual")
        result = self.start(result, actor)
        if result.status in ("missing", "busy", "retry"):
            self.join_notice(
                update_id, actor, result, "manual", change.get("date"), received_at
            )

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
        if "my_chat_member" in update:
            self.handle_membership(update.get("update_id"), update["my_chat_member"])
            return True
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
                if self.group_result(
                    actor, result, message_id=message["message_id"], language=language
                ):
                    self.join_notices.pop(result.chat_id, None)
            return True
        message = update.get("message")
        if message and "chat_shared" in message:
            self.shared_update(message)
            return True
        if not message or message["chat"]["type"] not in GROUP_TYPES:
            return False
        actor = message.get("from") or {}
        # Whoever added it: the choice of the owner was used, or somebody else came first.
        if self.access is not None and any(
            member.get("id") == self.bot_id
            for member in message.get("new_chat_members", ())
        ):
            self.access.close_window("group joined")
        parts = message.get("text", "").split(maxsplit=1)
        if not self.is_setup_link(parts):
            return False
        if message.get("sender_chat") is not None:
            return False
        return self.start_from_group(
            update.get("update_id"), message["chat"]["id"], actor, message.get("date")
        )

    def is_setup_link(self, parts):
        return (
            len(parts) == 2
            and parts[1].strip() == "setup"
            and parts[0].casefold() in ("/start", f"/start@{self.username.casefold()}")
        )
