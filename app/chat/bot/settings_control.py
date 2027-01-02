"""Manage the group's Settings topic, retired entries, and reply requests."""

import html
import io
import logging
import time
from dataclasses import dataclass
from urllib.error import HTTPError

from app.chat.bot.panel_messages import REQUEST_ERRORS
from app.chat.panels import NEGATIVE, SETTINGS, TAGGER, THRESHOLDS
from app.comfy import state
from app.comfy.desktop import DESKTOP_TAGGER
from app.comfy.jobs import submitter_id
from app.comfy.tagger import tag_workflow_configured, tagger_readiness
from app.messaging.errors import RequestNotSent
from app.messaging.limits import COPY_TEXT_LIMIT
from app.messaging.telegram_api import (
    button,
    copy_button,
    force_reply,
    reply_target,
    telegram_error,
)
from app.messaging.telegram_api import request as telegram_request
from app.messaging.topic_sessions import forum_link, positive_id
from app.paths import command as host_command
from app.translations import LANGUAGES, translate
from app.workflow.prompts import tidy_prompt
from app.workflow.settings import NUMBERS

INPUT_LIFETIME = 300
CREATE_PROOF_WINDOW = 60
LEGACY_PANELS = {NEGATIVE: "negative", TAGGER: "threshold"}


def load_settings_control(saved):
    record = saved.get("settings_control")
    if not isinstance(record, dict):
        return {}
    control = {}
    if record.get("creating") is True:
        control["creating"] = True
        for key in ("create_started", "create_after"):
            if positive_id(record.get(key)):
                control[key] = record[key]
    retired = record.get("retired")
    if isinstance(retired, list):
        control["retired"] = list(
            dict.fromkeys(item for item in retired if positive_id(item))
        )
    redirects = record.get("redirects")
    if isinstance(redirects, dict):
        control["redirects"] = {
            kind: state
            for kind, state in redirects.items()
            if kind in LEGACY_PANELS and (positive_id(state) or state == "pending")
        }
    return control


def definitely_rejected(error):
    return isinstance(error, RequestNotSent) or (
        isinstance(error, HTTPError) and 400 <= error.code < 500 and error.code != 408
    )


@dataclass(frozen=True)
class SettingsInput:
    kind: str
    prompt: int
    thread: int
    expires: float


