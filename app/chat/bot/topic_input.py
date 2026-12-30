"""Handle per-topic settings callbacks and input."""

import html

from app.chat.panels import TOPIC_CONTROLS, TOPIC_FIELDS, TopicInput
from app.comfy.models import checkpoints, selected_upscaler
from app.messaging.limits import COPY_TEXT_LIMIT
from app.messaging.telegram_api import force_reply, target
from app.messaging.telegram_api import request as telegram_request
from app.translations import LANGUAGES, translate
from app.workflow.prompts import tidy_prompt
from app.workflow.settings import NUMBERS


class TopicInputs:
    def handle_topic_callback(self, query, data, session=None):
        message = query["message"]
        user = query["from"]
        user_id = user.get("id")
        if session is not None and (
            session.owner != user_id
            or session.panel != message["message_id"]
            or not self.topic_sessions.usable(session)
        ):
            return
        thread_id = (
            session.source if session is not None else message.get("message_thread_id")
        )
        if type(thread_id) is not int:
            return
        workspace = session.workspace if session is not None else None
        view_thread = thread_id if workspace is None else workspace
        scope = f"{self.chat_id:x}:{view_thread:x}:"
        if not data.startswith(scope):
            return
        action, _, value = data.removeprefix(scope).partition(":")
        page = "main"
        note = ""
        if action == "close" and not value and session is not None:
            if self.topic_sessions.close(session):
                self.topic_inputs = {
                    key: pending
                    for key, pending in self.topic_inputs.items()
                    if pending.panel != session.panel
                }
            return
        if not self.is_settings_topic(thread_id):
            return
        chat_only = thread_id in self.chat_only_topics
        if chat_only:
            if not self.is_admin(user_id):
                return
            if action != "chat_mode":
                self.refresh_topic_settings_panel(
                    message["message_id"], thread_id, workspace=workspace
                )
                return
        if any(
            pending.panel == message["message_id"] and pending.updating
            for pending in self.topic_inputs.values()
        ):
            return

        def record_activity():
            return session is None or self.topic_sessions.record_activity(session)

        if action == "menu":
            menu, _, menu_page = value.partition(":")
            if value not in (
                "main",
                "model",
                "sampler",
                "size",
                "scale",
                "upscale",
                "inherit",
                "negative",
            ) and not (
                menu in ("sampler", "upscale")
                and menu_page.isascii()
                and menu_page.isdecimal()
            ):
                return
            if not record_activity():
                return
            page = value
        elif action == "negative" and value == "show":
            negative = self.get_default_negative(thread_id=thread_id)
            if len(negative) > COPY_TEXT_LIMIT and record_activity():
                self.reply_topic_negative(message, negative)
            return
        elif not chat_only and not self.is_admin(user_id):
            return
        elif action == "ask":
            value, separator, version = value.partition(":")
            if value == "negative":
                field, text = value, self.tr("topic_negative_edit")
            elif value in NUMBERS:
                _, field, _, low, high, hint = NUMBERS[value]
                text = self.tr(
                    "ask_number",
                    name=self.topic_field_label(field),
                    low=low,
                    high=high,
                    hint=hint,
                )
            else:
                return
            if (session is not None or separator) and version != self.topic_version(
                thread_id, field
            ):
                return
            if not record_activity():
                return
            if username := user.get("username"):
                mention = html.escape(f"@{username}")
            else:
                name = html.escape(user.get("first_name") or str(user_id))
                mention = f'<a href="tg://user?id={user_id}">{name}</a>'
            result = telegram_request(
                self.api,
                "sendMessage",
                {
                    **target(message),
                    "text": f"{self.tr('topic_input_title')}\n{mention}\n{html.escape(text)}",
                    "parse_mode": "HTML",
                    "reply_markup": force_reply(selective=True),
                },
            )["result"]
            self.topic_inputs = {
                key: pending
                for key, pending in self.topic_inputs.items()
                if (pending.source, pending.owner) != (thread_id, user_id)
            }
            self.topic_inputs[result["message_id"]] = TopicInput(
                thread_id,
                user_id,
                field,
                self.topic_version(thread_id, field),
                message["message_id"],
                message["message_thread_id"],
            )
            return
        else:
            settings = self.topic_overrides(thread_id).copy()
            chat_mode = None
            if action in TOPIC_CONTROLS or action == "inherit":
                value, _, version = value.rpartition(":")
                field = value if action == "inherit" else TOPIC_CONTROLS[action]
                if action == "inherit" and field != "all" and field not in TOPIC_FIELDS:
                    return
                if field == "negative":
                    page = "negative"
                elif field == "upscale_model":
                    page = "upscale"
                if version != self.topic_version(thread_id, field):
                    if page == "main" and action == "inherit":
                        page = "inherit"
                    fields = self.topic_settings_view(
                        thread_id, page, workspace=workspace
                    )
                    self.edit(
                        message["message_id"],
                        self.tr("topic_settings_changed") + "\n\n" + fields["text"],
                        fields["reply_markup"]["inline_keyboard"],
                    )
                    return
            if action == "inherit":
                if value == "all":
                    if not settings:
                        return
                    settings.clear()
                    field = None
                else:
                    if value not in settings:
                        return
                    settings.pop(value)
            elif action == "model":
                if name := checkpoints().get(value):
                    settings[field] = name
                else:
                    fields = self.topic_settings_view(
                        thread_id, "model", workspace=workspace
                    )
                    self.edit(
                        message["message_id"],
                        fields["text"],
                        fields["reply_markup"]["inline_keyboard"],
                    )
                    return
            elif action == "um":
                if name := selected_upscaler(value):
                    settings[field] = name
                else:
                    fields = self.topic_settings_view(
                        thread_id, "upscale", workspace=workspace
                    )
                    self.edit(
                        message["message_id"],
                        self.tr("upscale_model_missing") + "\n\n" + fields["text"],
                        fields["reply_markup"]["inline_keyboard"],
                    )
                    return
            elif action == "size":
                settings[field] = [int(side) for side in value.split("x")]
            elif action == "scale":
                settings[field] = float(value)
            elif action == "sampler":
                settings[field] = value
            elif action in ("direct", "spoiler") and value in ("on", "off"):
                settings[field] = value == "on"
            elif action == "clear" and value == "negative":
                settings[field] = ""
            elif action == "chat_mode" and value in ("on", "off"):
                chat_mode = value == "on"
                if chat_mode == chat_only:
                    return
            else:
                return
            if not record_activity():
                return
            if not self.save_topic_settings(
                thread_id, settings, field, chat_mode=chat_mode
            ):
                error = (
                    "settings_save_failed" if chat_mode is None else "chat_save_failed"
                )
                note = self.tr(error) + "\n\n"
        fields = self.topic_settings_view(thread_id, page, workspace=workspace)
        self.edit(
            message["message_id"],
            note + fields["text"],
            fields["reply_markup"]["inline_keyboard"],
        )

    def handle_topic_input(self, message, text, reply, session=None):
        original = message.get("reply_to_message", {})
        prompt_id = original.get("message_id")
        pending = self.topic_inputs.get(prompt_id)
        if pending is None:
            # A completed or replaced editor reply must not become an image prompt.
            heading = original.get("text", "").partition("\n")[0]
            stale = original.get("from", {}).get("is_bot") and any(
                heading == translate(language, "topic_input_title")
                for language in LANGUAGES
            )
            if stale:
                telegram_request(
                    self.api,
                    "sendMessage",
                    {**reply, "text": self.tr("topic_settings_changed")},
                )
            return bool(stale)
        thread_id, user_id, field = pending.source, pending.owner, pending.field
        if (
            message.get("from", {}).get("id") != user_id
            or message.get("message_thread_id") != pending.destination
            or message.get("sender_chat")
            or (self.bot_id is not None and not self.tuning.own_message(original))
            or (
                session is not None
                and (
                    session.source != thread_id
                    or session.owner != user_id
                    or session.panel != pending.panel
                    or not self.topic_sessions.usable(session)
                )
            )
            or not self.is_settings_topic(thread_id)
            or not self.is_message_admin(message)
        ):
            telegram_request(
                self.api,
                "sendMessage",
                {**reply, "text": self.tr("topic_input_denied")},
            )
            return True
        if thread_id in self.chat_only_topics:
            self.topic_inputs.pop(prompt_id)
            self.refresh_topic_settings_panel(
                pending.panel,
                thread_id,
                workspace=session.workspace if session is not None else None,
            )
            return True
        if pending.version != self.topic_version(thread_id, field):
            self.topic_inputs.pop(prompt_id)
            telegram_request(
                self.api,
                "sendMessage",
                {**reply, "text": self.tr("topic_settings_changed")},
            )
            return True
        if pending.updating:
            self.tuning.send(reply, "tune_panel_retry")
            return True
        if field == "negative":
            value = "" if text == "-" else tidy_prompt(text)
            if not value and text != "-":
                telegram_request(
                    self.api,
                    "sendMessage",
                    {**reply, "text": self.tr("topic_negative_edit")},
                )
                return True
        else:
            _, _, kind, low, high, _ = next(
                entry for entry in NUMBERS.values() if entry[1] == field
            )
            try:
                value = kind(text)
            except ValueError:
                value = None
            if value is None or not low <= value <= high:
                telegram_request(
                    self.api, "sendMessage", {**reply, "text": self.tr("bad_number")}
                )
                return True
        settings = self.topic_overrides(thread_id)
        if pending.saved and settings[field] != value:
            self.tuning.send(reply, "topic_input_panel_retry")
            return True
        if session is not None and not self.topic_sessions.record_activity(session):
            self.tuning.send(reply, "topic_input_retry")
            return True
        if not pending.saved and not self.save_topic_settings(
            thread_id, {**settings, field: value}, field
        ):
            self.tuning.send(reply, "settings_save_failed")
            return True
        pending.saved = pending.updating = True
        pending.version = self.topic_version(thread_id, field)

        def current():
            return (
                self.topic_inputs.get(prompt_id) is pending
                and pending.version == self.topic_version(thread_id, field)
                and self.is_settings_topic(thread_id)
                and (session is None or self.topic_sessions.usable(session))
            )

        def panel():
            card = self.topic_settings_view(
                thread_id,
                "negative" if field == "negative" else "main",
                workspace=session.workspace if session is not None else None,
            )
            if thread_id not in self.chat_only_topics:
                note = self.input_confirmation(self.topic_field_label(field), value)
                card["text"] = note + "\n\n" + card["text"]
            return {"chat_id": self.chat_id, "message_id": pending.panel, **card}

        def failed():
            pending.updating = False
            if self.topic_inputs.get(prompt_id) is pending and (
                session is None or self.topic_sessions.usable(session)
            ):
                self.tuning.send(
                    reply,
                    (
                        "topic_input_panel_retry"
                        if current()
                        else "topic_settings_changed"
                    ),
                )

        def delivered(result):
            if not result or not current():
                failed()
                return
            del self.topic_inputs[prompt_id]
            self.clean_input(prompt_id, message)

        self.tuning.request(
            "editMessageText",
            panel,
            valid=current,
            success=delivered,
            failure=failed,
            retry_gateway=True,
        )
        return True
