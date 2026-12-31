"""Keep Telegram group access aligned with the owner's saved choice."""

import json
import logging
import math
import stat
import time
from http.client import HTTPException
from itertools import count
from urllib.error import HTTPError

from app.messaging.telegram_api import telegram_error
from app.storage.files import write_json

FILE = "group-access.local.json"
CALLBACK = "group-access:"
WINDOW = 10 * 60
RETRY = 30
FINAL_SECONDS = 3  # No new try after this. One takes at most 5 seconds.
PROFILE_SETTLE = 2
REQUEST_ERRORS = (OSError, HTTPException, KeyError, TypeError, ValueError)
# Telegram descriptions are free-form. Only log known, identifier-free messages.
TAG_ERRORS = {
    "bad request: chat not found",
    "bad request: user not found",
    "bad request: member not found",
    "bad request: not enough rights",
    "bad request: not enough rights to manage tags",
    "bad request: not enough rights to manage chat member tags",
    "bad request: not enough rights to change member tag",
    "bad request: bot is not a member of the group chat",
    "forbidden: bot is not a member of the supergroup chat",
    "forbidden: bot was kicked from the supergroup chat",
    "bad request: member tag is not modified",
    "bad request: method is not available for this chat",
}


def read_choice(path, bot):
    try:
        if stat.S_ISREG(path.lstat().st_mode):
            value = json.loads(path.read_bytes())
            # The choice of another Bot says nothing about this one.
            if (
                isinstance(value, dict)
                and value.get("bot") == bot
                and all(type(value.get(key)) is bool for key in ("open", "asked"))
            ):
                return value
    except (OSError, ValueError, RecursionError):
        pass


