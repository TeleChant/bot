"""Authorize the private Jobs Channel and decide applications on a background worker."""

import json
import re
import stat
from concurrent.futures import CancelledError
from dataclasses import dataclass
from http.client import HTTPException
from threading import Lock
from time import time
from urllib.error import HTTPError

from app.chat.jobs_channel import ChannelDestination
from app.chat.jobs_topic import UNKNOWN_BINDING
from app.messaging.telegram_api import telegram_error
from app.storage.files import write_json
from app.translations import DEFAULT_LANGUAGE

INVITE_URL = re.compile(r"https://t[.]me/(?:[+]|joinchat/)[A-Za-z0-9_-]+")
CHANNEL_RIGHTS = (
    "can_post_messages",
    "can_edit_messages",
    "can_delete_messages",
    "can_invite_users",
)
ADMINS = ("creator", "administrator")
FAILURES = (OSError, HTTPException, ValueError, TypeError, KeyError, CancelledError)


def user_id(value):
    return type(value) is int and 0 < value < 2**52


def same_id(value, expected):
    return type(value) is int and value == expected


def exact_user(user, expected, *, bot):
    return (
        isinstance(user, dict)
        and same_id(user.get("id"), expected)
        and user.get("is_bot") is bot
    )


def confirmed_link(link, bot_id):
    if (
        isinstance(link, dict)
        and exact_user(link.get("creator"), bot_id, bot=True)
        and link.get("creates_join_request") is True
        and link.get("is_primary") is False
        and link.get("is_revoked") is False
        and link.get("expire_date") is None
        and link.get("member_limit") is None
        and isinstance(url := link.get("invite_link"), str)
        and INVITE_URL.fullmatch(url)
    ):
        return url


@dataclass(frozen=True)
class ChannelBinding:
    destination: ChannelDestination
    invite_link: str


