"""Check Telegram group requirements before starting host setup."""

import json
import logging
import stat
import time
from dataclasses import dataclass, replace
from enum import Enum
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
MAX_JOIN_PAIRS = 128
PAIR_REQUIREMENTS = (
    "group_join_add",
    "group_join_topics",
    "group_join_manage_topics",
    "group_join_delete_messages",
)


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


class NoticeDelivery(Enum):
    DELIVERED = "delivered"
    NOT_SENT = "not_sent"
    UNKNOWN = "unknown"


class MembershipReceipts:
    """Keep exact receipts, replay intents and bounded pairing decisions."""

    def __init__(self, path):
        self.path = path
        self.notices = set()
        self.seen = set()
        self.pairs = {}
        self.pending = {}
        if path is not None:
            try:
                if stat.S_ISREG(path.lstat().st_mode):
                    items = json.loads(path.read_bytes())
                    if isinstance(items, dict):
                        pairs = items.get("pairs")
                        if isinstance(pairs, list):
                            for record in pairs[-MAX_JOIN_PAIRS:]:
                                if pair := JoinNotice.from_record(record, pair=True):
                                    self.remember_pair(record["chat_id"], pair)
                        intents = items.get("intents")
                        if isinstance(intents, list):
                            for record in intents:
                                if intent := NoticeIntent.from_record(record):
                                    for update_id in intent.updates:
                                        self.pending[update_id] = intent
                        items = items.get("notices")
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
            data = {
                "notices": sorted(self.notices),
                "pairs": [
                    dict(
                        notice.record(chat_id),
                        outcome=notice.outcome.value,
                        partner_id=notice.partner_id,
                    )
                    for (chat_id, _), notice in self.pairs.items()
                    if notice.persistable
                ],
            }
            if self.pending:
                data["intents"] = [
                    intent.record() for intent in dict.fromkeys(self.pending.values())
                ]
            try:
                write_json(self.path, data)
            except OSError as error:
                self.log_error(error)

    def finish_intent(self, intent):
        for update_id in intent.updates:
            self.pending.pop(update_id, None)
        self.notices.update(intent.updates)
        self.save()

    def remember_pair(self, chat_id, notice):
        key = (chat_id, notice.partner_id)
        self.pairs.pop(key, None)
        self.pairs[key] = notice
        if len(self.pairs) > MAX_JOIN_PAIRS:
            del self.pairs[next(iter(self.pairs))]

    def acknowledge(self, offset):
        if not offset:
            return
        self.seen = {item for item in self.seen if item >= offset}
        # A partner can arrive in a later poll, after the exact receipt is pruned.
        remaining = {item for item in self.notices if item >= offset}
        expired = [item for item in self.pending if item < offset]
        for item in expired:
            self.pending.pop(item).updates.discard(item)
        consumed = [key for key in self.pairs if key[1] is not None and key[1] < offset]
        for key in consumed:
            del self.pairs[key]
        if expired or consumed or remaining != self.notices:
            self.notices = remaining
            self.save()


@dataclass(frozen=True)
class JoinResult:
    status: str
    missing: tuple = ()
    chat_id: int | None = None
    joined: bool = False


@dataclass(frozen=True)
class JoinNotice:
    signature: tuple
    source: str
    date: int | None
    received_at: float | None
    actor_id: int
    update_id: int | None
    outcome: NoticeDelivery = NoticeDelivery.UNKNOWN
    partner_id: int | None = None

    @property
    def persistable(self):
        return (
            positive_id(self.date)
            and positive_id(self.actor_id)
            and positive_id(self.update_id)
            and "group_join_add" not in self.signature[1]
        )

    def overlaps(self, date, received_at):
        if positive_id(self.date) and positive_id(date):
            return abs(self.date - date) <= JOIN_NOTICE_WINDOW
        return (
            self.received_at is not None
            and received_at - self.received_at <= JOIN_NOTICE_WINDOW
        )

    def record(self, chat_id):
        status, missing = self.signature
        return {
            "chat_id": chat_id,
            "source": self.source,
            "date": self.date,
            "actor_id": self.actor_id,
            "signature": [status, missing],
            "update_id": self.update_id,
        }

    @classmethod
    def from_record(cls, record, *, pair=False):
        if not isinstance(record, dict) or not group_id(record.get("chat_id")):
            return None
        source, date = record.get("source"), record.get("date")
        signature = record.get("signature")
        update_id = record.get("update_id")
        if (
            source not in ("manual", "link")
            or not positive_id(update_id)
            or not isinstance(signature, list)
            or len(signature) != 2
        ):
            return None
        status, missing = signature
        if (
            status not in ("missing", "busy", "retry")
            or not isinstance(missing, list)
            or any(key not in PAIR_REQUIREMENTS for key in missing)
            or bool(missing) != (status == "missing")
        ):
            return None
        try:
            outcome = (
                NoticeDelivery(record.get("outcome", NoticeDelivery.UNKNOWN.value))
                if pair
                else NoticeDelivery.UNKNOWN
            )
        except ValueError:
            return None
        notice = cls(
            (status, tuple(missing)),
            source,
            date if positive_id(date) else None,
            None,
            record.get("actor_id"),
            update_id,
            outcome,
            record.get("partner_id") if pair else None,
        )
        if pair and (
            not notice.persistable
            or (notice.partner_id is not None and not positive_id(notice.partner_id))
        ):
            return None
        return notice


