"""Private Telegram menus for managing prompts."""

import logging
from functools import partial
from http.client import HTTPException
from itertools import groupby
from urllib.error import HTTPError

from app.chat.access_animation import AccessAnimation
from app.chat.channel_selector import START_PARAMETER
from app.chat.group_access import CALLBACK as GROUP_ACCESS_CALLBACK
from app.host import mascot
from app.host.host_screen import change_character, read_selection
from app.messaging.private_menu import PrivateMenu, discard_message
from app.messaging.telegram_api import button, force_reply, rows, upload
from app.messaging.telegram_api import request as telegram_request
from app.messaging.topic_sessions import positive_id
from app.setup.owner_language import CALLBACK as OWNER_LANGUAGE_CALLBACK
from app.setup.owner_language import language_row, picker
from app.storage.data_files import DATA
from app.translations import translate, user_language
from app.workflow.canvas import PROMPT_COMMENT
from app.workflow.prompts import tidy_prompt

CHARACTER_CALLBACK = "character:"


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
        self.channel_selector = None
        self.access_confirmation = {}
        self.access_answers = {}
        self.access_animation = AccessAnimation(
            api,
            self.menu,
            registration.path.parent if registration is not None else DATA,
            self.access_confirmation,
            self.show_groups,
        )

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

    def can_choose_character(self, user_id):
        return (
            self.registration is not None
            and self.registration.owner is not None
            and self.is_owner(user_id)
        )

    def menu_text(self, user_id, tr, text):
        if self.languages and self.languages.unsaved_for(user_id):
            return f"{tr('owner_language_unsaved')}\n\n{text}"
        return text

    def show_menu(self, user_id, tr, text, reply_markup=None, **options):
        self.access_animation.leave(user_id)
        self.menu.show(
            user_id, self.menu_text(user_id, tr, text), reply_markup, **options
        )

    def show_picker(
        self, user_id, language, *, first=False, message_id=None, onboarding=False
    ):
        self.cancel_input(user_id)
        title, rows = picker(language, first=first)
        if self.group_join and self.is_owner(user_id):
            tr = partial(translate, language)
            rows.extend(self.group_join.buttons(tr))
            rows.extend(self.group_access_buttons(tr))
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
        notice=None,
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
            keyboard.extend(self.group_access_buttons(tr))
            if not has_manageable_group:
                text = tr("group_join_next")
        if self.languages and (owner or linking):
            settings = language_row(language)
            if self.can_choose_character(user_id):
                settings.append(
                    button(tr("terminal_character"), CHARACTER_CALLBACK + "choose")
                )
            keyboard.append(settings)
        if (
            owner
            and self.channel_selector
            and any(group.initialized for group in self.groups.values())
        ):
            keyboard.append([self.channel_selector.entry_button(user_id, language)])
        self.show_menu(
            user_id,
            tr,
            f"{notice}\n\n{text}" if notice else text,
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

    def show_character_picker(self, user_id, tr, *, message_id=None, notice=None):
        data = self.registration.path.parent
        selected = read_selection(data)
        catalog = list(enumerate(mascot.characters(), 1))
        ranges = []
        for kind, group in groupby(catalog, key=lambda entry: entry[1].kind):
            numbers = [number for number, _ in group]
            span = (
                str(numbers[0]) if len(numbers) == 1 else f"{numbers[0]}–{numbers[-1]}"
            )
            ranges.append(f"{span} {tr(f'terminal_character_{kind}')}")
        text = tr("terminal_character_pick", ranges=", ".join(ranges))
        if notice:
            text = f"{notice}\n\n{text}"
        keyboard = rows(
            [
                button(
                    str(number),
                    CHARACTER_CALLBACK + character.id,
                    character is selected,
                )
                for number, character in catalog
            ],
            mascot.PREVIEW_COLUMNS,
        )
        keyboard.append(
            [
                button(
                    tr("terminal_character_random"),
                    CHARACTER_CALLBACK + "random",
                    selected is None,
                ),
                button(tr("back"), CHARACTER_CALLBACK + "back"),
            ]
        )
        self.show_menu(
            user_id,
            tr,
            text,
            {"inline_keyboard": keyboard},
            message_id=message_id,
            temporary_view=True,
        )

    def open_character_picker(self, user_id, tr):
        self.cancel_input(user_id)
        try:
            result = upload(
                self.api,
                "sendPhoto",
                {"chat_id": user_id},
                "photo",
                "telechant-characters.png",
                mascot.preview(),
                retry=False,
                limit=10,
            )
            self.menu.track_temporary(user_id, result["result"]["message_id"])
        except Exception as error:
            if isinstance(error, HTTPError):
                error.close()
            logging.warning(
                "Could not send the character preview (%s)", type(error).__name__
            )
        try:
            self.show_character_picker(user_id, tr)
        except (OSError, HTTPException):
            self.menu.clean_input(user_id)
            raise

    def handle_character_callback(self, user_id, message_id, action, language, tr):
        if not self.menu.accepts_callback(user_id, message_id):
            return
        if not self.can_choose_character(user_id):
            self.show_groups(user_id, language, message_id=message_id)
            return
        if action == "choose":
            self.open_character_picker(user_id, tr)
            return
        if action == "back":
            self.show_groups(user_id, language, message_id=message_id)
            return
        character = mascot.character_by_id(action)
        if character is None and action != "random":
            return
        try:
            change_character(
                character.id if character else None, self.registration.path.parent
            )
        except OSError:
            notice = tr("terminal_character_unsaved")
        else:
            if character is None:
                notice = tr("terminal_character_next_random")
            else:
                try:
                    notice = tr(f"terminal_character_changed_{character.kind}")
                except KeyError:
                    notice = tr("terminal_character_changed")
        self.show_character_picker(user_id, tr, message_id=message_id, notice=notice)

    def group_access_buttons(self, tr):
        access = self.group_join.access
        if access is None:
            return []
        return [
            [button(self.access_status(access, tr), GROUP_ACCESS_CALLBACK + "toggle")]
        ]

    @staticmethod
    def access_status(access, tr):
        status = {True: "open", False: "closed", None: "unknown"}[access.preferred]
        if access.closing_pending:
            status = "closing_pending"
        return tr(f"group_access_{status}")

    def handle_access_callback(self, user_id, message_id, action, language, tr):
        if not self.menu.accepts_callback(user_id, message_id):
            if action == "cancel":
                # A question can be replaced while the owner answers it. No always counts.
                self.access_animation.leave(user_id)
                if (
                    self.is_owner(user_id)
                    and self.group_join
                    and self.group_join.access
                ):
                    self.group_join.access.answers += 1
            return
        if not self.is_owner(user_id):
            self.show_groups(user_id, language, message_id=message_id)
            return
        access = self.group_join.access if self.group_join else None
        if access is None:
            return
        if action == "cancel":
            access.answers += 1
        stage = self.access_confirmation.get(user_id)
        if self.access_answers.get(user_id) != access.answers:
            stage = stage and (stage[0], "ended")  # Answered in General meanwhile.
        if action == "toggle" and access.preferred is not True:
            key, options, next_stage = "ask", ("No", "Hell no", "Yes"), "yes"
            self.access_answers[user_id] = access.answers
        elif action == "yes" and stage == (message_id, "yes"):
            key, options, next_stage = (
                "sure",
                ("Absolutely sure", "No", "Definitely No"),
                "sure",
            )
        else:
            self.access_animation.leave(user_id)
            error = None
            pose = None
            if action == "toggle":
                error = access.choose(False)
                pose = "ask_no"
            elif action == "sure" and stage == (message_id, "sure"):
                error = access.choose(True)
                pose = "ask_yes"
            elif action == "cancel" and stage is not None and stage[0] == message_id:
                pose = "ask_no"
            notice = tr(f"group_access_{error[0]}", **error[1]) if error else None
            if pose and not error:
                if self.access_animation.result(
                    user_id, message_id, pose, self.access_status(access, tr), language
                ):
                    return
            self.access_animation.return_to_groups(
                user_id, message_id, language, notice
            )
            return
        self.cancel_input(user_id)
        markup = {
            "inline_keyboard": [
                [
                    button(
                        label,
                        GROUP_ACCESS_CALLBACK
                        + (
                            next_stage
                            if label in ("Yes", "Absolutely sure")
                            else "cancel"
                        ),
                    )
                ]
                for label in options
            ]
        }
        text = self.menu_text(user_id, tr, tr(f"group_access_{key}"))
        self.access_animation.question(
            user_id,
            message_id,
            "ask1" if key == "ask" else "ask2",
            text,
            markup,
            next_stage,
            language,
        )

    def handle_callback(self, user_id, query, language, tr):
        data = query.get("data", "")
        if not data.startswith(
            (
                "force:",
                OWNER_LANGUAGE_CALLBACK,
                CHARACTER_CALLBACK,
                GROUP_ACCESS_CALLBACK,
            )
        ):
            return
        message_id = query["message"]["message_id"]
        try:
            telegram_request(
                self.api, "answerCallbackQuery", {"callback_query_id": query["id"]}
            )
        except (OSError, HTTPException) as error:
            if isinstance(error, HTTPError):
                error.close()
        if data.startswith(GROUP_ACCESS_CALLBACK):
            self.handle_access_callback(
                user_id,
                message_id,
                data.removeprefix(GROUP_ACCESS_CALLBACK),
                language,
                tr,
            )
            return
        if data.startswith(CHARACTER_CALLBACK):
            self.handle_character_callback(
                user_id, message_id, data.removeprefix(CHARACTER_CALLBACK), language, tr
            )
            return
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
            self.show_groups(
                user_id,
                language,
                first=not had_keyboard,
                message_id=self.menu.current.get(user_id) if had_keyboard else None,
            )
            if self.is_owner(user_id) and "message_id" in message:
                if self.registration is not None:
                    self.registration.clean_messages(user_id, message["message_id"])
                else:
                    discard_message(
                        self.api, telegram_request, user_id, message["message_id"]
                    )
            elif self.registration is not None and self.registration.available:
                self.registration.track_message(user_id, message.get("message_id"))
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

    def handle_channel_start(self, message):
        # Reserve the dedicated deep link before owner-code registration sees /start.
        if not self.channel_selector or not message:
            return False
        if (
            message.get("chat", {}).get("type") != "private"
            or message.get("message_thread_id") is not None
        ):
            return False
        parts = message.get("text", "").split()
        username = self.registration.username if self.registration else None
        commands = {"/start"}
        if username:
            commands.add(f"/start@{username.casefold()}")
        if (
            len(parts) != 2
            or parts[0].casefold() not in commands
            or parts[1] != START_PARAMETER
        ):
            return False
        user = message.get("from") or {}
        owner = user.get("id")
        if positive_id(owner) and self.is_owner(owner):
            language = (
                self.languages.for_user(user)
                if self.languages
                else user_language(user.get("language_code"))
            )
            if self.channel_selector.open(message, language):
                self.pending.pop(owner, None)
                self.access_animation.leave(owner)
        return True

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
                if self.channel_selector and self.channel_selector.handle_callback(
                    query, language
                ):
                    self.pending.pop(user_id, None)
                    self.access_animation.leave(user_id)
                    return True
                if self.group_join and self.group_join.private_callback(user, query):
                    self.pending.pop(user_id, None)
                    self.access_animation.leave(user_id)
                    return True
                self.handle_callback(user_id, query, language, tr)
            else:
                self.handle_message(user_id, message, language, tr)
        return True
