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
SETTINGS_PROMPT_REFERENCE_LIFETIME = 24 * 60 * 60
SETTINGS_ACTIVITY_REFERENCE_LIFETIME = 24 * 60 * 60
SETTINGS_ACTIVITY_REFERENCE_LIMIT = 100
CREATE_PROOF_WINDOW = 60
LEGACY_PANELS = {NEGATIVE: "negative", TAGGER: "threshold"}
SETTINGS_MEMBER_CONTENT = (
    "text",
    "animation",
    "audio",
    "checklist",
    "contact",
    "dice",
    "document",
    "game",
    "live_photo",
    "location",
    "paid_media",
    "photo",
    "poll",
    "rich_message",
    "sticker",
    "story",
    "venue",
    "video",
    "video_note",
    "voice",
    "widget",
)


def live_settings_prompt_refs(records, now):
    if not isinstance(records, list):
        return []
    refs = {}
    for record in records:
        if (
            isinstance(record, list)
            and len(record) == 2
            and positive_id(record[0])
            and positive_id(record[1])
            and now < record[1] <= now + SETTINGS_PROMPT_REFERENCE_LIFETIME
        ):
            refs.setdefault(record[0], record[1])
    return [[prompt, expires] for prompt, expires in refs.items()]


def live_settings_activity_refs(records, now):
    if not isinstance(records, list):
        return []
    refs = {}
    for record in records:
        if (
            isinstance(record, list)
            and len(record) == 3
            and all(map(positive_id, record))
        ):
            thread, message_id, expires = record
            if 1 < thread < message_id and now < expires <= (
                now + SETTINGS_ACTIVITY_REFERENCE_LIFETIME
            ):
                refs[thread, message_id] = expires
    return [
        [thread, message_id, expires]
        for (thread, message_id), expires in list(refs.items())[
            -SETTINGS_ACTIVITY_REFERENCE_LIMIT:
        ]
    ]