@dataclass(eq=False)
class NoticeIntent:
    chat_id: int
    notice: JoinNotice
    updates: set
    paired: bool = False

    def record(self):
        return dict(
            self.notice.record(self.chat_id),
            updates=sorted(self.updates),
            paired=self.paired,
        )

    @classmethod
    def from_record(cls, record):
        notice = JoinNotice.from_record(record)
        if notice is None or not isinstance(updates := record.get("updates"), list):
            return None
        updates = {item for item in updates if positive_id(item)}
        if 1 <= len(updates) <= 2:
            return cls(
                record["chat_id"],
                notice,
                updates,
                record.get("paired") is True or len(updates) == 2,
            )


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

    def requirements(
        self, chat, actor, *, require_membership=False, actor_verified=False
    ):
        chat_id = chat["id"]
        if chat["type"] not in GROUP_TYPES:
            return JoinResult("unmanageable")
        member = self.lookup("getChatMember", chat_id, user_id=self.bot_id)
        if actor_verified:
            return self.bot_requirements(chat, member)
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

    def assess_explicit_start(self, message, *, actor_verified=False):
        chat_id = message["chat"]["id"]
        sender_chat = message.get("sender_chat")
        if sender_chat is not None and sender_chat.get("id") != chat_id:
            return JoinResult("unmanageable", chat_id=chat_id)
        return self.assess(
            chat_id,
            message.get("from") or {},
            same_group=True,
            actor_verified=actor_verified or sender_chat is not None,
        )

    def note_join(self, result, actor, source):
        if (
            self.access is not None
            and result.joined
            and self.setup.is_owner(actor["id"])
        ):
            self.access.sources.setdefault(result.chat_id, source)
            self.access.close_window("group joined")

    def assess(
        self,
        chat_id,
        actor,
        *,
        require_membership=False,
        same_group=False,
        actor_verified=False,
    ):
        if not group_id(chat_id) or (not actor_verified and not human(actor)):
            return JoinResult("unmanageable", chat_id=chat_id)
        if time.monotonic() < self.retry_at:
            return JoinResult("retry", chat_id=chat_id)
        try:
            original = chat_id
            chat, chat_id = self.get_chat(original)
            if same_group and (
                chat_id != original or (chat and chat["id"] != original)
            ):
                return JoinResult("retry", chat_id=original)
            if chat_id != original and self.access is not None:
                self.access.migrated(original, chat_id)
            if chat is None:
                chat = self.lookup("getChat", chat_id)
            if not chat:
                return JoinResult("missing", ("group_join_add",), chat_id)
            chat_id = chat["id"]
            return replace(
                self.requirements(
                    chat,
                    actor,
                    require_membership=require_membership,
                    actor_verified=actor_verified,
                ),
                chat_id=chat_id,
            )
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
        except RequestNotSent as error:
            self.lookup_failed(error)
            return NoticeDelivery.NOT_SENT
        except LOOKUP_ERRORS as error:
            self.lookup_failed(error)
            return NoticeDelivery.UNKNOWN
        return NoticeDelivery.DELIVERED

    def send_intent(self, intent, actor, *, replay=False):
        notice = intent.notice
        status, missing = notice.signature
        partner_id = next(
            (item for item in intent.updates if item != notice.update_id), None
        )
        key = (intent.chat_id, partner_id)
        pair = self.membership.pairs.get(key)
        if pair is not None and pair.update_id != notice.update_id:
            pair = None
        if replay and pair is not None and pair.outcome is NoticeDelivery.NOT_SENT:
            self.membership.pairs[key] = replace(pair, outcome=NoticeDelivery.UNKNOWN)
            self.membership.save()
        outcome = self.group_result(
            actor,
            JoinResult(status, missing, intent.chat_id),
            manual=notice.source == "manual",
        )
        if pair is not None:
            if (
                replay
                and pair.outcome is NoticeDelivery.UNKNOWN
                and outcome is NoticeDelivery.NOT_SENT
            ):
                outcome = NoticeDelivery.UNKNOWN
            if pair.partner_id is not None and outcome is NoticeDelivery.DELIVERED:
                del self.membership.pairs[key]
            else:
                self.membership.pairs[key] = replace(pair, outcome=outcome)
        if outcome is NoticeDelivery.DELIVERED:
            self.membership.finish_intent(intent)
        else:
            self.membership.save()

    def replay_intent(self, update_id, actor):
        intent = self.membership.pending.get(update_id)
        if intent is None:
            return False
        self.membership.seen.update(intent.updates)
        if not self.active(intent.chat_id):
            self.send_intent(intent, actor, replay=True)
        return True

    def use_pair(self, update_id, chat_id, notice):
        self.membership.pairs.pop((chat_id, None))
        if positive_id(update_id):
            self.membership.seen.add(update_id)
            if notice.outcome is NoticeDelivery.DELIVERED:
                self.membership.notices.add(update_id)
            else:
                # Keep the suppressed ID until ACK. Only an outstanding original
                # intent can make it eligible for replay.
                if (
                    intent := self.membership.pending.get(notice.update_id)
                ) is not None:
                    intent.paired = True
                    intent.updates.add(update_id)
                    self.membership.pending[update_id] = intent
                self.membership.remember_pair(
                    chat_id, replace(notice, partner_id=update_id)
                )
        self.membership.save()

    def pair_same_event(self, update_id, chat_id, source, date, actor, *, ready=False):
        # A membership update can arrive after its setup link with an earlier date.
        previous = self.membership.pairs.get((chat_id, None))
        if (
            positive_id(update_id)
            and positive_id(date)
            and previous is not None
            and previous.source != source
            and positive_id(previous.date)
            and (
                previous.date == date
                or (
                    source == "manual"
                    and 0 < previous.date - date <= JOIN_NOTICE_WINDOW
                )
            )
            and previous.actor_id == actor["id"]
            and (
                ready
                or previous.outcome is not NoticeDelivery.DELIVERED
                or previous.signature[0] == "retry"
            )
        ):
            self.use_pair(update_id, chat_id, previous)
            return True
        return False

    def join_notice(self, update_id, actor, result, source, date, received_at):
        exact_update = positive_id(update_id)
        if exact_update:
            self.membership.seen.add(update_id)
        signature = (result.status, result.missing)
        chat_id = result.chat_id
        key = (chat_id, None)
        previous = self.membership.pairs.get(key)
        if (
            previous is not None
            and previous.signature == signature
            and previous.source != source
            and previous.actor_id == actor["id"]
            and previous.overlaps(date, received_at)
        ):
            self.use_pair(update_id, chat_id, previous)
            return

        self.membership.pairs.pop(key, None)
        notice = JoinNotice(
            signature, source, date, received_at, actor["id"], update_id
        )
        eligible = result.joined or result.status == "retry" or source == "manual"
        if eligible:
            self.membership.remember_pair(chat_id, notice)
        if exact_update:
            intent = NoticeIntent(chat_id, notice, {update_id})
            self.membership.pending[update_id] = intent
            self.membership.save()
            self.send_intent(intent, actor)
        else:
            outcome = self.group_result(actor, result, manual=source == "manual")
            if eligible:
                self.membership.pairs[key] = replace(notice, outcome=outcome)
            self.membership.save()

    def clear_notice(self, chat_id):
        if self.membership.pairs.pop((chat_id, None), None) is not None:
            self.membership.save()

    def start_from_group(self, update_id, chat_id, actor, date):
        received_at = time.monotonic()
        if (
            self.active(chat_id)
            or not human(actor)
            or (
                positive_id(update_id)
                and (
                    update_id in self.membership.seen
                    or update_id in self.membership.notices
                )
            )
        ):
            return True
        if positive_id(update_id) and (
            self.replay_intent(update_id, actor)
            or (chat_id, update_id) in self.membership.pairs
        ):
            return True
        if self.pair_same_event(update_id, chat_id, "link", date, actor):
            return True
        result = self.assess(chat_id, actor)
        if result.chat_id != chat_id:
            date = None
        self.note_join(result, actor, "link")
        if result.status == "ready" and self.pair_same_event(
            update_id, result.chat_id, "link", date, actor, ready=True
        ):
            return True
        result = self.start(result, actor)
        if result.status == "started":
            self.clear_notice(result.chat_id)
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
            self.clear_notice(chat_id)
            return
        if self.active(chat_id):
            return
        if human(actor) and self.replay_intent(update_id, actor):
            self.live_joins.add(chat_id)
            return
        if chat_id in self.live_joins:
            return
        self.live_joins.add(chat_id)
        if (
            update_id in self.membership.notices
            or (chat_id, update_id) in self.membership.pairs
            or not human(actor)
            or self.setup.pending(chat_id)
        ):
            return
        if self.pair_same_event(
            update_id, chat_id, "manual", change.get("date"), actor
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
        date = change.get("date") if result.chat_id == chat_id else None
        if result.status == "ready" and self.pair_same_event(
            update_id, result.chat_id, "manual", date, actor, ready=True
        ):
            return
        result = self.start(result, actor)
        if result.status == "started":
            self.clear_notice(result.chat_id)
        elif result.status in ("missing", "busy", "retry"):
            self.join_notice(update_id, actor, result, "manual", date, received_at)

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
                if (
                    self.group_result(
                        actor,
                        result,
                        message_id=message["message_id"],
                        language=language,
                    )
                    is NoticeDelivery.DELIVERED
                ):
                    self.clear_notice(result.chat_id)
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
