"""Register the Telegram account that owns this Bot with a one-time code."""

import json
import logging
import math
import secrets
import time
from http.client import HTTPException
from urllib.error import HTTPError

from app.host.owner_screen import OwnerScreen
from app.host.live import say
from app.messaging.private_menu import discard_messages
from app.messaging.telegram_api import button
from app.messaging.topic_sessions import positive_id
from app.setup.owner_language import OwnerLanguage
from app.storage.data_files import private_mode
from app.storage.files import atomic_new
from app.translations import DEFAULT_LANGUAGE, translate, user_language

ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # Without 0/O and 1/I/L.
CODE_LENGTH = 8
CODE_MINUTES = 10
MAX_FAILURES = 5
OWNER_RECORD_ERRORS = (OSError, ValueError, KeyError, TypeError, RecursionError)


def read_owner(path, *, secure=False):
    """Return the owner's ID or None for a missing record. Invalid records raise."""
    try:
        if secure:
            private_mode(path, 0o600)
        owner = json.loads(path.read_bytes())["owner_id"]
    except FileNotFoundError:
        if not path.is_symlink():
            return None
        raise
    if not positive_id(owner):
        raise ValueError("Invalid owner ID")
    return owner


class OwnerRegistration:
    def __init__(
        self,
        api,
        request,
        path,
        *,
        next_steps=lambda language: [],
        actor=None,
        language=None,
        languages=None,
        running_screen=None,
    ):
        self.api = api
        self.running_screen = running_screen
        self.next_steps = next_steps
        self.languages = languages if languages is not None else OwnerLanguage(path)
        self.host_language = language or self.languages.host_language()
        self.screen = OwnerScreen(
            actor, self.host_language or DEFAULT_LANGUAGE, data=path.parent
        )
        self.request = request
        self.path = path
        self.lock = self.languages.lock
        self.registration_reply = None
        self.registration_messages = {}
        self.username = None
        self.code = None
        self.deadlines = (0, 0)
        self.failures = 0
        self.load()

    def load(self, *, registering=None):
        """Read the owner. An unreadable record disables registration."""
        self.owner = None
        self.available = False
        try:
            owner = read_owner(self.path, secure=True)
        except OWNER_RECORD_ERRORS:
            pass
        else:
            self.owner = owner
            self.available = owner is None
            self.languages.sync_owner(owner, registered=owner == registering)
            return
        self.languages.sync_owner(None)
        say(
            f"Could not read the Bot owner record {self.path}. Owner access is disabled "
            "and registration stays closed. Restore the file, or delete it and restart "
            "the Bot to register again.\n"
        )

    def is_owner(self, user_id):
        return self.owner is not None and user_id == self.owner

    def open(self, username):
        self.username = username
        if self.available:
            self.issue()
        elif self.owner is not None and self.running_screen is not None:
            self.screen.show(
                *self.running_screen(username, self.host_language or DEFAULT_LANGUAGE)
            )

    def issue(self):
        """Print a new code. It must not reach logging, errors, or Telegram."""
        replaced = any(self.deadlines)
        self.code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
        seconds = CODE_MINUTES * 60
        # A monotonic clock can stop during sleep. The wall clock can move back.
        self.deadlines = (time.time() + seconds, time.monotonic() + seconds)
        self.failures = 0
        until = time.strftime("%H:%M:%S", time.localtime(self.deadlines[0]))
        link = f"https://t.me/{self.username}?start={self.code}"
        text = (
            f"Bot owner code (valid until {until}): send {self.code} to "
            f"@{self.username} in a private chat, or open this link and press Start:\n"
            f"{link}\n"
        )
        words = [
            "Become the owner of this bot",
            "",
            "1. Scan the code with your phone",
            "2. Press Start in Telegram",
            "",
            "Or send this code to",
            f"@{self.username}",
            self.code,
            "",
            f"Valid until {until}",
        ]
        if replaced:
            text = "The previous code and link no longer work.\n" + text
            words += ["The previous code no longer works"]
        self.screen.waiting(
            self.username,
            self.code,
            lambda deadlines=self.deadlines: self.seconds_left(deadlines),
            seconds,
            text,
            link,
            words,
            replaced=replaced,
            renew=self.renew_from_host,
        )

    def seconds_left(self, deadlines=None):
        wall, monotonic = self.deadlines if deadlines is None else deadlines
        return max(0, math.ceil(min(wall - time.time(), monotonic - time.monotonic())))

    def renew_from_host(self):
        if self.expired():
            self.renew()
        return False  # Stay on the registration page.

    def expired(self):
        wall, monotonic = self.deadlines
        return time.time() >= wall or time.monotonic() >= monotonic

    def claim(self, user_id, text, fallback="en"):
        """Check one attempt and return the reply key."""
        with self.lock:
            if self.is_owner(user_id):
                return "owner_already"
            if not self.available:
                return "owner_code_invalid"
            if self.expired():
                return "owner_code_expired"
            if not text.isascii() or not secrets.compare_digest(
                text.upper(), self.code
            ):
                self.failures += 1
                if self.failures < MAX_FAILURES:
                    return "owner_code_invalid"
                self.issue()
                return "owner_code_replaced"
            self.code = None
            record = json.dumps({"owner_id": user_id}).encode() + b"\n"
            try:
                # This never replaces an existing record, even from another process.
                atomic_new(self.path, lambda file: file.write(record))
            except OSError as error:
                created = False
                logging.warning(
                    "Could not finish saving the Bot owner (%s)",
                    error.strerror or type(error).__name__,
                )
            else:
                created = True
            self.load(registering=user_id)
            if created or self.is_owner(user_id):
                self.registration_reply = self.languages.registered(user_id, fallback)
            if self.is_owner(user_id):
                return "owner_registered"
            if not self.available:
                return "owner_code_invalid"
            self.issue()
            return "owner_save_failed"

    def renew(self):
        with self.lock:
            if not self.available:
                return "owner_code_invalid"
            if not self.expired():
                return "owner_code_current"
            self.issue()
            return "owner_code_printed"

    def track_message(self, user_id, message_id):
        if positive_id(message_id):
            self.registration_messages.setdefault(user_id, []).append(message_id)

    def clean_messages(self, user_id, *others):
        tracked = [*self.registration_messages.get(user_id, ()), *others]
        self.registration_messages.clear()
        if tracked:
            discard_messages(self.api, self.request, user_id, tracked)

    def handle_update(self, update, *, on_registered=None):
        """Handle private registration input and leave everything else alone."""
        query = update.get("callback_query")
        message = (query.get("message") if query else update.get("message")) or {}
        sender = (query or message).get("from") or {}
        chat = message.get("chat") or {}
        user_id = sender.get("id")
        if (
            chat.get("type") != "private"
            or not positive_id(user_id)
            or user_id != chat.get("id")
            or sender.get("is_bot")
            or message.get("sender_chat")
            or message.get("message_thread_id") is not None
        ):
            return False
        language = self.languages.for_user(sender)
        was_available = self.available
        message_id = message.get("message_id")
        if query:
            if query.get("data") != "owner:new":
                return False
            key = self.renew()
        else:
            text = self.attempt(message)
            if text is None:
                return False
            key = self.claim(user_id, text, user_language(sender.get("language_code")))
            # Other words can look like a code. Only what surely was one is removed.
            if was_available and (
                key == "owner_registered" or message["text"].startswith("/start")
            ):
                self.track_message(user_id, message_id)
        if key == "owner_registered":
            language, chosen = self.registration_reply
        fields = {"chat_id": user_id, "text": translate(language, key)}
        if key == "owner_registered" and self.languages.unsaved_for(user_id):
            fields["text"] += "\n" + translate(language, "owner_language_unsaved")
        if key in ("owner_code_expired", "owner_code_current", "owner_code_printed"):
            label = translate(language, "owner_code_new")
            fields["reply_markup"] = {"inline_keyboard": [[button(label, "owner:new")]]}
        try:
            if query:
                self.request(
                    self.api, "answerCallbackQuery", {"callback_query_id": query["id"]}
                )
        except (OSError, HTTPException) as error:
            if isinstance(error, HTTPError):
                error.close()
        try:
            if query and positive_id(message_id):
                self.request(
                    self.api,
                    "editMessageText",
                    {**fields, "message_id": message_id},
                )
            else:
                sent = self.request(self.api, "sendMessage", fields)
                sent_id = (sent or {}).get("result", {}).get("message_id")
                if was_available:
                    self.track_message(user_id, sent_id)
        except (OSError, HTTPException) as error:
            if isinstance(error, HTTPError):
                error.close()
            if not query and key != "owner_registered":
                raise
        finally:
            if key == "owner_registered":
                host_language = self.host_language or language
                transition = {}
                if self.running_screen is not None:
                    transition["following"] = self.running_screen(
                        self.username, host_language
                    )
                self.screen.linked(
                    self.username,
                    host_language,
                    self.next_steps(host_language),
                    **transition,
                )
            elif not self.available:
                self.screen.give_up()  # Another process registered an owner.
        if key == "owner_registered" and on_registered is not None:
            on_registered(user_id, language, chosen)
            self.clean_messages(user_id)
        elif key == "owner_registered":
            self.registration_messages.clear()
        return True

    def attempt(self, message):
        """Return the submitted code, or None for unrelated private messages."""
        # Replies belong to prompt editing, even if they look like a code.
        if message.get("reply_to_message"):
            return None
        text = message.get("text", "").strip()
        command, _, payload = text.partition(" ")
        name, _, addressed = command.partition("@")
        if name == "/start" and payload.strip():
            if addressed and addressed.casefold() != (self.username or "").casefold():
                return None
            return payload.strip()
        if (
            self.available
            and len(text) == CODE_LENGTH
            and text.isascii()
            and text.isalnum()
        ):
            return text
        return None
