"""Display and save per-topic settings."""

import logging
import time
from http.client import HTTPException

from app.chat.panels import TOPIC_CONTROLS, TOPIC_FIELDS, TOPIC_PANEL_DELETE_WINDOW
from app.chat.settings_views import settings_view
from app.messaging.limits import COPY_TEXT_LIMIT, TELEGRAM_TEXT_LIMIT
from app.messaging.telegram_api import (
    button,
    copy_button,
    fit_button_rows,
    reply_target,
    upload,
)
from app.messaging.telegram_api import request as telegram_request
from app.messaging.topic_sessions import positive_id
from app.workflow.settings import NUMBERS


class TopicPanel:
    def topic_settings_view(self, thread_id, page="main", *, workspace=None):
        chat_only = thread_id in self.chat_only_topics
        mode = self.tr("on" if chat_only else "off")
        heading = f"{self.tr('topic_settings')}\n{self.tr('topic_chat_mode')}: {mode}"
        if chat_only:
            text = heading
            keyboard = [[button(self.tr("topic_chat_disable"), "chat_mode:off")]]
        elif page == "inherit":
            settings = self.topic_overrides(thread_id)
            keyboard = [
                [
                    button(
                        self.tr(
                            "topic_reset_field", field=self.topic_field_label(field)
                        ),
                        f"inherit:{field}",
                    )
                ]
                for field in settings
            ]
            if keyboard:
                keyboard.append(
                    [
                        button(
                            self.tr("topic_reset_all"),
                            "inherit:all",
                        )
                    ]
                )
            keyboard.append([button(self.tr("back"), "menu:main")])
            text = self.tr("topic_inherit")
        elif page == "negative":
            text, keyboard = self.topic_negative_view(thread_id)
        elif page == "upscale" or page.startswith("upscale:"):
            number = page.partition(":")[2]
            text, keyboard = self.upscale_view(thread_id, int(number) if number else 0)
        else:
            text, keyboard = settings_view(
                self.tr, self.generation_workflow(thread_id), page
            )
            keyboard = [
                [entry for entry in row if entry["callback_data"] != "menu:language"]
                for row in keyboard
            ]
            keyboard = [row for row in keyboard if row]
            if page == "main":
                text = heading
                keyboard.append(self.upscale_entry(thread_id))
                keyboard.append(self.spoiler_entry(thread_id))
                keyboard.extend(
                    (
                        [button(self.tr("topic_chat_enable"), "chat_mode:on")],
                        [button(self.tr("topic_negative"), "menu:negative")],
                        [button(self.tr("topic_inherit"), "menu:inherit")],
                    )
                )
        if workspace is not None:
            keyboard.append([button(self.tr("topic_session_close"), "close:")])
            scope = f"s:{self.chat_id:x}:{workspace:x}:"
        else:
            scope = f"t:{self.chat_id:x}:{thread_id:x}:"
        for row in keyboard:
            for entry in row:
                if (data := entry.get("callback_data")) is None:
                    continue
                action, _, value = data.partition(":")
                field = value if action == "inherit" else TOPIC_CONTROLS.get(action)
                if action == "ask":
                    field = value if value == "negative" else NUMBERS[value][1]
                if field is not None:
                    data += ":" + self.topic_version(thread_id, field)
                entry["callback_data"] = scope + data
        return {"text": text, "reply_markup": {"inline_keyboard": keyboard}}

    def refresh_topic_settings_panel(self, message_id, thread_id, *, workspace=None):
        fields = self.topic_settings_view(thread_id, workspace=workspace)
        self.edit(message_id, fields["text"], fields["reply_markup"]["inline_keyboard"])

    def topic_negative_view(self, thread_id):
        custom = "negative" in self.topic_overrides(thread_id)
        source = "topic_negative_custom" if custom else "topic_negative_inherited"
        negative = self.get_default_negative(thread_id=thread_id)
        preview = negative[:COPY_TEXT_LIMIT]
        if len(negative) > COPY_TEXT_LIMIT:
            preview += "…"
        text = f"{self.tr('topic_negative')}\n{self.tr(source)}\n\n{preview or self.tr('none')}"
        keyboard = []
        if 0 < len(negative) <= COPY_TEXT_LIMIT:
            keyboard.append([copy_button(self.tr("topic_negative_copy"), negative)])
        elif negative:
            keyboard.append([button(self.tr("topic_negative_full"), "negative:show")])
        edit_buttons = [
            button(self.tr("topic_negative_change"), "ask:negative"),
            button(self.tr("topic_negative_clear"), "clear:negative"),
        ]
        keyboard.extend(fit_button_rows([edit_buttons]))
        if custom:
            keyboard.append([button(self.tr("topic_inherit"), "inherit:negative")])
        keyboard.append([button(self.tr("back"), "menu:main")])
        return text, keyboard

    def show_topic_settings(self, message, reply):
        thread_id = message.get("message_thread_id")
        if not self.is_settings_topic(thread_id):
            telegram_request(
                self.api,
                "sendMessage",
                {**reply, "text": self.tr("topic_settings_custom_only")},
            )
            return

        sender = message.get("from") or {}
        user_id = sender.get("id")
        if (
            self.bot_id is not None
            and not message.get("sender_chat")
            and not sender.get("is_bot")
            and positive_id(user_id)
            and self.topic_sessions.open(
                thread_id,
                user_id,
                message["message_id"],
                self.bot_id,
                lambda workspace: self.topic_settings_view(
                    thread_id, workspace=workspace
                ),
            )
        ):
            return
        fields = self.topic_settings_view(thread_id)
        expires = time.monotonic() + TOPIC_PANEL_DELETE_WINDOW
        try:
            sent = telegram_request(self.api, "sendMessage", {**reply, **fields})
            panel_id = sent["result"]["message_id"]
        except (HTTPException, OSError, ValueError, KeyError, TypeError) as error:
            logging.warning(
                "Could not send Topic settings panel (%s)", type(error).__name__
            )
            return

        if (
            message.get("sender_chat") is not None
            or sender.get("is_bot")
            or type(user_id) is not int
            or user_id <= 0
            or type(panel_id) is not int
            or panel_id <= 0
        ):
            return

        now = time.monotonic()
        self.topic_panels = {
            key: panel for key, panel in self.topic_panels.items() if panel[1] > now
        }
        key = (thread_id, user_id)
        previous = self.topic_panels.get(key)
        self.topic_panels[key] = panel_id, expires
        if previous is None or previous[0] == panel_id:
            return
        try:
            telegram_request(
                self.api,
                "deleteMessage",
                {"chat_id": self.chat_id, "message_id": previous[0]},
                timeout=5,
            )
        except (HTTPException, OSError, ValueError) as error:
            logging.warning(
                "Could not delete old Topic settings panel (%s)",
                getattr(error, "code", type(error).__name__),
            )

    def topic_field_label(self, field):
        label = TOPIC_FIELDS[field]
        return label if field in ("cfg", "steps") else self.tr(label)

    def input_confirmation(self, name, value):
        return self.tr("input_cleared" if value == "" else "input_updated", name=name)

    def clean_input(self, prompt_id, message):
        self.tuning.request(
            "deleteMessages",
            {
                "chat_id": self.chat_id,
                "message_ids": [prompt_id, message["message_id"]],
            },
        )

    def reply_topic_negative(self, message, negative):
        reply = reply_target(message)
        if len(negative) <= TELEGRAM_TEXT_LIMIT:
            telegram_request(self.api, "sendMessage", {**reply, "text": negative})
            return
        self.transfer_file(self.send_topic_negative_file, reply, negative)

    def transfer_file(self, send, *args):
        self.transfers.submit(send, *args)

    def send_topic_negative_file(self, reply, negative):
        try:
            upload(
                self.api,
                "sendDocument",
                reply,
                "document",
                "negative-prompt.txt",
                negative.encode("utf-8"),
            )
        except (HTTPException, OSError, ValueError) as error:
            logging.warning(
                "Could not send Topic negative prompt file (%s)",
                getattr(error, "code", type(error).__name__),
            )

    def save_topic_settings(self, thread_id, settings, field=None, *, chat_mode=None):
        topics = self.topic_settings.copy()
        key = str(thread_id)
        versions = topics.get(key, {}).get("versions", {}).copy()
        modes = None
        if chat_mode is None:
            revision = versions.get("all", 0) + 1
            if field is None:
                versions.update(dict.fromkeys(TOPIC_FIELDS, revision))
            else:
                versions[field] = revision
            versions["all"] = revision
        else:
            versions["chat_mode"] = versions.get("chat_mode", 0) + 1
            modes = self.chat_only_topics.copy()
            if chat_mode:
                modes.add(thread_id)
            else:
                modes.discard(thread_id)
        topics[key] = {"values": settings, "versions": versions}
        try:
            self.save_rooms(topic_settings=topics, chat_only_topics=modes)
        except OSError as error:
            logging.warning(
                "Could not save topic settings for chat %s (%s)",
                self.chat_id,
                type(error).__name__,
            )
            return False
        self.topic_settings = topics
        if modes is not None:
            self.chat_only_topics = modes
        return True
