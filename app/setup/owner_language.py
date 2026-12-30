"""Language choices for registration, private settings, and new groups."""

import json
import stat
import threading
from collections import OrderedDict
from contextlib import suppress

from app.comfy.comfy_launch import write_json
from app.messaging.telegram_api import button
from app.messaging.topic_sessions import positive_id
from app.translations import DEFAULT_LANGUAGE, LANGUAGES, translate, user_language

FILE = "owner-language.local.json"
HOST_FILE = "host-language.local.json"
CALLBACK = "owner-language:"
MAX_VISITORS = 500


def picker(language, *, first=False):
    title = (
        " / ".join(translate(code, "owner_language_pick") for code in LANGUAGES)
        if first
        else translate(language, "owner_language_pick")
    )
    buttons = [
        [button(name, CALLBACK + code, code == language)]
        for code, name in LANGUAGES.items()
    ]
    return title, buttons


def language_row(language):
    return [button(translate(language, "language"), CALLBACK + "choose")]


class OwnerLanguage:
    def __init__(self, owner_path):
        self.path = owner_path.with_name(FILE)
        self.host_path = owner_path.with_name(HOST_FILE)
        self.lock = threading.RLock()
        self.visitors = OrderedDict()
        self.owner, self.preferred = None, None
        self.host_choice = None
        self.unsaved = False

    def read(self, owner):
        record = self.load(self.path)
        bound, language = record.get("owner_id"), record.get("language")
        if (
            record.keys() == {"owner_id", "language"}
            and positive_id(bound)
            and bound == owner
            and isinstance(language, str)
            and language in LANGUAGES
        ):
            return language

    def host_language(self):
        with self.lock:
            if self.host_choice is not None:
                return self.host_choice
            language = self.load(self.host_path).get("language")
            if isinstance(language, str) and language in LANGUAGES:
                return language

    def choose_on_host(self, owner, language):
        with self.lock:
            if owner is None:
                self.host_choice = language
                try:
                    write_json(self.host_path, {"language": language})
                except OSError:
                    return False
                return True
            self.owner, self.preferred = owner, language
            self._save(owner, language)
            return not self.unsaved

    @staticmethod
    def load(path):
        try:
            if stat.S_ISREG(path.lstat().st_mode):
                record = json.loads(path.read_bytes())
                if isinstance(record, dict):
                    return record
        except (OSError, ValueError, RecursionError):
            pass
        return {}

    def _save(self, owner, language):
        try:
            write_json(self.path, {"owner_id": owner, "language": language})
        except OSError:
            self.unsaved = True
        else:
            self.unsaved = False

    def unsaved_for(self, user):
        with self.lock:
            return self.owner == user and self.unsaved

    def sync_owner(self, owner, *, registered=False):
        with self.lock:
            if owner != self.owner:
                self.owner = owner
                self.unsaved = False
                self.preferred = self.read(owner) if owner is not None else None
            if owner is not None and not registered:
                self.visitors.clear()

    def selected(self, user):
        with self.lock:
            if self.owner is None:
                return self.visitors.get(user)
            if self.owner == user:
                return self.preferred

    def for_user(self, user):
        return self.selected(user["id"]) or user_language(user.get("language_code"))

    def can_choose(self, user):
        return self.owner in (None, user)

    def choose(self, user, language):
        with self.lock:
            if not self.can_choose(user) or language not in LANGUAGES:
                return False
            if self.owner is not None:
                self.preferred = language
                self._save(user, language)
            else:
                self.visitors[user] = language
                if len(self.visitors) > MAX_VISITORS:
                    self.visitors.popitem(last=False)
            return True

    def registered(self, user, fallback):
        with self.lock:
            self.preferred = self.preferred or self.read(user)
            choice = self.visitors.get(user) or self.preferred or self.host_language()
            self.visitors.clear()
            if choice is not None and choice != self.preferred:
                self._save(user, choice)
            self.preferred = choice
            self.host_choice = None
            with suppress(OSError):
                self.host_path.unlink(missing_ok=True)
            return choice or fallback, choice is not None

    def for_group(self, user):
        with self.lock:
            return (
                self.preferred
                if user is not None and self.owner == user and self.preferred
                else DEFAULT_LANGUAGE
            )
