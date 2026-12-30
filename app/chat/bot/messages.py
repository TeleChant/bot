"""Dispatch Telegram messages and callbacks."""

import logging
from urllib.error import HTTPError

from app.chat.group_join import start_reply
from app.chat.panels import NEGATIVE, SETTINGS, STATUS, TAGGER, THRESHOLDS
from app.comfy.api import ComfyError
from app.comfy.jobs import submitter_id
from app.comfy.models import checkpoints, selected_upscaler
from app.comfy.tagger import tag_workflow_configured
from app.messaging.telegram_api import reply_target
from app.messaging.telegram_api import request as telegram_request
from app.paths import command as host_command
from app.translations import LANGUAGES
from app.workflow.prompts import build_workflow
from app.workflow.settings import NUMBERS, get_scale, set_size, workflow_size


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
        user_id = message.get("from", {}).get("id")
        text, image = message.get("text", "").strip(), self.image_id(message)
        thread_id = message.get("message_thread_id")
        if not (text or image):
            return
        reply = start_reply(message) if command == "/start" else reply_target(message)
        if text and self.handle_filter_input(message, text, reply):
            return
        if command == "/tune":
            self.tuning.open(
                message.get("reply_to_message") or {},
                {} if message.get("sender_chat") else message.get("from") or {},
                reply,
                ("message", message["message_id"]),
            )
            return
        if text and self.tuning.handle_input(message, text, reply):
            return
        if command == "/start" and self.initialized:
            if self.start_panel_pending:
                self.send_start_panel(message)
                return
            fields = {"text": self.tr("already_started")}
            if not message.get("sender_chat") and self.is_admin(user_id):
                fields["reply_markup"] = {"inline_keyboard": [[self.launch_entry()]]}
            telegram_request(
                self.api,
                "sendMessage",
                {**reply, **fields},
            )
            return
        room = self.room_of(message)
        if room == SETTINGS and image:
            try:
                telegram_request(
                    self.api,
                    "deleteMessage",
                    {"chat_id": self.chat_id, "message_id": message["message_id"]},
                    timeout=5,
                )
            except OSError as error:
                logging.warning(
                    "Could not delete image in settings (%s)", type(error).__name__
                )
            return
        writing_settings = (
            not image
            and not command
            and (
                room == NEGATIVE
                or (room == TAGGER and tag_workflow_configured())
                or (
                    room == SETTINGS
                    and self.asking is not None
                    and self.asking[1] == user_id
                )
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
            if self.handle_topic_input(message, text, reply):
                return
            if image:
                if not tag_workflow_configured():
                    telegram_request(
                        self.api,
                        "sendMessage",
                        {
                            **reply,
                            "text": self.tr(
                                "tagger_disabled", command=host_command("install")
                            ),
                        },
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
                    if self.asking is not None and self.asking[1] == user_id:
                        self.asking = None
                    if room == SETTINGS and self.asking is None:
                        self.show_settings()
                        return
                    heading, keyboard = self.settings_view()
                    fields = {
                        "text": heading,
                        "reply_markup": {"inline_keyboard": keyboard},
                    }
                sent = telegram_request(self.api, "sendMessage", {**reply, **fields})[
                    "result"
                ]
                if room == SETTINGS:
                    self.remember(sent["message_id"])
            elif room == SETTINGS:
                self.handle_settings(text, user_id)
            elif room == NEGATIVE:
                self.handle_negative(text)
            elif room == TAGGER and tag_workflow_configured():
                self.handle_threshold(text)
            elif room == STATUS:
                self.show_status()
            else:
                self.queue_render(
                    reply,
                    build_workflow(self.generation_workflow(thread_id), text),
                    fresh_prompt=True,
                    owner=submitter_id(message),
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

    def handle_callback(self, query):
        message = query["message"]
        data = query.get("data", "")
        keyboard = message.get("reply_markup", {}).get("inline_keyboard", [])
        present = any(
            button.get("callback_data") == data for row in keyboard for button in row
        )
        action, _, value = data.partition(":")
        if not present and action in ("cancel", "cover") and not message.get("photo"):
            future, progress = self.running.get(message["message_id"], (None, None))
            # A queued press can arrive with the keyboard Telegram shows now.
            present = (
                future is not None
                and not future.done()
                and (action == "cancel" or progress.cover is not None)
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
        if action == "cover" and message.get("date") == 0:
            # Telegram no longer lets the bot read or change this message.
            answer["text"] = self.tr("cover_failed")
        denied = (
            present
            and action == "cancel"
            and self.cancel_denied(message["message_id"], query["from"].get("id"))
        )
        if denied:
            answer["text"] = self.tr("cancel_denied")
        try:
            telegram_request(self.api, "answerCallbackQuery", answer)
        except OSError:
            pass  # 按鈕按下太久才處理，Telegram 不再接受回應，動作照做
        if not present or denied:
            return
        if session is not None:
            if action == "s" and session.source_image is None:
                self.handle_topic_callback(query, value, session)
            return
        if action == "t":
            self.handle_topic_callback(query, value)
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
        ) or (action == "power" and value in ("on", "off"))
        if changes_settings and not self.is_admin(query["from"].get("id")):
            return
        if self.room_of(message) == SETTINGS:
            self.remember(message["message_id"])  # 改版前送出的選單也一併納入清除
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
        elif action == "cancel":
            self.cancel(message["message_id"])
        elif action == "ask" and value in NUMBERS:
            self.ask(value, query["from"]["id"])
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
        elif action == "power":
            self.handle_power(value)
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
                self.asking = None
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
