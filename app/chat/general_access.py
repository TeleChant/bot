"""Offer the first group's owner a choice about who can add the bot."""

import logging
from dataclasses import dataclass
from time import monotonic
from urllib.error import HTTPError
from uuid import uuid4

from app.chat.access_animation import (
    EMPTY_MARKUP,
    LIMIT,
    MENU_ERRORS,
    RETRY,
    TRIES,
    AccessAnimation,
    AccessUpload,
    AccessView,
    warn_access_animation,
)
from app.messaging.telegram_api import button, telegram_error
from app.messaging.topic_sessions import positive_id

CALLBACK = "general-access:"
ACTIONS = {"yes", "no", "sure", "decline"}


@dataclass
class Prompt:
    message_id: int
    view: AccessView | None = None
    media: bool = False
    answers: int = -1  # Of all answers, when this question began.
    answered: bool = False
    upload: AccessUpload | None = None
    animate: bool = False
    pending: bool = False
    retry_at: float = 0
    failures: int = 0
    verify_at: float = 0


class GeneralAccess:
    def __init__(self, api, request, access, registration, groups):
        self.api = api
        self.request = request
        self.access = access
        self.registration = registration
        self.groups = groups
        self.animation = AccessAnimation(
            api, None, registration.path.parent, None, None
        )
        self.prompts = {}
        # The answered message stays current after a restart.
        saved = (access.choice or {}).get("result") if access else None
        if (
            isinstance(saved, list)
            and len(saved) == 2
            and type(saved[0]) is int
            and positive_id(saved[1])
        ):
            self.prompts[saved[0]] = Prompt(saved[1], answered=True)

    @staticmethod
    def question(group, *, second=False, notice=None):
        text = group.tr("group_access_sure" if second else "group_access_ask")
        if notice:
            text = f"{notice}\n\n{text}"
        choices = (
            (
                ("Absolutely sure", "sure"),
                ("No", "decline"),
                ("Definitely No", "decline"),
            )
            if second
            else (("No", "no"), ("Hell no", "no"), ("Yes", "yes"))
        )
        revision = uuid4().hex[:12]
        markup = {
            "inline_keyboard": [
                [button(label, f"{CALLBACK}{action}:{revision}")]
                for label, action in choices
            ]
        }
        return AccessView("ask2" if second else "ask1", text, markup)

    def result(self, group):
        opened = self.access.preferred is True
        key = "group_access_general_open" if opened else "group_access_general_closed"
        if self.access.closing_pending:
            key = "group_access_closing_pending"
        return AccessView(
            "ask_yes" if opened else "ask_no", group.tr(key), EMPTY_MARKUP
        )

    def ask(self, group):
        choice = self.access.choice
        if (
            self.registration.owner is None
            or choice is None
            or self.access.unsaved
            or choice["open"]
            or choice["asked"]
        ):
            return
        view = self.question(group)
        chat_id = group.chat_id
        try:
            message_id = self.request(
                self.api,
                "sendMessage",
                {"chat_id": chat_id, "text": view.caption, "reply_markup": view.markup},
                timeout=5,
            )["result"]["message_id"]
        except MENU_ERRORS as error:
            if isinstance(error, HTTPError):
                error.close()
            logging.warning("Could not send the General group access question")
            return
        self.access.save({"open": False, "asked": True})
        prompt = self.prompts[chat_id] = Prompt(message_id, view, animate=True)
        self.pump(group, prompt)

    @staticmethod
    def has_button(markup, data):
        return any(
            entry.get("callback_data") == data
            for row in markup.get("inline_keyboard", [])
            for entry in row
        )

    def handle_update(self, update):
        query = update.get("callback_query") or {}
        data = query.get("data", "")
        if not data.startswith(CALLBACK):
            return False
        action = data[len(CALLBACK) :].partition(":")[0]
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        chat_id, message_id = chat.get("id"), message.get("message_id")
        group = self.groups.get(chat_id)
        prompt = self.prompts.get(chat_id)
        markup = message.get("reply_markup") or {}
        listed = self.has_button(markup, data)
        if (
            action not in ACTIONS
            or group is None
            or not group.initialized
            or chat.get("type") not in ("group", "supergroup")
            or message.get("message_thread_id") not in (None, 1)
            or not positive_id(message_id)
            or (prompt.message_id != message_id if prompt else not listed)
        ):
            return True

        sender = query.get("from") or {}
        owner = (
            not sender.get("is_bot")
            and not query.get("sender_chat")
            and self.registration.is_owner(sender.get("id"))
        )
        answer = {"callback_query_id": query["id"]}
        if not owner:
            answer["text"] = group.tr("group_access_general_owner")
        try:
            self.request(self.api, "answerCallbackQuery", answer, timeout=5)
        except MENU_ERRORS as error:
            if isinstance(error, HTTPError):
                error.close()
        if not owner:
            return True

        if prompt is None:
            prompt = self.prompts[chat_id] = Prompt(message_id)
        if message.get("animation") or message.get("document"):
            prompt.media = True
        current = (
            listed
            and prompt.view is not None
            and not prompt.pending
            and self.has_button(prompt.view.markup, data)
        )
        if prompt.answered:
            self.show(group, prompt, self.result(group), animate=False)
        elif action in ("no", "decline") or (
            action == "sure"
            and current
            and prompt.view.action == "ask2"
            and prompt.answers == self.access.answers
        ):
            opened = action == "sure"
            if error := self.access.choose(opened):
                reason, values = error
                self.show(
                    group,
                    prompt,
                    self.question(
                        group, notice=group.tr(f"group_access_{reason}", **values)
                    ),
                )
            else:
                prompt.answered = True
                self.access.save(
                    {**self.access.choice, "result": [chat_id, message_id]}
                )
                self.show(group, prompt, self.result(group))
        elif action == "yes" and (current or prompt.view is None and listed):
            prompt.answers = self.access.answers
            self.show(group, prompt, self.question(group, second=True))
        elif action == "sure" and (prompt.view is None or current):
            self.show(group, prompt, self.question(group))
        return True

    def show(self, group, prompt, view, *, animate=True):
        prompt.view = view
        prompt.animate = animate
        prompt.pending = True
        if prompt.failures >= TRIES:
            prompt.failures = 0
        self.pump(group, prompt)

    def edit(self, group, prompt):
        fields = {
            "chat_id": group.chat_id,
            "message_id": prompt.message_id,
            "reply_markup": prompt.view.markup,
        }
        for media in (prompt.media, not prompt.media):
            method, key = (
                ("editMessageCaption", "caption")
                if media
                else ("editMessageText", "text")
            )
            try:
                self.request(
                    self.api, method, {**fields, key: prompt.view.caption}, timeout=5
                )
            except HTTPError as error:
                if error.code != 400:
                    raise
                with error:
                    description, _ = telegram_error(error)
                if "message is not modified" in description:
                    prompt.media = media
                    return
                if (
                    "no text" not in (description or error.reason).lower()
                    and "no caption" not in description
                ):
                    raise
            else:
                prompt.media = media
                return
        raise ValueError("Could not identify the General access message format")

    def pump(self, group, prompt):
        now = monotonic()
        if prompt.upload is not None and prompt.upload.future.done():
            upload, prompt.upload = prompt.upload, None
            try:
                success, _ = self.animation.finish_clip(upload)
            except Exception:
                success = None
            if success:
                prompt.media = True
            else:
                warn_access_animation()
            if success is None:
                # A timed-out upload may still land after an immediate edit.
                prompt.verify_at = now + LIMIT
            if upload.view is not prompt.view or success is None:
                prompt.pending = True

        if prompt.verify_at and now >= prompt.verify_at:
            prompt.verify_at = 0
            prompt.pending = True
        if prompt.pending and prompt.failures < TRIES and now >= prompt.retry_at:
            if prompt.answered:
                result = self.result(group)
                if prompt.view != result:
                    prompt.view = result
            try:
                self.edit(group, prompt)
            except MENU_ERRORS as error:
                delay = RETRY
                if isinstance(error, HTTPError):
                    if error.code == 429:
                        delay = telegram_error(error)[1]
                    error.close()  # edit() has closed a 400 already.
                prompt.failures += 1
                prompt.retry_at = monotonic() + delay
                logging.warning(
                    "Could not update the General group access message",
                    extra={"notice": False},
                )
                return
            prompt.pending = False
            prompt.failures = 0
            prompt.retry_at = 0
        if not prompt.pending and prompt.animate and prompt.upload is None:
            prompt.animate = False
            try:
                prompt.upload = self.animation.start_clip(
                    group.chat_id, prompt.message_id, prompt.view
                )
            except Exception:
                warn_access_animation()

    def tick(self):
        for chat_id, prompt in self.prompts.items():
            group = self.groups.get(chat_id)
            if group is None or not group.initialized:
                continue
            if prompt.answered and prompt.view != (result := self.result(group)):
                # The owner can change it in the private chat later.
                self.show(group, prompt, result, animate=False)
            else:
                self.pump(group, prompt)

    def poll_timeout(self):
        return (
            1
            if any(
                prompt.upload is not None
                or prompt.verify_at
                or (prompt.pending and prompt.failures < TRIES)
                for prompt in self.prompts.values()
            )
            else 25
        )
