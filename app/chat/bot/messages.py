"""Dispatch Telegram messages and callbacks."""

import logging
from urllib.error import HTTPError

from app.chat.group_join import start_reply
from app.chat.jobs_topic import display_text
from app.chat.panels import NEGATIVE, SETTINGS, STATUS, TAGGER, THRESHOLDS
from app.comfy import state
from app.comfy.api import ComfyError
from app.comfy.jobs import submitter_id
from app.comfy.models import checkpoints, load_workflow, selected_upscaler
from app.comfy.desktop import DESKTOP_TAGGER
from app.comfy.tagger import tag_workflow_configured, tagger_readiness
from app.messaging.telegram_api import reply_target, target
from app.messaging.telegram_api import request as telegram_request
from app.messaging.topic_sessions import positive_id
from app.paths import command as host_command
from app.translations import LANGUAGES
from app.workflow.diagnostics import generation_diagnostic
from app.workflow.prompts import build_workflow
from app.workflow.settings import NUMBERS, get_scale, set_size, workflow_size
from app.workflow.workflow_defaults import WorkflowStructureError


class Messages:
    def send_start_panel(self, message):
        heading, keyboard = self.language_view()
        if not message.get("sender_chat") and self.is_admin(
            message.get("from", {}).get("id")
        ):
            keyboard.append([self.launch_entry()])
        reply = start_reply(message)
        if "reply_parameters" in reply:
            reply["reply_parameters"]["allow_sending_without_reply"] = True
        sent = telegram_request(
            self.api,
            "sendMessage",
            {
                **reply,
                "text": heading,
                "reply_markup": {"inline_keyboard": keyboard},
            },
        )["result"]
        thread = sent.get("message_thread_id", reply.get("message_thread_id"))
        self.initial_gpu_panel = (thread, sent["message_id"])
        if self.room_of(message) == SETTINGS:
            self.remember(sent["message_id"])
        try:
            self.save_rooms(start_panel_pending=False)
        except OSError as error:
            logging.warning(
                "Could not save start panel delivery (%s)", type(error).__name__
            )
        else:
            self.start_panel_pending = False

    def handle_message(self, message, command, *, start_progress_id=None):
        sender = message.get("from") or {}
        user_id = sender.get("id")
        text, image = message.get("text", "").strip(), self.image_id(message)
        thread_id = message.get("message_thread_id")
        if self.is_jobs_topic(thread_id):
            return
        if not (text or image):
            return
        reply = start_reply(message) if command == "/start" else reply_target(message)
        setting_command = command in ("/settings", "/start", "/topic_settings")
        if (
            text
            and not setting_command
            and self.handle_filter_input(message, text, reply)
        ):
            return
        if command == "/tune":
            self.tuning.open(
                message.get("reply_to_message") or {},
                {} if message.get("sender_chat") else message.get("from") or {},
                reply,
                ("message", message["message_id"]),
            )
            return
        if (
            text
            and not setting_command
            and self.tuning.handle_input(message, text, reply)
        ):
            return
        if command == "/start" and self.initialized:
            if self.start_panel_pending:
                self.send_start_panel(message)
                return
            if self.room_of(message) == SETTINGS:
                self.remember(message["message_id"])
            admin = self.is_message_admin(message)
            fields = {"text": self.tr("already_started")}
            if admin and not message.get("sender_chat"):
                fields["reply_markup"] = {
                    "inline_keyboard": [[self.launch_entry("started:")]]
                }
            self.replace_panel(
                "started", target(message), fields, trigger=message if admin else None
            )
            return
        room = self.room_of(message)
        if room == SETTINGS and image:
            self.discard((self.setting_message_id(message, thread_id),))
            return
        writing_settings = (
            not image
            and not command
            and (
                room == NEGATIVE
                or (room == TAGGER and tag_workflow_configured())
                or (room == SETTINGS and user_id in self.asking)
            )
        )
        if writing_settings and not self.is_message_admin(message):
            return
        if room == SETTINGS:
            self.remember(message["message_id"])
        try:
            if command == "/topic_settings":
                self.show_topic_settings(message, reply)
                return
            if not setting_command and self.handle_topic_input(message, text, reply):
                return
            if image:
                if not tag_workflow_configured():
                    if state.desktop_mode():
                        key = tagger_readiness() or "setup_desktop_tagger_workflow"
                        notice = self.tr(key, option=DESKTOP_TAGGER)
                    else:
                        notice = self.tr(
                            "tagger_disabled", command=host_command("install")
                        )
                    telegram_request(
                        self.api,
                        "sendMessage",
                        {**reply, "text": notice},
                    )
                elif room not in (None, TAGGER):
                    telegram_request(
                        self.api,
                        "sendMessage",
                        {**reply, "text": self.tr("image_topic")},
                    )
                else:
                    self.queue_job(
                        reply,
                        self.describe_and_reply,
                        (image, self.tagging_threshold()),
                        owner=submitter_id(message),
                    )
            elif command:
                fields = {"text": self.tr("help")}
                if command == "/start" or (
                    command == "/settings"
                    and TAGGER not in self.rooms
                    and tag_workflow_configured()
                ):
                    try:
                        self.open_rooms()
                    except HTTPError as error:
                        if error.code not in (400, 403):
                            raise
                        telegram_request(
                            self.api,
                            "sendMessage",
                            {**reply, "text": self.tr("topic_permission")},
                        )
                        return
                if command == "/start":
                    if not self.initialize_generation_settings(
                        activate=True, start_progress_id=start_progress_id
                    ):
                        telegram_request(
                            self.api,
                            "sendMessage",
                            {**reply, "text": self.tr("settings_save_failed")},
                        )
                        return
                    self.note_topic_name(message)
                    self.send_start_panel(message)
                    return
                elif command == "/settings":
                    self.cancel_number_input(user_id)
                    self.show_settings(
                        message=message,
                        authorized=room == SETTINGS or self.is_message_admin(message),
                    )
                    return
                sent = telegram_request(self.api, "sendMessage", {**reply, **fields})[
                    "result"
                ]
                if room == SETTINGS:
                    self.remember(sent["message_id"], own=True)
            elif room == SETTINGS:
                self.handle_settings(text, user_id, message)
            elif room == NEGATIVE:
                self.handle_negative(text, message)
            elif room == TAGGER and tag_workflow_configured():
                self.handle_threshold(text, message)
            elif room == STATUS:
                self.show_status()
            else:
                original = None
                chat = message["chat"]
                if (
                    self.jobs_topics is not None
                    and self.initialized
                    and chat["id"] == self.chat_id
                    and chat.get("type") in ("group", "supergroup")
                    and chat.get("is_forum") is True
                    and positive_id(message.get("message_id"))
                    and positive_id(user_id)
                    and sender.get("is_bot") is False
                    and not any(
                        message.get(key)
                        for key in (
                            "is_automatic_forward",
                            "is_from_offline",
                        )
                    )
                    and not any(
                        key in message
                        for key in (
                            "sender_chat",
                            "forward_origin",
                            "via_bot",
                            "sender_business_bot",
                            "business_connection_id",
                        )
                    )
                ):
                    original = display_text(text)
                self.generate_from_message(
                    reply, text, thread_id, submitter_id(message), original=original
                )
        except (
            FileNotFoundError,
            KeyError,
            IndexError,
            StopIteration,
            TypeError,
            ValueError,
        ) as error:
            logging.error("Could not handle message (%s)", type(error).__name__)
            telegram_request(
                self.api, "sendMessage", {**reply, "text": self.tr("workflow_failed")}
            )

    def generate_from_message(self, reply, text, thread_id, owner, *, original=None):
        workflow = load_workflow()
        settings, topic_size = self.generation_settings_for(thread_id)
        try:
            self.apply_generation_settings(workflow, thread_id, settings, topic_size)
            self.queue_render(
                reply,
                build_workflow(workflow, text),
                fresh_prompt=True,
                owner=owner,
                display_prompt=original,
            )
        except WorkflowStructureError:
            diagnostic = generation_diagnostic(
                workflow,
                self.tr,
                needs_image_scale="size" in settings or bool(topic_size),
            )
            if not diagnostic:
                raise
            telegram_request(self.api, "sendMessage", {**reply, "text": diagnostic})

    def handle_callback(self, query):
        message = query["message"]
        data = query.get("data", "")
        keyboard = message.get("reply_markup", {}).get("inline_keyboard", [])
        present = any(
            button.get("callback_data") == data for row in keyboard for button in row
        )
        action, _, value = data.partition(":")
        if action == "cancel":
            self.handle_cancel(query, value)
            return
        if not present and action == "cover" and not message.get("photo"):
            future, progress = self.running.get(message["message_id"], (None, None))
            # A queued press can arrive with the keyboard Telegram shows now.
            present = (
                future is not None and not future.done() and progress.cover is not None
            )
        session = self.topic_sessions.sessions.get(message.get("message_thread_id"))
        if (
            present
            and session is not None
            and session.source_image is not None
            and action == "u"
        ):
            self.tuning.callback(query, value, session)
            return
        if present and session is None and action == "tune":
            self.tuning.answer(query)
            reply = reply_target(message)
            self.tuning.open(message, query["from"], reply, ("callback", query["id"]))
            return
        if present and session is None and action == "cover":
            self.handle_cover(query, value)
            return
        answer = {"callback_query_id": query["id"]}
        power_denied = False
        if (
            present
            and session is None
            and data in ("power:on", "power:off", "started:power:on")
        ):
            sender = query.get("from")
            user_id = sender.get("id") if isinstance(sender, dict) else None
            power_denied = (
                not positive_id(user_id)
                or sender.get("is_bot")
                or not self.is_owner(user_id)
            )
            if power_denied:
                answer["text"] = self.tr("power_owner_only")
        if action == "cover" and message.get("date") == 0:
            # Telegram no longer lets the bot read or change this message.
            answer["text"] = self.tr("cover_failed")
        try:
            telegram_request(self.api, "answerCallbackQuery", answer)
        except OSError:
            pass  # 按鈕按下太久才處理，Telegram 不再接受回應，動作照做
        if power_denied or not present:
            return
        if session is not None:
            if action == "s" and session.source_image is None:
                self.handle_topic_callback(query, value, session)
            return
        if action == "t":
            self.handle_topic_callback(query, value)
            return
        if action == "started":
            if not self.accepts_panel(message, "started"):
                return
            control, _, setting = value.partition(":")
            if control == "launch":
                self.handle_launch_profile(query, setting, prefix="started:")
            elif control == "power" and setting == "on":
                self.handle_power(setting)
            return
        if action == "power":
            legacy_launch = any(
                entry.get("callback_data", "").startswith("launch:")
                for row in keyboard
                for entry in row
            )
            with self.status_lock:
                if not legacy_launch and not self.accepts_panel(
                    message,
                    "status",
                    fallback=(
                        self.rooms.get(STATUS, {}).get("panel")
                        if self.room_of(message) == STATUS
                        else None
                    ),
                ):
                    return
                self.handle_power(value)
            return
        kind = {
            "filter": "settings",
            "menu": "settings",
            "ask": "settings",
            "model": "settings",
            "sampler": "settings",
            "size": "settings",
            "scale": "settings",
            "direct": "settings",
            "spoiler": "settings",
            "um": "settings",
            "negative": "negative",
            "threshold": "threshold",
        }.get(action)
        if action == "lang" and value.startswith("settings:"):
            kind = "settings"
        if kind and not self.accepts_panel(message, kind):
            return
        if action == "launch":
            self.handle_launch_profile(query, value)
            return
        if action == "filter":
            self.handle_filter_callback(query, value)
            return
        if (action, value) == ("menu", "main") and any(
            entry.get("callback_data") == f"filter:{self.chat_id:x}:edit"
            for row in keyboard
            for entry in row
        ):
            self.handle_filter_callback(query, f"{self.chat_id:x}:back")
            return
        changes_settings = action in (
            "ask",
            "model",
            "sampler",
            "size",
            "scale",
            "direct",
            "spoiler",
            "um",
            "threshold",
        )
        if changes_settings and not self.is_admin(query["from"].get("id")):
            return
        if (
            kind == "settings"
            and self.room_of(message) == SETTINGS
            and not self.panel_ids(message.get("message_thread_id"), "settings")
        ):
            self.remember(message["message_id"])
        if (changes_settings and action != "ask") or (
            action == "lang" and value.startswith("settings:")
        ):
            self.cancel_number_input(query["from"].get("id"))
        if action in ("original", "again", "again4", "hires"):
            try:
                path = self.image_file(message, value, strict=True)
            except ComfyError as error:
                telegram_request(
                    self.api,
                    "sendMessage",
                    {**reply_target(message), "text": self.tr(str(error))},
                )
            else:
                self.handle_image(action, message, path, query["from"].get("id"))
        elif action == "ask" and value in NUMBERS:
            self.ask(value, query["from"]["id"], message.get("message_thread_id"))
        elif action == "negative":
            self.show_negative(menu=message)
        elif (
            action == "threshold" and value in THRESHOLDS and tag_workflow_configured()
        ):
            saved = self.save_generation_settings(tag_threshold=float(value))
            self.edit(
                message["message_id"],
                *self.threshold_view("threshold" if saved else "settings_save_failed"),
            )
        elif action == "lang":
            settings = value.startswith("settings:")
            language = value.removeprefix("settings:")
            if language not in LANGUAGES:
                return
            changed = language != self.language
            self.language = language
            self.save_rooms()
            if changed and self.update_member_tag is not None:
                self.update_member_tag(self)
            if settings:
                heading, keyboard = self.settings_view()
            else:
                _, keyboard = self.language_view()
                heading = self.tr("help")
                if self.is_admin(query["from"].get("id")):
                    keyboard.append([self.launch_entry()])
            self.edit(
                message["message_id"],
                self.tr("language_saved") + "\n\n" + heading,
                keyboard,
            )
            if changed:
                self.refresh_commands()
        elif action == "um":
            if not self.tuning.own_message(message):
                return
            if value == "inherit":
                name = None
            elif not (name := selected_upscaler(value)):
                heading, keyboard = self.settings_view("upscale")
                self.edit(
                    message["message_id"],
                    self.tr("upscale_model_missing") + "\n\n" + heading,
                    keyboard,
                )
                return
            saved = self.save_generation_settings(upscale_model=name)
            heading, keyboard = self.settings_view("upscale")
            if not saved:
                heading = self.tr("settings_save_failed") + "\n\n" + heading
            self.edit(message["message_id"], heading, keyboard)
        elif action == "menu" and value == "language":
            self.edit(message["message_id"], *self.language_view(from_settings=True))
        elif action in (
            "menu",
            "model",
            "sampler",
            "size",
            "scale",
            "direct",
            "spoiler",
        ):
            if action != "menu":
                if action == "model":
                    name = checkpoints().get(value)
                    if name is None:  # 選單開著時檔案被刪掉
                        self.edit(message["message_id"], *self.settings_view("model"))
                        return
                    changes = {"ckpt_name": name}
                elif action == "sampler":
                    changes = {"sampler_name": value}
                elif action == "direct":
                    changes = {"direct": value == "on"}
                elif action == "spoiler":
                    changes = {"spoiler": value == "on"}
                else:
                    workflow = self.generation_workflow()
                    if action == "size":
                        width, height = map(int, value.split("x"))
                        scale = get_scale(workflow)
                    else:
                        width, height, _, _ = workflow_size(workflow)
                        scale = float(value)
                    set_size(workflow, width, height, scale)
                    changes = {"size": workflow_size(workflow)}
                if not self.save_generation_settings(**changes):
                    heading, keyboard = self.settings_view()
                    self.edit(
                        message["message_id"],
                        f"{self.tr('settings_save_failed')}\n\n{heading}",
                        keyboard,
                    )
                    return
            self.edit(
                message["message_id"],
                *self.settings_view(value if action == "menu" else "main"),
            )
