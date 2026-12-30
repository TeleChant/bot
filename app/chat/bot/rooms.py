"""Manage group rooms, permissions, and topic locations."""

import json
import logging
from http.client import HTTPException
from urllib.error import HTTPError

from app.chat.commands import queue_commands
from app.chat.panels import NEGATIVE, SETTINGS, STATUS, TAGGER
from app.comfy import state
from app.comfy.api import ComfyError
from app.comfy.tagger import tag_workflow_configured
from app.messaging.telegram_api import request as telegram_request
from app.messaging.topic_sessions import positive_id
from app.storage.output_folders import topic_folder, topic_number


def group_rooms_file(chat_id):
    return state.ROOMS_FILE.with_name(f"rooms.{chat_id}.json")


def rooms_initialized(saved):
    return saved.get(
        "initialized", {SETTINGS, STATUS, NEGATIVE}.issubset(saved.get("rooms", {}))
    )


def has_enabled_groups(path):
    for file in (path, *path.parent.glob("rooms.-*.json")):
        if file.exists():
            try:
                if rooms_initialized(json.loads(file.read_bytes())):
                    return True
            except (OSError, ValueError, AttributeError, TypeError, RecursionError):
                return (
                    True  # An unreadable group record could belong to an enabled group.
                )
    return False


class Rooms:
    def refresh_commands(self):
        queue_commands(self.command_updates, self.language, self.chat_id)

    def is_admin(self, user_id):
        return self.admin_status(user_id) is True

    def admin_status(self, user_id):
        """Return whether a member is an administrator, or None if Telegram fails."""
        if user_id is None:
            return False
        try:
            member = telegram_request(
                self.api,
                "getChatMember",
                {"chat_id": self.chat_id, "user_id": user_id},
                timeout=5,
            )["result"]
            return member["status"] in ("administrator", "creator")
        except (HTTPException, OSError, KeyError, TypeError, ValueError) as error:
            logging.warning(
                "Could not check Telegram administrator status (%s)",
                type(error).__name__,
            )
            return None

    def is_message_admin(self, message):
        return message.get("sender_chat", {}).get(
            "id"
        ) == self.chat_id or self.is_admin(message.get("from", {}).get("id"))

    # 房間

    def save_rooms(
        self,
        *,
        chat_only_topics=None,
        forced_prompts=None,
        default_negative=None,
        generation_settings=None,
        topic_settings=None,
        initialized=None,
        start_panel_pending=None,
        start_progress_id=...,
    ):
        if chat_only_topics is None:
            chat_only_topics = self.chat_only_topics
        if forced_prompts is None:
            forced_prompts = self.forced_prompts
        if default_negative is None:
            default_negative = self.default_negative
        if generation_settings is None:
            generation_settings = self.generation_settings
        if topic_settings is None:
            topic_settings = self.topic_settings
        if initialized is None:
            initialized = self.initialized
        if start_panel_pending is None:
            start_panel_pending = self.start_panel_pending
        if start_progress_id is ...:
            start_progress_id = self.start_progress_id
        temporary = self.rooms_file.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "chat_id": self.chat_id,
                    "rooms": self.rooms,
                    "chat_only_topics": sorted(chat_only_topics),
                    "forced_prompts": forced_prompts,
                    "default_negative": default_negative,
                    "generation_settings": generation_settings,
                    "topic_settings": topic_settings,
                    "topic_names": self.topic_names,
                    "language": self.language,
                    "initialized": initialized,
                    "start_panel_pending": start_panel_pending,
                    "start_progress_id": start_progress_id,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        temporary.replace(self.rooms_file)
        self.has_saved_language = True

    def forced_title(self, tr=None):
        return (tr or self.tr)("forced_group", chat_id=self.chat_id)

    def save_forced_prompts(self, prompts):
        self.save_rooms(forced_prompts=prompts)
        self.forced_prompts = prompts

    def prompt(self, side):
        return self.forced_prompts.get(side, "")

    def forced_layers(self):
        """Put the prompts for all groups before this group's own prompts."""
        sources = [self] if self.shared_prompts is None else [self.shared_prompts, self]
        return {
            side: [source.prompt(side) for source in sources]
            for side in ("positive", "negative")
        }

    def save_start_progress(self, message_id):
        try:
            self.save_rooms(start_progress_id=message_id)
        except OSError as error:
            logging.warning(
                "Could not save start progress record (%s)", type(error).__name__
            )
        else:
            self.start_progress_id = message_id

    def open_rooms(self):
        for name, show in (
            (SETTINGS, self.show_settings),
            (STATUS, self.show_status),
            (NEGATIVE, self.show_negative),
            (TAGGER, self.show_threshold),
        ):
            if name == TAGGER and not tag_workflow_configured():
                continue
            if name in self.rooms:
                if name == STATUS and not self.rooms[STATUS].get("panel"):
                    self.show_status()
                continue
            if name == STATUS:
                self.rooms[STATUS] = {"thread": None}  # 群組的 General，訊息不帶話題 ID
            else:
                self.create_room(name)
            show()
            self.unpin(name)

    def create_room(self, name):
        topic = telegram_request(
            self.api, "createForumTopic", {"chat_id": self.chat_id, "name": name}
        )["result"]
        self.rooms[name] = {"thread": topic["message_thread_id"]}
        self.save_rooms()

    def send_room(self, name, fields):
        def send():
            place = {"chat_id": self.chat_id}
            if self.rooms[name]["thread"]:
                place["message_thread_id"] = self.rooms[name]["thread"]
            return telegram_request(self.api, "sendMessage", {**place, **fields})[
                "result"
            ]

        try:
            sent = send()
        except HTTPError as error:
            if (
                error.code != 400
                or "thread not found"
                not in error.read().decode(errors="replace").lower()
            ):
                raise
            self.create_room(name)  # 房間被刪掉了，重建
            sent = send()
            self.unpin(name)
        if name == SETTINGS:
            self.clear_settings()
            self.remember(sent["message_id"])
        return sent

    def unpin(self, name):
        """新房間的選單不要留在釘選列。"""
        thread = self.rooms[name]["thread"]
        if not thread:
            return
        try:
            telegram_request(
                self.api,
                "unpinAllForumTopicMessages",
                {
                    "chat_id": self.chat_id,
                    "message_thread_id": thread,
                },
            )
        except OSError as error:  # 沒有釘選權限時不影響使用
            logging.warning(
                "Could not unpin topic messages (%s)",
                getattr(error, "code", type(error).__name__),
            )

    def remember(self, message_id):
        """記下 settings 房間的訊息，下次傳新選單時刪掉。"""
        messages = self.rooms[SETTINGS].setdefault("messages", [])
        if message_id not in messages:
            messages.append(message_id)
            try:
                self.save_rooms()
            except OSError as error:
                messages.pop()
                logging.warning(
                    "Could not track settings messages for chat %s (%s)",
                    self.chat_id,
                    type(error).__name__,
                )

    def clear_settings(self):
        messages = self.rooms[SETTINGS].get("messages", [])
        try:
            while messages:
                telegram_request(
                    self.api,
                    "deleteMessages",
                    {"chat_id": self.chat_id, "message_ids": messages[:100]},
                )
                del messages[:100]
        except OSError as error:  # 刪不掉不影響設定，留到下次再刪
            logging.warning(
                "Could not delete old settings messages (%s)",
                getattr(error, "code", type(error).__name__),
            )
            del messages[:-300]

    def room_of(self, message):
        thread = message.get("message_thread_id")
        return next(
            (name for name, room in self.rooms.items() if room["thread"] == thread),
            None,
        )

    def edit(self, message_id, text, keyboard):
        try:
            telegram_request(
                self.api,
                "editMessageText",
                {
                    "chat_id": self.chat_id,
                    "message_id": message_id,
                    "text": text,
                    "reply_markup": {"inline_keyboard": keyboard},
                },
            )
        except HTTPError as error:
            if error.code != 400:  # 內容沒變或訊息已刪除時 Telegram 回 400
                raise

    def note_topic_name(self, message):
        """Remember a topic's name. Bots can only see it in the messages they get."""
        thread_id = message.get("message_thread_id")
        first = message.get("reply_to_message") or {}
        change = (
            message.get("forum_topic_edited")
            or message.get("forum_topic_created")
            or (thread_id not in self.topic_names and first.get("forum_topic_created"))
        )
        name = change.get("name") if change else None
        if (
            not isinstance(name, str)
            or not positive_id(thread_id)
            or thread_id in self.topic_sessions.sessions
            or self.topic_names.get(thread_id) == name
        ):
            return
        self.topic_names[thread_id] = name
        try:
            self.save_rooms()
        except OSError as error:
            logging.warning("Could not save a topic name (%s)", type(error).__name__)

    def output_folder(self, reply):
        """Return the folder for images of the topic that asked for them."""
        thread_id = reply.get("message_thread_id")

        def group_name():
            try:
                chat = telegram_request(
                    self.api, "getChat", {"chat_id": self.chat_id}, timeout=5
                )
                return str(chat["result"]["title"])
            except (HTTPException, KeyError, OSError, TypeError, ValueError):
                return self.tr("output_group")

        def topic_name():
            if topic_number(thread_id) == 1:
                return "General"
            return self.topic_names.get(thread_id) or self.tr("output_topic")

        try:
            return topic_folder(
                state.OUTPUT, self.chat_id, thread_id, group_name, topic_name
            )
        except OSError:
            raise ComfyError("output_link") from None