class SettingsControl:
    def settings_thread(self):
        thread = self.rooms.get(SETTINGS, {}).get("thread")
        if (
            positive_id(thread)
            and thread > 1
            and thread not in self.settings_control.get("retired", ())
        ):
            return thread

    def is_control_topic(self, thread):
        return positive_id(thread) and (
            thread in self.settings_control.get("retired", ())
            or any(
                self.rooms.get(name, {}).get("thread") == thread
                for name in (SETTINGS, NEGATIVE, TAGGER)
            )
        )

    def save_settings_control(self, *, room=None, **changes):
        previous = self.settings_control
        previous_room = self.rooms.get(SETTINGS)
        self.settings_control = {**previous, **changes}
        if changes.get("creating") is False:
            self.settings_control.pop("create_started", None)
            self.settings_control.pop("create_after", None)
        if room is not None:
            self.rooms[SETTINGS] = room
        try:
            self.save_rooms()
        except OSError:
            self.settings_control = previous
            if previous_room is None:
                self.rooms.pop(SETTINGS, None)
            else:
                self.rooms[SETTINGS] = previous_room
            raise

    def recover_settings_topic(self, message):
        original = message.get("reply_to_message") or {}
        created = original.get("forum_topic_created")
        thread = message.get("message_thread_id")
        started = self.settings_control.get("create_started")
        date = original.get("date")
        reply_date = message.get("date")
        color = created.get("icon_color") if isinstance(created, dict) else None
        if (
            not positive_id(started)
            or not positive_id(date)
            or not positive_id(reply_date)
            or not started <= date <= min(started + CREATE_PROOF_WINDOW, reply_date)
            or not positive_id(thread)
            or thread <= max(1, self.settings_control.get("create_after", 0))
            or self.setting_message_id(original, thread) != thread
            or not (reply_id := self.setting_message_id(message, thread))
            or reply_id <= thread
            or original.get("is_topic_message") is not True
            or not positive_id(self.bot_id)
            or not self.tuning.own_message(original)
            or (original.get("from") or {}).get("is_bot") is not True
            or any(
                key in item
                for item in (message, original)
                for key in (
                    "forward_origin",
                    "external_reply",
                    "is_automatic_forward",
                    "sender_chat",
                )
            )
            or not isinstance(created, dict)
            or created.get("name") != SETTINGS
            or created.get("is_name_implicit")
            or type(color) is not int
            or not 0 <= color <= 0xFFFFFF
            or self.is_control_topic(thread)
            or self.is_jobs_topic(thread)
            or not self.topic_sessions.ready()
            or thread in self.topic_sessions.sessions
            or any(source == thread for source, _ in self.topic_panels)
            or thread in self.chat_only_topics
            or str(thread) in self.topic_settings
            or self.topic_names.get(thread, SETTINGS) != SETTINGS
            or any(room["thread"] == thread for room in self.rooms.values())
        ):
            return "settings_setup_uncertain"
        sender = message.get("from") or {}
        if (
            not positive_id(sender.get("id"))
            or sender.get("is_bot")
            or not self.is_admin(sender["id"])
        ):
            return "group_activation_denied"
        self.confirm_settings_topic(thread)
        return None

    def confirm_settings_topic(self, thread):
        room = {**self.rooms.get(SETTINGS, {}), "thread": thread}
        self.save_settings_control(room=room, creating=False)

    def create_settings_topic(self, message):
        if not self.is_message_admin(message):
            return "group_activation_denied"
        # Persist the intent before Telegram can create a topic. An unconfirmed
        # response leaves the intent in place across restarts.
        message_id = message.get("message_id")
        self.save_settings_control(
            creating=True,
            create_started=int(time.time()),
            create_after=message_id if positive_id(message_id) else 0,
        )
        try:
            result = telegram_request(
                self.api,
                "createForumTopic",
                {"chat_id": self.chat_id, "name": SETTINGS},
                timeout=5,
            )["result"]
            thread = result["message_thread_id"]
            if not positive_id(thread) or thread == 1 or self.is_control_topic(thread):
                raise ValueError("Unexpected Settings topic ID")
        except REQUEST_ERRORS as error:
            if definitely_rejected(error):
                self.save_settings_control(creating=False)
                if isinstance(error, HTTPError) and error.code == 429:
                    raise
                if isinstance(error, HTTPError):
                    error.close()
                return "settings_setup_retry"
            if isinstance(error, HTTPError):
                error.close()
            return "settings_setup_uncertain"
        self.confirm_settings_topic(thread)
        return None

    def controls_view(self):
        return self.tr("settings"), [
            [button(self.tr(label), f"menu:{page}")]
            for label, page in (
                ("settings_page", "main"),
                ("negative", "negative"),
                ("settings_tagger", "tagger"),
            )
        ]

    def changed_panel(self, panel, fields, *, redirect=False):
        """Return whether Telegram still has this exact Bot message."""
        try:
            telegram_request(
                self.api,
                "editMessageText",
                {"chat_id": self.chat_id, "message_id": panel, **fields},
                timeout=5,
            )
        except HTTPError as error:
            if error.code == 400:
                with error:
                    description, _ = telegram_error(error)
                if "message is not modified" in description:
                    return True
                if "message to edit not found" in description or (
                    redirect and "message can't be edited" in description
                ):
                    return False
            raise
        return True

    def publish_settings_panel(self, thread):
        text, keyboard = self.controls_view()
        fields = {"text": text, "reply_markup": {"inline_keyboard": keyboard}}
        panel = self.current_panel(thread, "settings")
        if panel is not None and self.changed_panel(panel, fields):
            return True
        try:
            result = telegram_request(
                self.api,
                "sendMessage",
                {**self.room_target(SETTINGS), **fields},
                timeout=5,
            )["result"]
        except HTTPError as error:
            if error.code == 400:
                with error:
                    body = io.BytesIO(error.read() if error.fp is not None else b"")
                error = HTTPError(error.url, error.code, error.msg, error.headers, body)
                description, _ = telegram_error(error)
                if (
                    "thread not found" in description
                    or "topic_id_invalid" in description
                ):
                    error.close()
                    return False
                body.seek(0)
            error.activation_panel = True
            raise error from None
        panel = self.sent_panel_id(result, thread)
        self.panel_messages[thread, "settings"] = (panel,)
        return True

    def check_settings_panel(self, thread):
        if self.publish_settings_panel(thread):
            return True
        self.save_settings_control(
            retired=[*self.settings_control.get("retired", ()), thread]
        )
        return False

    def settings_link(self):
        return forum_link(self.chat_id, self.settings_thread())

    def settings_notice(self, link):
        return {
            "text": self.tr("settings_redirect", link=link),
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": self.tr("settings_command"), "url": link}]
                ]
            },
        }

    def open_settings(self, message, *, activating=False):
        with self.settings_lock:
            problem = None
            try:
                thread = self.settings_thread()
                if thread is None or not self.check_settings_panel(thread):
                    original = message.get("reply_to_message") or {}
                    if self.settings_control.get("creating"):
                        problem = (
                            "settings_setup_uncertain"
                            if activating
                            else self.recover_settings_topic(message)
                        )
                    elif not activating and (
                        "forum_topic_created" in original
                        or any(
                            key in message
                            for key in (
                                "external_reply",
                                "forward_origin",
                                "is_automatic_forward",
                            )
                        )
                    ):
                        problem = "settings_setup_retry"
                    else:
                        problem = self.create_settings_topic(message)
                    if problem is None and not activating and not self.initialized:
                        problem = "settings_setup_recovered"
                    if problem is None and not self.check_settings_panel(
                        self.settings_thread()
                    ):
                        problem = "settings_setup_retry"
                if problem is None:
                    self.save_rooms()
                    if not activating:
                        self.redirect_old_settings()
                    if (
                        not activating
                        and message.get("message_thread_id") != self.settings_thread()
                    ):
                        if link := self.settings_link():
                            telegram_request(
                                self.api,
                                "sendMessage",
                                {**reply_target(message), **self.settings_notice(link)},
                                timeout=5,
                            )
                    return True
            except REQUEST_ERRORS as error:
                if activating and isinstance(error, HTTPError):
                    raise
                if isinstance(error, HTTPError):
                    error.close()
                logging.warning(
                    "Could not open group Settings (%s)", type(error).__name__
                )
                problem = "settings_setup_retry"
            if "message_id" in message:
                if activating and problem == "settings_setup_retry":
                    problem = "setup_try_start_again"
                self.tuning.send(reply_target(message), problem)
            return False

    def redirect_old_settings(self, message=None):
        link = self.settings_link()
        if not link:
            return
        for name, kind in LEGACY_PANELS.items():
            thread = self.rooms.get(name, {}).get("thread")
            if not positive_id(thread) or thread == self.settings_thread():
                continue
            redirects = self.settings_control.get("redirects", {})
            tracked = redirects.get(name)
            panel = (
                tracked if positive_id(tracked) else self.current_panel(thread, kind)
            )
            if (
                panel is None
                and message is not None
                and message.get("message_thread_id") == thread
                and self.tuning.own_message(message)
            ):
                panel = self.setting_message_id(message, thread)
            attempted_send = False
            try:
                fields = self.settings_notice(link)
                if panel is not None and self.changed_panel(
                    panel, fields, redirect=True
                ):
                    if tracked != panel:
                        self.save_settings_control(redirects={**redirects, name: panel})
                    continue
                if tracked == "pending":
                    continue
                self.save_settings_control(redirects={**redirects, name: "pending"})
                attempted_send = True
                result = telegram_request(
                    self.api,
                    "sendMessage",
                    {"chat_id": self.chat_id, "message_thread_id": thread, **fields},
                    timeout=5,
                )["result"]
                self.save_settings_control(
                    redirects={**redirects, name: self.sent_panel_id(result, thread)}
                )
            except REQUEST_ERRORS as error:
                if isinstance(error, HTTPError):
                    error.close()
                if attempted_send and definitely_rejected(error):
                    try:
                        self.save_settings_control(redirects=redirects)
                    except OSError:
                        pass
                logging.warning(
                    "Could not update a retired Settings entry (%s)",
                    type(error).__name__,
                )

    def tagger_unavailable(self):
        if state.desktop_mode():
            key = tagger_readiness() or "setup_desktop_tagger_workflow"
            return self.tr(key, option=DESKTOP_TAGGER)
        return self.tr("tagger_disabled", command=host_command("install"))

    def group_negative_view(self):
        negative = self.get_default_negative()
        source = (
            "settings_negative_inherited"
            if self.default_negative is None
            else "settings_negative_cleared" if self.default_negative == "" else None
        )
        preview = negative[:COPY_TEXT_LIMIT] + (
            "…" if len(negative) > COPY_TEXT_LIMIT else ""
        )
        heading = self.tr("negative")
        if source:
            heading += "\n" + self.tr(source)
        text = f"{heading}\n\n{preview or self.tr('none')}"
        keyboard = []
        if 0 < len(negative) <= COPY_TEXT_LIMIT:
            keyboard.append([copy_button(self.tr("negative_show"), negative)])
        elif negative:
            keyboard.append([button(self.tr("negative_show"), "group-negative:show")])
        keyboard.append(
            [
                button(self.tr("settings_edit"), "group-negative:edit"),
                button(self.tr("settings_clear"), "group-negative:clear"),
            ]
        )
        keyboard.append([button(self.tr("back"), "menu:controls")])
        return text, keyboard

    def group_tagger_view(self, note="threshold"):
        if tag_workflow_configured():
            text, keyboard = self.threshold_view(note)
            keyboard.append(
                [button(self.tr("settings_edit"), "group-tagger:threshold")]
            )
            keyboard.append([button(self.tr("settings_tag_image"), "group-tagger:tag")])
        else:
            text, keyboard = self.tagger_unavailable(), []
        keyboard.append([button(self.tr("back"), "menu:controls")])
        return f"{self.tr('settings_tagger')}\n\n{text}", keyboard

    def request_settings_input(self, user, kind, *, suggestion=None):
        with self.settings_lock:
            self.send_settings_input(user, kind, suggestion)

    def send_settings_input(self, user, kind, suggestion):
        thread = self.settings_thread()
        user_id = user.get("id")
        if thread is None or not positive_id(user_id) or user.get("is_bot"):
            return
        if kind in NUMBERS:
            _, _, _, low, high, hint = NUMBERS[kind]
            label = self.tr("batch_size") if kind == "batch_size" else kind
            instruction = self.tr(
                "ask_number", name=label, low=low, high=high, hint=hint
            )
        else:
            instruction = self.tr(
                {
                    "negative": "negative_edit",
                    "clear": "settings_clear_reply",
                    "threshold": "settings_threshold_reply",
                    "tag": "settings_tag_reply",
                }[kind]
            )
        name = html.escape(user.get("first_name") or str(user_id))
        result = telegram_request(
            self.api,
            "sendMessage",
            {
                **self.room_target(SETTINGS),
                "text": f"{self.tr('settings_input_title')}\n<a href=\"tg://user?id={user_id}\">{name}</a>\n{html.escape(instruction)}",
                "parse_mode": "HTML",
                "reply_markup": force_reply(selective=True, placeholder=suggestion),
            },
            timeout=5,
        )["result"]
        prompt = self.sent_panel_id(result, thread)
        now = time.monotonic()
        previous = self.settings_inputs.get(user_id)
        self.settings_inputs = {
            owner: pending
            for owner, pending in self.settings_inputs.items()
            if pending.expires > now
        }
        self.settings_inputs[user_id] = SettingsInput(
            kind, prompt, thread, now + INPUT_LIFETIME
        )
        if previous is not None and previous.prompt != prompt:
            self.discard(bot_ids=(previous.prompt,))

    def is_settings_reply(self, message):
        original = message.get("reply_to_message") or {}
        if not self.tuning.own_message(original):
            return False
        heading = original.get("text", "").partition("\n")[0]
        return any(
            heading == translate(language, "settings_input_title")
            for language in LANGUAGES
        )

    def handle_settings_input(self, message, text, image, reply):
        sender = message.get("from") or {}
        user_id = sender.get("id")
        original = message.get("reply_to_message") or {}
        thread = self.settings_thread()
        if (
            not positive_id(user_id)
            or sender.get("is_bot")
            or message.get("sender_chat")
            or thread is None
            or not self.setting_message_id(message, thread)
            or not self.setting_message_id(original, thread)
            or not self.tuning.own_message(original)
        ):
            return
        with self.settings_lock:
            pending = self.settings_inputs.get(user_id)
            if (
                pending is None
                or pending.thread != thread
                or pending.prompt != original["message_id"]
                or pending.expires <= time.monotonic()
            ):
                return
            kind = pending.kind
            if kind == "tag":
                if not image:
                    return
            elif not text or image:
                return
            elif not self.is_admin(user_id):
                del self.settings_inputs[user_id]
                self.tuning.send(reply, "topic_input_denied")
                return

            if kind in ("negative", "clear"):
                value = "" if text == "-" else tidy_prompt(text)
                if (kind == "clear" or not value) and text != "-":
                    self.tuning.send(
                        reply,
                        "settings_clear_reply" if kind == "clear" else "negative_edit",
                    )
                    return
            elif kind != "tag":
                _, field, parse, low, high, _ = (
                    NUMBERS[kind]
                    if kind in NUMBERS
                    else (None, "tag_threshold", float, 0.05, 1, None)
                )
                try:
                    value = parse(text)
                except ValueError:
                    value = None
                if value is None or not low <= value <= high:
                    self.tuning.send(reply, "bad_number")
                    return
                if kind == "threshold" and not tag_workflow_configured():
                    return

            del self.settings_inputs[user_id]
            panel = self.current_panel(thread, "settings")
            if kind == "tag":
                if not tag_workflow_configured():
                    telegram_request(
                        self.api,
                        "sendMessage",
                        {**reply, "text": self.tagger_unavailable()},
                        timeout=5,
                    )
                else:
                    reply["reply_parameters"]["allow_sending_without_reply"] = True
                    self.queue_job(
                        reply,
                        self.describe_and_reply,
                        (image, self.tagging_threshold()),
                        owner=submitter_id(message),
                    )
            elif kind in ("negative", "clear"):
                saved = self.save_group_negative(value)
                text, keyboard = self.group_negative_view()
                if panel is not None:
                    self.edit(
                        panel,
                        f"{self.tr('negative_saved' if saved else 'negative_save_failed')}\n\n{text}",
                        keyboard,
                    )
                if not saved:
                    return
            else:
                saved = self.save_generation_settings(**{field: value})
                if kind == "threshold":
                    text, keyboard = self.group_tagger_view(
                        "threshold_saved" if saved else "settings_save_failed"
                    )
                else:
                    label = self.tr("batch_size") if kind == "batch_size" else kind
                    note = (
                        self.tr("number_saved", name=label, value=value)
                        if saved
                        else self.tr("settings_save_failed")
                    )
                    text, keyboard = self.settings_view()
                    text = f"{note}\n\n{text}"
                if panel is not None:
                    self.edit(panel, text, keyboard)
                if not saved:
                    return
            self.discard((message["message_id"],), bot_ids=(pending.prompt,))

    def save_group_negative(self, value):
        try:
            self.save_rooms(default_negative=value)
        except OSError as error:
            logging.warning(
                "Could not save the group negative prompt (%s)", type(error).__name__
            )
            return False
        self.default_negative = value
        return True

    def handle_settings_page(self, query, action, value):
        message, user = query["message"], query["from"]
        panel = message["message_id"]
        if (action, value) == ("menu", "controls"):
            self.edit(panel, *self.controls_view())
        elif (action, value) == ("menu", "negative"):
            self.edit(panel, *self.group_negative_view())
        elif (action, value) == ("menu", "tagger"):
            self.edit(panel, *self.group_tagger_view())
        elif action == "group-negative":
            if value == "show":
                self.reply_topic_negative(message, self.get_default_negative())
            elif value in ("edit", "clear") and self.is_admin(user.get("id")):
                self.request_settings_input(
                    user, "negative" if value == "edit" else value
                )
        elif action == "group-tagger":
            if not tag_workflow_configured():
                self.edit(panel, *self.group_tagger_view())
            elif (
                value == "tag" or value == "threshold" and self.is_admin(user.get("id"))
            ):
                self.request_settings_input(user, value)
        elif action == "threshold":
            if (
                value in THRESHOLDS
                and tag_workflow_configured()
                and self.is_admin(user.get("id"))
            ):
                self.request_settings_input(user, "threshold", suggestion=value)
        else:
            return False
        return True