def load_settings_control(saved):
    record = saved.get("settings_control")
    if not isinstance(record, dict):
        return {}
    control = {}
    if record.get("creating") is True:
        control["creating"] = True
        for key in ("create_started", "create_after", "pending_thread"):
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
    targets = record.get("redirect_targets")
    if isinstance(targets, dict):
        control["redirect_targets"] = {
            name: thread
            for name, thread in targets.items()
            if name in LEGACY_PANELS and positive_id(thread)
        }
    now = int(time.time())
    if refs := live_settings_prompt_refs(record.get("prompt_refs"), now):
        control["prompt_refs"] = refs
    if refs := live_settings_activity_refs(record.get("activity_refs"), now):
        control["activity_refs"] = refs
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
    panel: int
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
            or self.settings_control.get("pending_thread") == thread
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
            self.settings_control.pop("pending_thread", None)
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

    def settings_creation_thread(self, service):
        created = service.get("forum_topic_created")
        thread = service.get("message_thread_id")
        started = self.settings_control.get("create_started")
        date = service.get("date")
        pending = self.settings_control.get("pending_thread")
        color = created.get("icon_color") if isinstance(created, dict) else None
        if (
            not self.settings_control.get("creating")
            or not positive_id(started)
            or not positive_id(date)
            or not started <= date <= started + CREATE_PROOF_WINDOW
            or not positive_id(thread)
            or thread <= max(1, self.settings_control.get("create_after", 0))
            or self.setting_message_id(service, thread) != thread
            or service.get("is_topic_message") is not True
            or not positive_id(self.bot_id)
            or not self.tuning.own_message(service)
            or (service.get("from") or {}).get("is_bot") is not True
            or not self.direct_settings_evidence(service)
            or not isinstance(created, dict)
            or created.get("name") != SETTINGS
            or created.get("is_name_implicit")
            or type(color) is not int
            or not 0 <= color <= 0xFFFFFF
            or (pending is not None and pending != thread)
            or thread in self.settings_control.get("retired", ())
            or self.is_jobs_topic(thread)
            or not self.topic_sessions.ready()
            or thread in self.topic_sessions.sessions
            or any(source == thread for source, _ in self.topic_panels)
            or thread in self.chat_only_topics
            or str(thread) in self.topic_settings
            or self.topic_names.get(thread, SETTINGS) != SETTINGS
            or any(room["thread"] == thread for room in self.rooms.values())
        ):
            return
        return thread

    @staticmethod
    def direct_settings_evidence(message, *, allow_group_sender=False):
        sender = message.get("sender_chat")
        if "sender_chat" in message and (
            not allow_group_sender
            or not isinstance(sender, dict)
            or sender.get("id") != message.get("chat", {}).get("id")
        ):
            return False
        return not any(
            key in message
            for key in (
                "forward_origin",
                "external_reply",
                "is_automatic_forward",
            )
        )

    def note_settings_creation(self, message, *, in_reply=False):
        with self.settings_lock:
            thread = (
                self.settings_creation_reply_thread(message)
                if in_reply
                else self.settings_creation_thread(message)
            )
            if thread is None:
                return False
            self.remember_pending_settings_thread(thread)
            return True

    def remember_pending_settings_thread(self, thread):
        if self.settings_control.get("pending_thread") == thread:
            return
        try:
            self.save_settings_control(pending_thread=thread)
        except OSError as error:
            self.settings_control["pending_thread"] = thread
            logging.warning(
                "Could not save pending Settings thread (%s)", type(error).__name__
            )

    def settings_creation_reply_thread(self, message):
        original = message.get("reply_to_message") or {}
        thread = self.settings_creation_thread(original)
        reply_date = message.get("date")
        if (
            thread is None
            or not positive_id(reply_date)
            or reply_date < original["date"]
            or not (reply_id := self.setting_message_id(message, thread))
            or reply_id <= thread
            or message.get("is_topic_message") is False
            or not self.direct_settings_evidence(message, allow_group_sender=True)
        ):
            return
        return thread

    def recover_settings_topic(self, message):
        thread = self.settings_creation_reply_thread(message)
        if thread is None:
            return "settings_setup_uncertain"
        sender = message.get("from") or {}
        if (
            "sender_chat" in message
            or not positive_id(sender.get("id"))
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
        try:
            self.confirm_settings_topic(thread)
        except OSError:
            # The saved creation intent still belongs to this exact Telegram ID.
            self.remember_pending_settings_thread(thread)
            raise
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
        replacement = self.sent_panel_id(result, thread)
        self.panel_messages[thread, "settings"] = (replacement,)
        if replacement != panel:
            self.forget_filter_prompts(thread)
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

    def redirect_legacy_activity(self, message):
        name = self.room_of(message)
        if name in LEGACY_PANELS:
            with self.settings_lock:
                self.redirect_old_settings(only=name, skip_current=True)

    def redirect_old_settings(self, message=None, *, only=None, skip_current=False):
        link = self.settings_link()
        if not link:
            return
        for name, kind in LEGACY_PANELS.items():
            if only is not None and name != only:
                continue
            destination = self.settings_thread()
            targets = self.settings_control.get("redirect_targets", {})
            thread = self.rooms.get(name, {}).get("thread")
            if not positive_id(thread) or thread == self.settings_thread():
                continue
            redirects = self.settings_control.get("redirects", {})
            tracked = redirects.get(name)
            if (
                skip_current
                and positive_id(tracked)
                and targets.get(name) == destination
            ):
                continue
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
                    if tracked != panel or targets.get(name) != destination:
                        self.save_settings_control(
                            redirects={**redirects, name: panel},
                            redirect_targets={**targets, name: destination},
                        )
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
                    redirects={**redirects, name: self.sent_panel_id(result, thread)},
                    redirect_targets={**targets, name: destination},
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

    def request_settings_input(self, user, kind, panel, *, suggestion=None):
        with self.settings_lock:
            self.send_settings_input(user, kind, panel, suggestion)

    def send_settings_input(self, user, kind, panel, suggestion):
        thread = self.settings_thread()
        user_id = user.get("id")
        if (
            thread is None
            or not positive_id(user_id)
            or user.get("is_bot")
            or self.current_panel(thread, "settings") != panel
        ):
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
        self.record_settings_prompt(prompt)
        if not self.settings_panel_current(thread, panel):
            return
        now = time.monotonic()
        previous = self.settings_inputs.get(user_id)
        self.settings_inputs = {
            owner: pending
            for owner, pending in self.settings_inputs.items()
            if pending.expires > now
        }
        self.settings_inputs[user_id] = SettingsInput(
            kind, prompt, thread, panel, now + INPUT_LIFETIME
        )
        if previous is not None and previous.prompt != prompt:
            self.discard(bot_ids=(previous.prompt,))

    def record_settings_prompt(self, prompt):
        now = int(time.time())
        previous = self.settings_control.get("prompt_refs", [])
        refs = live_settings_prompt_refs(previous, now)
        if not any(message_id == prompt for message_id, _ in refs):
            refs.append([prompt, now + SETTINGS_PROMPT_REFERENCE_LIFETIME])
        if refs != previous:
            try:
                self.save_settings_control(prompt_refs=refs)
            except OSError as error:
                # Keep the confirmed reference usable in this process. The next
                # successful group save can persist it.
                self.settings_control["prompt_refs"] = refs
                logging.warning(
                    "Could not save Settings prompt reference (%s)",
                    type(error).__name__,
                )

    def settings_panel_current(self, thread, panel):
        return (
            self.settings_thread() == thread
            and self.current_panel(thread, "settings") == panel
        )

    def settings_panel_busy(self, thread, panel):
        if panel is None:
            return False
        now = time.monotonic()
        revision = self.generation_settings.get("content_filter_revision", 0)
        probe = self.filter_probe
        return (
            any(
                pending.thread == thread
                and pending.panel == panel
                and pending.expires > now
                for pending in self.settings_inputs.values()
            )
            or any(
                pending.destination == thread
                and pending.panel == panel
                and pending.revision == revision
                for pending in self.filter_inputs.values()
            )
            or (
                probe is not None
                and probe.destination == thread
                and probe.panel == panel
                and probe.revision == revision
            )
        )

    def handle_settings_activity(self, message, text, image):
        with self.settings_lock:
            thread = self.settings_thread()
            if thread is None or message.get("message_thread_id") != thread:
                return
            trigger = self.settings_refresh_trigger(message, thread)
            sources = ()
            if trigger is not None:
                now = int(time.time())
                if any(
                    topic == thread and message_id == trigger and expires > now
                    for topic, message_id, expires in self.settings_control.get(
                        "activity_refs", ()
                    )
                ):
                    return
                sources = self.settings_refresh_sources(message)
                self.protect_settings_refresh_sources(sources)
            if (text or image) and self.direct_settings_evidence(message):
                reply = reply_target(message)
                if text and self.handle_filter_input(message, text, reply):
                    return
                if self.handle_settings_input(message, text, image, reply):
                    return
                # A direct reply to a retired or consumed prompt keeps its
                # existing behavior. An external reference is ordinary content.
                if self.is_settings_reply(message):
                    return
            if trigger is not None:
                self.refresh_settings_panel(message, thread, trigger, sources)

    def settings_refresh_trigger(self, message, thread):
        chat = message["chat"]
        sender = message.get("from") or {}
        trigger = self.setting_message_id(message, thread)
        if (
            not self.settings_record_is_local
            or trigger is None
            or trigger <= thread
            or chat.get("type") not in ("group", "supergroup")
            or chat.get("is_forum") is not True
            or message.get("is_topic_message") is False
            or not positive_id(sender.get("id"))
            or sender.get("is_bot") is not False
            or sender["id"] == self.bot_id
            or "sender_chat" in message
            or message.get("is_automatic_forward")
            or not any(message.get(field) for field in SETTINGS_MEMBER_CONTENT)
        ):
            return
        if trigger != self.current_panel(thread, "settings"):
            return trigger

    def settings_activity_refs_with(self, thread, trigger):
        now = int(time.time())
        refs = live_settings_activity_refs(
            self.settings_control.get("activity_refs"), now
        )
        refs.append([thread, trigger, now + SETTINGS_ACTIVITY_REFERENCE_LIFETIME])
        return refs[-SETTINGS_ACTIVITY_REFERENCE_LIMIT:]

    def refresh_settings_panel(self, message, thread, trigger, sources):
        previous = self.panel_ids(thread, "settings")
        panel = previous[0] if previous else None
        if self.settings_panel_busy(thread, panel):
            refs = self.settings_activity_refs_with(thread, trigger)
            for _ in range(2):
                try:
                    self.save_settings_control(activity_refs=refs)
                    return
                except OSError as error:
                    failure = type(error).__name__
            # Later group saves can persist this decision. Until one does,
            # a restart after both writes fail loses this suppression.
            self.settings_control["activity_refs"] = refs
            logging.warning("Could not save retained Settings activity (%s)", failure)
            return

        heading, keyboard = self.controls_view()
        try:
            response = telegram_request(
                self.api,
                "sendMessage",
                {
                    **self.room_target(SETTINGS),
                    "text": heading,
                    "reply_markup": {"inline_keyboard": keyboard},
                },
                timeout=5,
            )
            result = response["result"]
            destination = result.get("chat") if isinstance(result, dict) else None
            if (
                response.get("ok", True) is not True
                or not isinstance(destination, dict)
                or destination.get("type", "supergroup") not in ("group", "supergroup")
                or destination.get("is_forum") is False
                or result.get("is_topic_message") is False
                or (
                    "from" in result
                    and (
                        not isinstance(result["from"], dict)
                        or result["from"].get("is_bot") is not True
                        or not self.tuning.own_message(result)
                    )
                )
            ):
                raise ValueError("Unexpected Telegram Settings message")
            replacement = self.setting_message_id(result, thread)
            if replacement is None or replacement <= max(trigger, panel or 0):
                raise ValueError("Unexpected Telegram Settings message address or ID")
        except REQUEST_ERRORS as error:
            if isinstance(error, HTTPError):
                error.close()
            logging.warning(
                "Could not send Settings refresh (%s)", type(error).__name__
            )
            return

        key = (thread, "settings")
        self.panel_messages[key] = (replacement,)
        try:
            self.save_settings_control(
                activity_refs=self.settings_activity_refs_with(thread, trigger)
            )
        except OSError as error:
            if previous:
                self.panel_messages[key] = previous
            else:
                del self.panel_messages[key]
            logging.warning(
                "Could not save Settings refresh (%s)", type(error).__name__
            )
            self.discard_message(replacement, bot_owned=True, settings_refresh=True)
            return

        if (
            panel is not None
            and panel not in sources
            and not self.forwards_settings_bot(message)
        ):
            self.discard_message(panel, bot_owned=True, settings_refresh=True)
        self.discard_message(trigger, settings_refresh=True)

    def forwards_settings_bot(self, message):
        origin = message.get("forward_origin") or {}
        # Telegram omits the source message ID on forwards from a user or bot.
        return (
            origin.get("type") == "user"
            and positive_id(self.bot_id)
            and (origin.get("sender_user") or {}).get("id") == self.bot_id
        )

    def settings_refresh_sources(self, message):
        return {
            reference["message_id"]
            for reference in (
                message.get("reply_to_message") or {},
                message.get("external_reply") or {},
                message.get("forward_origin") or {},
            )
            if (reference.get("chat") or {}).get("id") == self.chat_id
            and positive_id(reference.get("message_id"))
        }

    def is_settings_reply(self, message):
        external = message.get("external_reply") or {}
        origin = external.get("origin") or {}
        sender = origin.get("sender_user") or {}
        prompt = external.get("message_id")
        if (
            (external.get("chat") or {}).get("id") == self.chat_id
            and (message.get("chat") or {}).get("id") == self.chat_id
            and origin.get("type") == "user"
            and positive_id(self.bot_id)
            and sender.get("id") == self.bot_id
            and positive_id(prompt)
            and any(
                message_id == prompt and expires > time.time()
                for message_id, expires in self.settings_control.get("prompt_refs", ())
            )
        ):
            return True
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
            or not self.direct_settings_evidence(message)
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
                or not self.settings_panel_current(thread, pending.panel)
            ):
                return
            kind = pending.kind
            if kind == "tag":
                if not image:
                    return True
            elif not text or image:
                return True
            elif not self.is_admin(user_id):
                if self.settings_inputs.get(user_id) is pending:
                    del self.settings_inputs[user_id]
                self.tuning.send(reply, "topic_input_denied")
                return True

            if kind in ("negative", "clear"):
                value = "" if text == "-" else tidy_prompt(text)
                if (kind == "clear" or not value) and text != "-":
                    self.tuning.send(
                        reply,
                        "settings_clear_reply" if kind == "clear" else "negative_edit",
                    )
                    return True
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
                    return True
                if kind == "threshold" and not tag_workflow_configured():
                    return True

            if kind == "tag":
                threshold = (
                    self.tagging_threshold() if tag_workflow_configured() else None
                )
            if (
                self.settings_inputs.get(user_id) is not pending
                or pending.expires <= time.monotonic()
                or not self.settings_panel_current(thread, pending.panel)
            ):
                return True
            del self.settings_inputs[user_id]
            panel = pending.panel
            if kind == "tag":
                if threshold is None:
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
                        (image, threshold),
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
                    return True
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
                    return True
            self.discard((message["message_id"],), bot_ids=(pending.prompt,))
            return True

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
                    user, "negative" if value == "edit" else value, panel
                )
        elif action == "group-tagger":
            if not tag_workflow_configured():
                self.edit(panel, *self.group_tagger_view())
            elif (
                value == "tag" or value == "threshold" and self.is_admin(user.get("id"))
            ):
                self.request_settings_input(user, value, panel)
        elif action == "threshold":
            if (
                value in THRESHOLDS
                and tag_workflow_configured()
                and self.is_admin(user.get("id"))
            ):
                self.request_settings_input(user, "threshold", panel, suggestion=value)
        else:
            return False
        return True
