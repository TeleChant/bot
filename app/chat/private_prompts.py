"""Private Telegram menus for managing prompts."""

import logging
from functools import partial
from http.client import HTTPException
from urllib.error import HTTPError

from app.messaging.private_menu import PrivateMenu
from app.messaging.telegram_api import button, force_reply
from app.messaging.telegram_api import request as telegram_request
from app.messaging.topic_sessions import positive_id
from app.setup.owner_language import CALLBACK as OWNER_LANGUAGE_CALLBACK
from app.setup.owner_language import language_row, picker
from app.translations import translate, user_language
from app.workflow.canvas import PROMPT_COMMENT
from app.workflow.prompts import tidy_prompt


class PrivatePromptSettings:
    def __init__(self, api, groups, shared, is_owner, *, registration=None):
        self.api = api
        self.groups = groups
        self.shared = shared
        self.is_owner = is_owner
        self.registration = registration
        self.languages = registration.languages if registration is not None else None
        self.pending = {}
        self.menu = PrivateMenu(api, telegram_request)
        self.group_join = None

    def send(self, user_id, text, reply_markup=None):
        return self.menu.send(user_id, text, reply_markup)

    def authorized_group(self, chat_id, user_id):
        if chat_id == "all":
            return self.shared if self.is_owner(user_id) else None
        group = self.groups.get(chat_id)
        if group is None or not group.initialized:
            return
        try:
            if group.is_admin(user_id):
                return group
        except (HTTPException, KeyError, TypeError, ValueError):
            logging.warning(
                "Could not verify prompt settings access to chat %s", chat_id
            )

    def cancel_input(self, user_id):
        self.pending.pop(user_id, None)
        self.menu.clean_input(user_id)

    def show_menu(self, user_id, tr, text, reply_markup=None, **options):
        if self.languages and self.languages.unsaved_for(user_id):
            text = f"{tr('owner_language_unsaved')}\n\n{text}"
        self.menu.show(user_id, text, reply_markup, **options)

    def show_picker(
        self, user_id, language, *, first=False, message_id=None, onboarding=False
    ):
        self.cancel_input(user_id)
        title, rows = picker(language, first=first)
        if self.group_join and self.is_owner(user_id):
            tr = partial(translate, language)
            rows.extend(self.group_join.buttons(tr))
            if onboarding:
                title += f"\n\n{tr('group_join_next')}"
        self.show_menu(
            user_id,
            partial(translate, language),
            title,
            {"inline_keyboard": rows},
            message_id=message_id,
            replace_old=True,
        )

    def registered(self, user_id, language, chosen):
        if chosen:
            self.show_groups(user_id, language)
        else:
            self.show_picker(user_id, language, onboarding=True)

    def show_groups(
        self,
        user_id,
        language,
        *,
        message_id=None,
        first=False,
    ):
        self.cancel_input(user_id)
        keyboard = []
        tr = partial(translate, language)
        owner = self.is_owner(user_id)
        linking = self.registration is not None and self.registration.owner is None
        if (
            first
            and self.languages
            and (owner or linking)
            and self.languages.selected(user_id) is None
        ):
            self.show_picker(user_id, language, first=True, message_id=message_id)
            return
        if owner:
            keyboard.append([button(tr("forced_all_manage"), "force:group:all")])
        has_manageable_group = False
        for chat_id in self.groups:
            if self.authorized_group(chat_id, user_id) is None:
                continue
            try:
                chat = telegram_request(
                    self.api, "getChat", {"chat_id": chat_id}, timeout=5
                )
                title = chat["result"]["title"]
            except (HTTPException, KeyError, OSError, TypeError, ValueError):
                title = str(chat_id)
            has_manageable_group = True
            label = f"{title} ({chat_id})" if title != str(chat_id) else title
            keyboard.append([button(label, f"force:group:{chat_id}")])
        key = "forced_groups" if keyboard else "forced_no_groups"
        text = translate(language, key)
        if linking:
            key = (
                "owner_language_link"
                if self.registration.available
                else "owner_language_host"
            )
            instructions = translate(language, key)
            text = f"{instructions}\n\n{text}" if keyboard else instructions
        if owner and self.group_join:
            keyboard.extend(self.group_join.buttons(tr))
            if not has_manageable_group:
                text = tr("group_join_next")
        if self.languages and (owner or linking):
            keyboard.append(language_row(language))
        self.show_menu(
            user_id,
            tr,
            text,
            {"inline_keyboard": keyboard},
            message_id=message_id,
            replace_old=bool(self.languages and (owner or linking)),
        )

    def show_group(
        self,
        user_id,
        chat_id,
        group,
        tr,
        notice=None,
        *,
        message_id=None,
        saved_side=None,
    ):
        text = group.forced_title(tr)
        if group is not self.shared and any(
            map(self.shared.prompt, self.shared.DEFAULTS)
        ):
            text += f"\n{tr('forced_shared_note')}"
        if notice:
            text = f"{tr(notice)}\n\n{text}"
        if saved_side:
            prompt = group.prompt(saved_side) or tr("none")
            text += f"\n\n{tr(f'forced_{saved_side}')}: "
            text += prompt if len(prompt) <= 1000 else prompt[:999] + "…"
        keyboard = [
            [button(tr(f"forced_{side}"), f"force:{side}:{chat_id}")]
            for side in ("positive", "negative")
        ]
        keyboard.append([button(tr("back"), "force:groups")])
        self.show_menu(
            user_id, tr, text, {"inline_keyboard": keyboard}, message_id=message_id
        )

    def handle_callback(self, user_id, query, language, tr):
        data = query.get("data", "")
        if not data.startswith(("force:", OWNER_LANGUAGE_CALLBACK)):
            return
        message_id = query["message"]["message_id"]
        try:
            telegram_request(
                self.api, "answerCallbackQuery", {"callback_query_id": query["id"]}
            )
        except OSError as error:
            if isinstance(error, HTTPError):
                error.close()
        if data.startswith(OWNER_LANGUAGE_CALLBACK):
            if self.languages is None or not self.languages.can_choose(user_id):
                return
            choice = data.removeprefix(OWNER_LANGUAGE_CALLBACK)
            message_id = self.menu.current.get(user_id, message_id)
            if choice == "choose":
                self.show_picker(user_id, language, message_id=message_id)
            elif self.languages.choose(user_id, choice):
                self.show_groups(user_id, choice, message_id=message_id)
            return
        if data == "force:groups":
            self.show_groups(user_id, language, message_id=message_id)
            return
        action, _, chat = data.removeprefix("force:").partition(":")
        if action not in ("group", "positive", "negative"):
            return
        if chat == "all":
            chat_id = chat
        elif chat.removeprefix("-").isdecimal():
            chat_id = int(chat)
        else:
            return
        self.cancel_input(user_id)
        group = self.authorized_group(chat_id, user_id)
        if group is None:
            self.show_menu(
                user_id,
                tr,
                tr("forced_denied"),
                message_id=message_id,
            )
            return
        self.show_group(user_id, chat_id, group, tr, message_id=message_id)
        if action == "group":
            return
        text = group.prompt(action) or tr("none")
        instructions = tr(f"forced_{action}_edit")
        try:
            for start in range(0, len(text), 2000):
                self.menu.send(user_id, text[start : start + 2000], temporary=True)
            prompt = self.menu.send(
                user_id,
                f"{group.forced_title(tr)}\n\n{instructions}",
                force_reply(),
                temporary=True,
            )
        except OSError:
            self.menu.clean_input(user_id)
            raise
        self.pending[user_id] = chat_id, action, prompt["message_id"]

    def handle_message(self, user_id, message, language, tr):
        text = message.get("text", "").strip()
        command, _, addressed = text.partition("@")
        username = self.registration.username if self.registration else None
        if command in ("/start", "/settings") and (
            not addressed or username and username.casefold() == addressed.casefold()
        ):
            had_keyboard = user_id in self.menu.keyboards
            if had_keyboard:
                self.menu.clean_input(user_id, reply_id=message["message_id"])
            self.show_groups(
                user_id,
                language,
                first=not had_keyboard,
                message_id=self.menu.current.get(user_id) if had_keyboard else None,
            )
            return
        pending = self.pending.get(user_id)
        if not text or pending is None:
            return
        chat_id, side, prompt_id = pending
        if message.get("reply_to_message", {}).get("message_id") != prompt_id:
            return
        group = self.authorized_group(chat_id, user_id)
        if group is None:
            self.cancel_input(user_id)
            self.show_menu(
                user_id,
                tr,
                tr("forced_denied"),
                message_id=self.menu.current.get(user_id),
            )
            return
        prompts = {
            **group.forced_prompts,
            # Remove comments first. Tidying joins lines, which would extend them.
            side: "" if text == "-" else tidy_prompt(PROMPT_COMMENT.sub("", text)),
        }
        try:
            group.save_forced_prompts(prompts)
        except (OSError, ValueError) as error:
            logging.warning(
                "Could not save forced prompts for chat %s (%s)",
                chat_id,
                type(error).__name__,
            )
            reason = (
                "forced_save_write_error"
                if isinstance(error, OSError)
                else "forced_save_text_error"
            )
            self.menu.send(
                user_id,
                f"{tr('forced_save_failed')}\n{tr(reason)}",
                temporary=True,
            )
            return
        self.pending.pop(user_id, None)
        self.show_group(
            user_id,
            chat_id,
            group,
            tr,
            "forced_saved",
            message_id=self.menu.current.get(user_id),
            saved_side=side,
        )
        self.menu.clean_input(user_id, reply_id=message["message_id"])

    def handle_update(self, update):
        query = update.get("callback_query")
        message = query.get("message") if query else update.get("message")
        if not message or message["chat"]["type"] != "private":
            return False
        if message.get("message_thread_id") is not None:
            return True
        sender = query if query else message
        user = sender.get("from", {})
        user_id = user.get("id")
        if (
            positive_id(user_id)
            and user_id == message["chat"]["id"]
            and not (user.get("is_bot") or message.get("sender_chat"))
        ):
            language = (
                self.languages.for_user(user)
                if self.languages
                else user_language(user.get("language_code"))
            )
            tr = partial(translate, language)
            if query:
                if self.group_join and self.group_join.private_callback(user, query):
                    self.pending.pop(user_id, None)
                    return True
                self.handle_callback(user_id, query, language, tr)
            else:
                self.handle_message(user_id, message, language, tr)
        return True
