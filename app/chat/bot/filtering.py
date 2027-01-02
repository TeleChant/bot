"""Manage output filtering and its Telegram controls."""

import html
import logging

from app.chat.bot.panel_messages import is_filter_error
from app.chat.panels import FILTER_CARD_LIMIT, FilterInput, FilterProbe
from app.chat.text import split_text
from app.comfy.desktop import DESKTOP_TAGGER
from app.comfy.tagger import tagger_readiness, verify_tagger
from app.messaging.telegram_api import button, force_reply, target
from app.messaging.telegram_api import request as telegram_request
from app.translations import LANGUAGES, translate
from app.workflow.content_filter import parse_terms


class Filtering:
    def filter_output_enabled(self):
        # Settings from the combined toggle still enable both checks.
        return self.generation_settings.get(
            "content_filter_output_enabled",
            self.generation_settings.get("content_filter_enabled", False),
        )

    def filter_view(self, note=None):
        scope = f"filter:{self.chat_id:x}:"
        enabled = self.generation_settings.get("content_filter_enabled") is True
        output_enabled = self.filter_output_enabled() is True
        terms = self.generation_settings.get("content_filter_terms") or []
        preview = "\n".join(term for term in terms if isinstance(term, str))
        if len(preview) > 1400:
            preview = preview[:1400] + "…"
        mode = self.tr("on" if enabled else "off")
        output_mode = self.tr("on" if output_enabled else "off")
        probe = self.filter_probe
        checking = probe is not None and self.filter_panel_current(
            probe.destination, probe.panel, probe.revision
        )
        if checking:
            status = "filter_probe_running"
        else:
            status = tagger_readiness()
            if status is None:
                status = (
                    "filter_probe_ready"
                    if self.filter_verified
                    else "filter_probe_available"
                )

        def notice(key):
            if key == "setup_desktop_option":
                return self.tr(key, option=DESKTOP_TAGGER)
            return self.tr(key)

        text = "\n".join(
            (
                self.tr("filter_status", mode=mode),
                self.tr("filter_output_status", mode=output_mode),
                notice(status),
                self.tr("filter_help"),
            )
        )
        text += "\n\n" + (preview or self.tr("none"))
        if note and note != status:
            text = notice(note) + "\n\n" + text
        keyboard = [
            [
                button(
                    self.tr("filter_turn_off" if enabled else "filter_turn_on"),
                    scope + ("off" if enabled else "on"),
                )
            ]
        ]
        if output_enabled or checking:
            label = "filter_probe_cancel" if checking else "filter_output_turn_off"
            keyboard.append([button(self.tr(label), scope + "image-off")])
        elif status in ("filter_probe_ready", "filter_probe_available"):
            keyboard.append(
                [button(self.tr("filter_output_turn_on"), scope + "image-on")]
            )
        return text, [
            *keyboard,
            [button(self.tr("filter_show"), scope + "show")],
            [button(self.tr("filter_edit"), scope + "edit")],
            [button(self.tr("back"), scope + "back")],
        ]

    def show_filter_terms(self, message):
        terms = self.generation_settings.get("content_filter_terms") or []
        text = "\n".join(term for term in terms if isinstance(term, str))
        heading = self.tr("filter_terms")
        parts = split_text(text, FILTER_CARD_LIMIT)
        cards = [f"{heading}\n{self.tr('filter_terms_unset')}"]
        if parts:
            cards = [
                f"{heading} ({self.tr('copy')})"
                + (f" {number}/{len(parts)}" if len(parts) > 1 else "")
                + f"\n<pre>{html.escape(part)}</pre>"
                for number, part in enumerate(parts, 1)
            ]
        self.replace_panel(
            "filter_terms",
            target(message),
            *({"text": card, "parse_mode": "HTML"} for card in cards),
        )

    def clean_filter_messages(
        self, destination, *, owner=None, reply_id=None, orphaned=False
    ):
        prompts = self.panel_ids(destination, "filter_prompts")
        discarded = tuple(
            prompt
            for prompt in prompts
            if prompt not in self.filter_inputs
            or self.filter_inputs[prompt].owner == owner
        )
        for prompt in discarded:
            self.filter_inputs.pop(prompt, None)
        if discarded:
            remaining = tuple(prompt for prompt in prompts if prompt not in discarded)
            if remaining:
                self.panel_messages[destination, "filter_prompts"] = remaining
            else:
                del self.panel_messages[destination, "filter_prompts"]
        active = {
            f"filter_error:{pending.owner}"
            for pending in self.filter_inputs.values()
            if pending.destination == destination
        }
        errors = [
            self.panel_messages.pop((thread, kind))
            for thread, kind in list(self.panel_messages)
            if thread == destination
            and is_filter_error(kind)
            and (kind == f"filter_error:{owner}" or (orphaned and kind not in active))
        ]
        if discarded or errors:
            self.save_panel_messages()
        self.discard(
            (reply_id, *(reply for error in errors for reply in error[1:])),
            bot_ids=(*discarded, *(error[0] for error in errors)),
        )

    def forget_filter_prompts(self, thread):
        prompts = self.panel_messages.pop((thread, "filter_prompts"), ())
        for prompt in prompts:
            self.filter_inputs.pop(prompt, None)
        if prompts:
            self.save_panel_messages()

    def filter_panel_current(self, destination, panel, revision):
        return (
            self.settings_panel_current(destination, panel)
            and self.generation_settings.get("content_filter_revision", 0) == revision
        )

    def handle_filter_callback(self, query, data):
        scope, _, action = data.partition(":")
        message = query["message"]
        user = query["from"]
        user_id = user.get("id")
        destination, panel = message.get("message_thread_id"), message["message_id"]
        revision = self.generation_settings.get("content_filter_revision", 0)
        if (
            scope != f"{self.chat_id:x}"
            or message.get("chat", {}).get("id") != self.chat_id
            or not self.tuning.own_message(message)
            or not self.is_admin(user_id)
            or not self.filter_panel_current(destination, panel, revision)
        ):
            return
        probe = self.filter_probe
        if probe is not None and not self.filter_panel_current(
            probe.destination, probe.panel, probe.revision
        ):
            self.filter_probe = None
            probe.future.cancel()
        if action == "back":
            try:
                self.edit(message["message_id"], *self.settings_view())
            finally:
                self.clean_filter_messages(destination, owner=user_id)
            return
        if action == "show":
            self.show_filter_terms(message)
            return
        if action == "edit":
            name = html.escape(user.get("first_name") or str(user_id))
            mention = f'<a href="tg://user?id={user_id}">{name}</a>'
            result = telegram_request(
                self.api,
                "sendMessage",
                {
                    **target(message),
                    "text": f"{self.tr('filter_input_title')}\n{mention}\n{html.escape(self.tr('filter_input_hint'))}",
                    "parse_mode": "HTML",
                    "reply_markup": force_reply(selective=True),
                },
                timeout=5,
            )["result"]
            prompt = self.sent_panel_id(result, destination)
            self.record_settings_prompt(prompt)
            if not self.filter_panel_current(destination, panel, revision):
                return
            self.clean_filter_messages(destination, owner=user_id, orphaned=True)
            if not self.filter_panel_current(destination, panel, revision):
                return
            self.filter_inputs[prompt] = FilterInput(
                user_id, destination, panel, revision
            )
            self.record_panel(
                destination,
                "filter_prompts",
                (*self.panel_ids(destination, "filter_prompts"), prompt),
            )
            return
        note = None
        if action in ("on", "image-on") and not self.generation_settings.get(
            "content_filter_terms"
        ):
            note = "filter_empty"
        elif action in ("on", "off"):
            if not self.save_generation_settings(
                content_filter_enabled=action == "on",
                content_filter_output_enabled=self.filter_output_enabled(),
            ):
                note = "settings_save_failed"
        elif (
            action == "image-on"
            and self.filter_probe is None
            and not self.filter_output_enabled()
        ):
            note = tagger_readiness()
            if note is None:
                try:
                    threshold = self.tagging_threshold()
                except (
                    OSError,
                    KeyError,
                    IndexError,
                    StopIteration,
                    TypeError,
                    ValueError,
                ):
                    note = "filter_requires_tagger"
                else:
                    if (
                        type(threshold) not in (int, float)
                        or not 0.05 <= threshold <= 1
                    ):
                        note = "filter_requires_tagger"
                    elif (
                        self.is_admin(user_id)
                        and self.filter_probe is None
                        and not self.filter_output_enabled()
                        and self.filter_panel_current(destination, panel, revision)
                    ):
                        future = self.renderer.submit(verify_tagger, threshold)
                        self.idle.jobs.append(future)
                        self.filter_probe = FilterProbe(
                            user_id,
                            message["message_id"],
                            destination,
                            revision,
                            future,
                        )
        elif action == "image-off":
            if self.filter_probe is not None:
                self.filter_probe.future.cancel()
                self.filter_probe = None
            if not self.save_generation_settings(content_filter_output_enabled=False):
                note = "settings_save_failed"
        elif action not in ("menu", "image-on"):
            return
        try:
            fields = self.filter_view(note)
            if self.filter_panel_current(destination, panel, revision):
                self.edit(panel, *fields)
        finally:
            if action == "menu":
                self.clean_filter_messages(destination, orphaned=True)

    def tick_filter_probe(self):
        probe = self.filter_probe
        if probe is None or not probe.future.done():
            return
        note = None
        try:
            probe.future.result()
        except Exception as error:
            logging.warning("Output tagger check failed (%s)", type(error).__name__)
            note = "filter_probe_failed"
        if self.filter_probe is not probe:
            return
        admin = self.is_admin(probe.owner)
        if self.filter_probe is not probe:
            return
        self.filter_probe = None
        if not self.filter_panel_current(
            probe.destination, probe.panel, probe.revision
        ):
            return
        if not admin:
            note = "filter_probe_stale"
        self.filter_verified = note is None
        if self.filter_verified and not self.save_generation_settings(
            content_filter_output_enabled=True
        ):
            note = "settings_save_failed"
        fields = self.filter_view(note)
        if self.filter_probe is None and self.filter_panel_current(
            probe.destination, probe.panel, probe.revision
        ):
            self.edit(probe.panel, *fields)

    def has_split_filter_term(self, terms):
        """Find a term too long for one card, or the pasted parts of a saved one."""
        if any(len(split_text(term, FILTER_CARD_LIMIT)) > 1 for term in terms):
            return True
        for saved in self.generation_settings.get("content_filter_terms") or []:
            if not isinstance(saved, str):
                continue
            cards = split_text(saved, FILTER_CARD_LIMIT)
            if len(cards) > 1:
                # Older versions could save longer terms. Parse the cards as a reply.
                parts = parse_terms("\n".join(cards))
                if len(parts) > 1 and set(parts) <= set(terms):
                    return True
        return False

    def show_filter_error(self, message, note, *, keep_reply=True):
        destination = message.get("message_thread_id")
        kind = f"filter_error:{message['from']['id']}"
        reply_id = self.setting_message_id(message, destination) if keep_reply else None
        if (
            not self.replace_panel(
                kind,
                target(message),
                {"text": note},
                retain=(reply_id,) if reply_id else (),
            )
            and reply_id
        ):
            old = self.panel_ids(destination, kind)
            self.record_panel(destination, kind, (None, reply_id))
            self.discard(old[1:], bot_ids=old[:1])

    def handle_filter_input(self, message, text, reply):
        original = message.get("reply_to_message") or {}
        if not self.tuning.own_message(original):
            return False
        prompt_id = original.get("message_id")
        pending = self.filter_inputs.get(prompt_id)
        if pending is None:
            heading = original.get("text", "").partition("\n")[0]
            destination = message.get("message_thread_id")
            known = prompt_id in self.panel_ids(destination, "filter_prompts")
            stale = known or any(
                heading == translate(language, "filter_input_title")
                for language in LANGUAGES
            )
            if stale:
                if (
                    self.setting_message_id(message, destination)
                    and original.get("chat", {}).get("id", self.chat_id) == self.chat_id
                    and original.get("message_thread_id", destination) == destination
                    and not message.get("sender_chat")
                    and self.is_admin(message.get("from", {}).get("id"))
                ):
                    self.show_filter_error(
                        message, self.tr("filter_input_stale"), keep_reply=known
                    )
                else:
                    self.tuning.send(reply, "filter_input_stale")
            return stale
        if (
            message.get("chat", {}).get("id") != self.chat_id
            or original.get("chat", {}).get("id", self.chat_id) != self.chat_id
            or original.get("message_thread_id", pending.destination)
            != pending.destination
            or message.get("from", {}).get("id") != pending.owner
            or message.get("message_thread_id") != pending.destination
            or message.get("sender_chat")
            or "external_reply" in message
            or not self.is_admin(pending.owner)
        ):
            self.tuning.send(reply, "topic_input_denied")
            return True
        destination = pending.destination
        reply_id = self.setting_message_id(message, destination)
        revision = self.generation_settings.get("content_filter_revision", 0)
        if self.filter_inputs.get(
            prompt_id
        ) is not pending or not self.settings_panel_current(destination, pending.panel):
            self.tuning.send(reply, "filter_input_stale")
            return True
        if revision != pending.revision:
            self.show_filter_error(message, self.tr("filter_input_stale"))
            return True
        terms = parse_terms(text)
        note = None
        if not terms and (
            text != "-"
            or self.generation_settings.get("content_filter_enabled")
            or self.filter_output_enabled()
        ):
            note = self.tr("filter_empty")
        elif self.has_split_filter_term(terms):
            note = self.tr("filter_term_too_long", limit=FILTER_CARD_LIMIT)
        elif not self.save_generation_settings(
            content_filter_terms=terms,
            content_filter_revision=revision + 1,
        ):
            note = self.tr("settings_save_failed")
        if note is not None:
            self.show_filter_error(message, note)
            return True

        def current_revision():
            return self.filter_panel_current(destination, pending.panel, revision + 1)

        def confirmed_panel():
            heading, keyboard = self.filter_view("filter_saved")
            return {
                "chat_id": self.chat_id,
                "message_id": pending.panel,
                "text": heading,
                "reply_markup": {"inline_keyboard": keyboard},
            }

        def replace_confirmation():
            if current_revision():
                fields = confirmed_panel()
                if current_revision():
                    del fields["message_id"]
                    replacement = self.replace_panel(
                        "settings", target(message), fields
                    )
                    if replacement is not None and replacement != pending.panel:
                        self.forget_filter_prompts(destination)

        self.clean_filter_messages(destination, owner=pending.owner, reply_id=reply_id)
        self.tuning.request(
            "editMessageText",
            confirmed_panel(),
            valid=current_revision,
            failure=replace_confirmation,
        )
        return True