class ChannelAccess:
    """One service per Bot. Run initialization, bind and decide on background workers."""

    def __init__(self, data, bot_id, request, is_owner):
        if not user_id(bot_id):
            raise ValueError("Invalid Bot ID")
        self.bot_id = bot_id
        self.request = request
        self.is_owner = is_owner
        self.record = data / f"channel-binding.{bot_id}.local.json"
        self.binding_change = Lock()
        self.selection = Lock()
        self._binding = self.load()

    @property
    def binding(self):
        """Return the immutable confirmed binding without waiting for Telegram."""
        state = self._binding
        return None if state is UNKNOWN_BINDING else state

    @property
    def binding_state(self):
        """Return the local record state without conflating read failure with absence."""
        return self._binding

    def retry_binding(self):
        # A reload cannot overwrite a selection that commits while the read is pending.
        if not self.selection.acquire(blocking=False):
            return False
        try:
            if self._binding is UNKNOWN_BINDING:
                self._binding = self.load()
                return self._binding is not UNKNOWN_BINDING
            return False
        finally:
            self.selection.release()

    def load(self):
        try:
            mode = self.record.lstat().st_mode
        except FileNotFoundError:
            return None
        except OSError:
            return UNKNOWN_BINDING
        try:
            if not stat.S_ISREG(mode):
                return UNKNOWN_BINDING
            record = json.loads(self.record.read_text(encoding="utf-8"))
            if (
                not isinstance(record, dict)
                or set(record) != {"bot_id", "chat_id", "language", "invite_link"}
                or not same_id(record["bot_id"], self.bot_id)
                or not isinstance(record["invite_link"], str)
                or not INVITE_URL.fullmatch(record["invite_link"])
            ):
                return UNKNOWN_BINDING
            destination = ChannelDestination(
                record["chat_id"], bot_id=self.bot_id, language=record["language"]
            )
            return ChannelBinding(destination, record["invite_link"])
        except (*FAILURES, RecursionError):
            return UNKNOWN_BINDING

    def call(self, method, **fields):
        try:
            return self.request(method, fields, timeout=5, background=True)["result"]
        except HTTPError as error:
            error.close()
            raise OSError("Telegram rejected the channel access request") from None

    def chat(self, chat_id, kinds):
        chat = self.call("getChat", chat_id=chat_id)
        if (
            not isinstance(chat, dict)
            or not same_id(chat.get("id"), chat_id)
            or chat.get("type") not in kinds
        ):
            return None
        return chat

    def member(self, chat_id, member_id, *, bot):
        member = self.call("getChatMember", chat_id=chat_id, user_id=member_id)
        if isinstance(member, dict) and exact_user(
            member.get("user"), member_id, bot=bot
        ):
            return member
        return {}

    def _channel_ready(self, chat_id):
        if not exact_user(self.call("getMe"), self.bot_id, bot=True):
            return False
        chat = self.chat(chat_id, ("channel",))
        if chat is None or chat.get("username") not in (None, ""):
            return False
        if chat.get("active_usernames", []) != []:
            return False
        member = self.member(chat_id, self.bot_id, bot=True)
        return member.get("status") == "administrator" and all(
            member.get(right) is True for right in CHANNEL_RIGHTS
        )

    def verify_destination(self, destination):
        """Check the exact current binding and its live Channel access without writes."""
        binding = self.binding
        if binding is None or binding.destination is not destination:
            return False
        try:
            return self._channel_ready(destination.chat_id) and self.binding is binding
        except FAILURES:
            return False

    def check_invitation(self, binding):
        try:
            result = self.request(
                "editChatInviteLink",
                {
                    "chat_id": binding.destination.chat_id,
                    "invite_link": binding.invite_link,
                    "creates_join_request": True,
                },
                timeout=5,
                background=True,
            )["result"]
        except HTTPError as error:
            with error:
                reason, _ = telegram_error(error)
            reason = reason or str(error.reason).casefold()
            if error.code == 400 and reason.removeprefix("bad request: ") in (
                "invite_hash_expired",
                "invite_hash_invalid",
                "invite link is invalid",
                "invite link is expired",
                "invite link expired",
                "invite link has expired",
                "invite link was revoked",
                "invite link is revoked",
                "invite link revoked",
            ):
                return False
            return None
        if (
            isinstance(result, dict)
            and confirmed_link(
                {**result, "is_revoked": False, "expire_date": None}, self.bot_id
            )
            == binding.invite_link
            and (
                result.get("is_revoked") is True
                or type(expires := result.get("expire_date")) is int
                and 0 < expires <= time()
            )
        ):
            return False
        return (
            True if confirmed_link(result, self.bot_id) == binding.invite_link else None
        )

    def verify_retirement(self, destination):
        try:
            binding = self.binding
            chat = destination.chat_id
            if (
                destination.bot_id != self.bot_id
                or binding is None
                or binding.destination.chat_id == chat
                or not exact_user(self.call("getMe"), self.bot_id, bot=True)
                or self.chat(chat, ("channel",)) is None
            ):
                return False
            member = self.member(chat, self.bot_id, bot=True)
            return (
                self.binding is binding
                and member.get("status") == "administrator"
                and (
                    member.get("can_delete_messages") is True
                    or member.get("can_edit_messages") is True
                )
            )
        except FAILURES:
            return False

    def verify_invitation(self, binding):
        """Recheck the persisted link without changing the current binding."""
        try:
            return (
                binding is not None
                and self.binding is binding
                and self.verify_destination(binding.destination)
                and self.check_invitation(binding)
                and self.binding is binding
            )
        except FAILURES:
            return False

    def bind(self, owner_id, chat_id, *, language=DEFAULT_LANGUAGE):
        """Consume a selection from the verified owner session. None means failure."""
        if not user_id(owner_id) or self.is_owner(owner_id) is not True:
            return None
        with self.selection:
            if self._binding is UNKNOWN_BINDING:
                return None
            try:
                destination = ChannelDestination(chat_id, self.bot_id, language)
                if not self._channel_ready(chat_id):
                    return None
                previous = self.binding
                current = (
                    previous is not None and previous.destination.chat_id == chat_id
                )
                if self.is_owner(owner_id) is not True:
                    return None
                usable = self.check_invitation(previous) if current else False
                if usable is None:
                    return None
                if usable:
                    url = previous.invite_link
                else:
                    if current and not self._channel_ready(chat_id):
                        return None
                    result = self.call(
                        "createChatInviteLink",
                        chat_id=chat_id,
                        creates_join_request=True,
                    )
                    url = confirmed_link(result, self.bot_id)
                if url is None:
                    return None
                same_link = previous is not None and url == previous.invite_link
                if usable != same_link:
                    return None
                binding = ChannelBinding(destination, url)
                with self.binding_change:
                    if self.is_owner(owner_id) is not True:
                        return None
                    if binding == previous:
                        return previous
                    write_json(
                        self.record,
                        {
                            "bot_id": self.bot_id,
                            "chat_id": chat_id,
                            "language": language,
                            "invite_link": url,
                        },
                    )
                    self._binding = binding
                return binding
            except FAILURES:
                return None

    def verify_group(self, group_id):
        """Confirm administrator access for this Bot in the exact group."""
        if type(group_id) is not int or not -(2**52) < group_id < 0:
            return False
        try:
            if self.chat(group_id, ("group", "supergroup")) is None:
                return False
            bot = self.member(group_id, self.bot_id, bot=True)
            return bot.get("status") in ADMINS
        except FAILURES:
            return False

    def group_membership(self, group_id, applicant):
        """Return True for membership, False for confirmed absence, or None."""
        if not self.verify_group(group_id):
            return None
        try:
            member = self.member(group_id, applicant, bot=False)
        except FAILURES:
            return None
        status = member.get("status")
        if status in (*ADMINS, "member"):
            return True
        if status in ("left", "kicked"):
            return False
        restricted = member.get("is_member")
        if status == "restricted" and type(restricted) is bool:
            return restricted

    def decide(self, request, initialized_groups):
        """Handle a chat_join_request payload using a complete initialized group snapshot."""
        binding = self.binding
        if binding is None or not isinstance(request, dict):
            return "ignored"
        channel = binding.destination.chat_id
        chat, sender = request.get("chat"), request.get("from")
        if (
            not isinstance(chat, dict)
            or chat.get("type") != "channel"
            or not same_id(chat.get("id"), channel)
            or not isinstance(sender, dict)
            or not user_id(applicant := sender.get("id"))
            or sender.get("is_bot") is not False
            or confirmed_link(request.get("invite_link"), self.bot_id)
            != binding.invite_link
        ):
            return "ignored"

        if initialized_groups is None:
            return "pending"
        try:
            if not self.verify_invitation(binding):
                return "pending"
            incomplete = False
            method, decision = "declineChatJoinRequest", "declined"
            for group_id in initialized_groups:
                if self.binding is not binding:
                    return "ignored"
                membership = self.group_membership(group_id, applicant)
                if membership is True:
                    method, decision = "approveChatJoinRequest", "approved"
                    break
                incomplete |= membership is None
            else:
                if incomplete:
                    return "pending"

            # Only binding commits share this lock. Queue reads and rendering stay independent.
            with self.binding_change:
                if self.binding is not binding:
                    return "ignored"
                if self.call(method, chat_id=channel, user_id=applicant) is True:
                    return decision
        except FAILURES:
            pass
        return "pending"