class GroupAccess:
    def __init__(self, api, request, path, *, submit=None):
        self.api, self.request, self.path = api, request, path
        self.submit = submit
        self.bot = api.rpartition("/bot")[2].partition(":")[0]  # Its ID in the token.
        self.choice = read_choice(path, self.bot)
        self.actual = None
        self.deadline = None
        self.retry = None
        self.flight = None
        self.verify_at = None
        self.verification = None
        self.unsaved = False
        self.answers = 0  # An answer in one chat ends the questions in all others.
        self.numbers = {}
        self.group_numbers = count(1)
        self.sources = {}
        self.tags = {}

    @property
    def preferred(self):
        return self.actual if self.choice is None else self.choice["open"]

    @property
    def closing_pending(self):
        return (
            self.preferred is False
            and self.actual is not False
            and self.deadline is None
            and (
                (self.retry is not None and self.retry[1] is False)
                or (self.flight is not None and self.flight[1] is False)
            )
        )

    def save(self, choice):
        if self.choice and "result" in self.choice:
            choice = {"result": self.choice["result"], **choice}
        try:
            write_json(self.path, {"bot": self.bot, **choice})
        except OSError:
            logging.warning("Could not save group access choice")
            return False
        self.choice = choice
        return True

    def first_setup(self, eligible):
        if not eligible or self.choice is not None:
            return
        choice = {"open": False, "asked": False}
        self.unsaved = not self.save(choice)
        self.choice = choice
        self.reconcile(False, "first setup")

    def connected(self, profile, *, eligible):
        if self.actual is None:
            actual = profile.get("can_join_groups")
            self.actual = actual if type(actual) is bool else None
        if self.choice is None:
            self.first_setup(eligible)
        elif self.retry is None and self.actual is not None:
            if self.actual != self.preferred:
                self.reconcile(self.preferred, "startup")
            elif self.submit is not None and self.actual is False:
                # A restart right after opening can see the old closed profile.
                self.verify_at = time.monotonic() + PROFILE_SETTLE

    def verify_closed_profile(self):
        if self.verification is not None:
            if not self.verification.done():
                return
            future = self.verification
            self.verification = None
            try:
                profile = future.result()["result"]
                if isinstance(profile, dict) and profile.get("can_join_groups") is True:
                    self.actual = True
                    self.retry_after(False, "startup", 0)
            except REQUEST_ERRORS as error:
                if isinstance(error, HTTPError):
                    error.close()
                self.verify_at = time.monotonic() + RETRY
        elif self.verify_at is not None and time.monotonic() >= self.verify_at:
            self.verify_at = None
            try:
                self.verification = self.submit(self.api, "getMe", {}, timeout=5)
            except REQUEST_ERRORS:
                self.verify_at = time.monotonic() + RETRY

    def complete(self, receive, opened, reason):
        delay = RETRY
        try:
            response = receive()
            error = None if response["result"] is True else ("rejected", {})
        except HTTPError as failure:
            with failure:
                if failure.code == 429:
                    delay = max(delay, telegram_error(failure)[1])
            error = ("http", {"code": failure.code})
        except REQUEST_ERRORS:
            error = ("network", {})
        logging.info(
            "Group access %s (%s): %s",
            "open" if opened else "closed",
            reason,
            "failed" if error else "succeeded",
        )
        if error is None:
            self.actual = opened
        elif error[0] == "network" or (
            error[0] == "http" and (error[1]["code"] == 408 or error[1]["code"] >= 500)
        ):
            self.actual = None  # Telegram may have received the change.
        return error, delay

    def change(self, opened, reason):
        return self.complete(
            lambda: self.request(
                self.api, "setMySettings", {"can_join_groups": opened}, timeout=5
            ),
            opened,
            reason,
        )

    def retry_after(self, opened, reason, delay):
        self.retry = (time.monotonic() + delay, opened, reason)

    def reconcile(self, opened, reason):
        error, delay = self.change(opened, reason)
        self.retry = None
        if error or self.unsaved:
            self.retry_after(opened, reason, delay)

    def registered(self):
        if self.retry and self.retry[2] == "first setup":
            _, opened, reason = self.retry
            self.retry_after(opened, reason, 0)
            self.tick()

    def choose(self, opened):
        self.answers += 1
        if self.flight:
            return "busy", {}
        previous = self.preferred
        if self.actual is not opened:
            error, delay = self.change(opened, "owner menu")
            if error:
                if self.actual is None and previous is not None:
                    self.retry_after(previous, "owner menu", delay)
                return error
        if not self.save({"open": opened, "asked": True}):
            if previous is not None and previous != self.actual:
                self.retry_after(previous, "owner menu", 0)
            return "save", {}
        self.verify_at = self.verification = None
        self.retry = self.deadline = None
        self.unsaved = False

    def can_show_link(self):
        return self.actual is True and (
            self.preferred is True
            or self.deadline is not None
            and time.monotonic() < self.deadline
        )

    def open_for_group(self):
        if self.flight:
            return "busy", {}
        if self.preferred is None:
            return "network", {}
        temporary = not self.preferred
        if temporary and (self.choice is None or self.unsaved):
            if not self.save({"open": False, "asked": False}):
                return "save", {}
            self.unsaved = False
        if self.actual is not True:
            error, delay = self.change(True, "owner adds a group")
            if error:
                if temporary:
                    self.retry_after(False, "owner adds a group", delay)
                return error
        self.verify_at = self.verification = None
        self.retry = None
        if temporary:
            self.deadline = time.monotonic() + WINDOW

    def close_window(self, reason):
        if self.deadline is not None:
            self.deadline = None
            self.retry_after(False, reason, 0)
            self.tick()

    def tick(self):
        self.verify_closed_profile()
        if self.flight:
            future, opened, reason = self.flight
            if not future.done():
                return
            self.flight = None
            error, delay = self.complete(future.result, opened, reason)
            if error:
                self.retry_after(opened, reason, delay)
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.deadline = None
            self.retry_after(False, "timeout", 0)
        if self.retry is None or time.monotonic() < self.retry[0]:
            return
        _, opened, reason = self.retry
        self.retry = None
        if self.unsaved:
            self.unsaved = not self.save(self.choice)
        if self.submit is None:
            self.reconcile(opened, reason)
            return
        try:
            future = self.submit(
                self.api, "setMySettings", {"can_join_groups": opened}, timeout=5
            )
        except REQUEST_ERRORS as error:

            def failed():
                raise error

            _, delay = self.complete(failed, opened, reason)
            self.retry_after(opened, reason, delay)
        else:
            self.flight = (future, opened, reason)
            if self.unsaved:
                self.retry_after(opened, reason, RETRY)

    def finish(self, *, last=False):
        """Close what is only open for a while. The last time also tries again.

        Together with the first time, this ends within 15 seconds.
        """
        if self.flight:
            future, opened, reason = self.flight
            self.flight = None
            error, _ = self.complete(future.result, opened, reason)
            if error:
                self.retry_after(opened, reason, 0)
        # Nobody may be there to close it after the ten minutes, or to try again.
        closed = self.choice is not None and not self.choice["open"]
        if closed and (self.actual or self.deadline or self.retry):
            self.deadline = self.retry = None
            began = time.monotonic()
            while self.change(False, "stopping")[0]:
                self.retry_after(False, "stopping", 0)
                if not last or time.monotonic() - began > FINAL_SECONDS:
                    break
                time.sleep(1)

    def poll_timeout(self):
        if self.flight or self.verification:
            return 1
        deadlines = [
            self.deadline,
            self.retry[0] if self.retry else None,
            self.verify_at,
        ]
        return min(
            (max(0, math.ceil(due - time.monotonic())) for due in deadlines if due),
            default=25,
        )

    def number(self, chat_id):
        if chat_id not in self.numbers:
            self.numbers[chat_id] = next(self.group_numbers)
        return self.numbers[chat_id]

    def migrated(self, old, new):
        number = self.numbers.get(old) or self.number(new)
        self.numbers[old] = self.numbers[new] = number

    def shared(self, chat_id):
        logging.info("group %s: received chat_shared", self.number(chat_id))

    def activated(self, group):
        group_number = self.number(group.chat_id)
        try:
            member = self.request(
                self.api,
                "getChatMember",
                {"chat_id": group.chat_id, "user_id": group.bot_id},
                timeout=5,
            )["result"]
            rights = sorted(
                key
                for key, granted in member.items()
                if key in ADMIN_RIGHTS and granted is True
            )
            permissions = ", ".join(rights) or "none reported"
        except REQUEST_ERRORS as error:
            if isinstance(error, HTTPError):
                error.close()
            permissions = "unavailable"
        logging.info(
            "group %s: activated via %s, bot administrator rights: %s",
            group_number,
            self.sources.pop(group.chat_id, "unknown"),
            permissions,
        )
        self.tag(group)

    def tag(self, group):
        tag = "テレチャント" if group.language == "ja" else "TeleChant"
        if group.bot_id is None or self.tags.get(group.chat_id) == tag:
            return
        self.tags[group.chat_id] = tag
        outcome = "succeeded"
        try:
            response = self.request(
                self.api,
                "setChatMemberTag",
                {"chat_id": group.chat_id, "user_id": group.bot_id, "tag": tag},
                timeout=5,
            )
            if response["result"] is not True:
                outcome = "failed (rejected)"
        except HTTPError as error:
            with error:
                description, _ = telegram_error(error)
            outcome = (
                f"failed ({description if description in TAG_ERRORS else error.code})"
            )
        except REQUEST_ERRORS:
            outcome = "failed (network)"
        logging.info("group %s: bot tag %s", self.number(group.chat_id), outcome)


ADMIN_RIGHTS = frozenset(
    "can_" + name
    for name in (
        "manage_chat",
        "change_info",
        "manage_video_chats",
        "restrict_members",
        "invite_users",
        "promote_members",
        "post_stories",
        "edit_stories",
        "delete_stories",
        "manage_topics",
        "delete_messages",
        "pin_messages",
        "post_messages",
        "edit_messages",
        "manage_direct_messages",
        "send_welcome_messages",
        "manage_tags",
    )
)
