"""Manage output filtering and its Telegram controls."""

import html
import logging

from app.chat.panels import FILTER_CARD_LIMIT, FilterInput, FilterProbe
from app.chat.text import split_text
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
        if self.filter_probe is not None:
            status = "filter_probe_running"
        else:
            status = tagger_readiness()
            if status is None:
                status = (
                    "filter_probe_ready"
                    if self.filter_verified
                    else "filter_probe_available"
                )
        text = "\n".join(
            (
                self.tr("filter_status", mode=mode),
                self.tr("filter_output_status", mode=output_mode),
                self.tr(status),
                self.tr("filter_help"),
            )
        )
        text += "\n\n" + (preview or self.tr("none"))
        if note and note != status:
            text = self.tr(note) + "\n\n" + text
        keyboard = [
            [
                button(
                    self.tr("filter_turn_off" if enabled else "filter_turn_on"),
                    scope + ("off" if enabled else "on"),
                )
            ]
        ]
        if output_enabled or self.filter_probe is not None:
            label = (
                "filter_probe_cancel"
                if self.filter_probe is not None
                else "filter_output_turn_off"
            )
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
        for card in cards:
            self.tuning.request(
                "sendMessage", {**target(message), "text": card, "parse_mode": "HTML"}
            )

    def cancel_filter_input(self, owner, message):
        destination = message.get("message_thread_id")
        panel = message["message_id"]
        prompts = [
            prompt
            for prompt, pending in self.filter_inputs.items()
            if (pending.owner, pending.destination, pending.panel)
            == (owner, destination, panel)
        ]
        for prompt in prompts:
            del self.filter_inputs[prompt]
        for prompt in prompts:
            self.tuning.request(
                "deleteMessage", {"chat_id": self.chat_id, "message_id": prompt}
            )

    def handle_filter_callback(self, query, data):
        scope, _, action = data.partition(":")
        message = query["message"]
        user = query["from"]
        user_id = user.get("id")
        if (
            scope != f"{self.chat_id:x}"
            or message.get("chat", {}).get("id") != self.chat_id
            or not self.tuning.own_message(message)
            or not self.is_admin(user_id)
        ):
            return
        if action == "back":
            self.cancel_filter_input(user_id, message)
            self.edit(message["message_id"], *self.settings_view())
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
            )["result"]
            self.cancel_filter_input(user_id, message)
            self.filter_inputs[result["message_id"]] = FilterInput(
                user_id,
                message.get("message_thread_id"),
                message["message_id"],
                self.generation_settings.get("content_filter_revision", 0),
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
                    else:
                        future = self.renderer.submit(verify_tagger, threshold)
                        self.idle.jobs.append(future)
                        self.filter_probe = FilterProbe(
                            user_id,
                            message["message_id"],
                            self.generation_settings.get("content_filter_revision", 0),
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
        self.edit(message["message_id"], *self.filter_view(note))

    def tick_filter_probe(self):
        probe = self.filter_probe
        if probe is None or not probe.future.done():
            return
        self.filter_probe = None
        try:
            probe.future.result()
        except Exception as error:
            self.filter_verified = False
            logging.warning("Output tagger check failed (%s)", type(error).__name__)
            note = "filter_probe_failed"
        else:
            if probe.revision != self.generation_settings.get(
                "content_filter_revision", 0
            ) or not self.is_admin(probe.owner):
                note = "filter_probe_stale"
            else:
                self.filter_verified = True
                note = (
                    None
                    if self.save_generation_settings(content_filter_output_enabled=True)
                    else "settings_save_failed"
                )
        self.edit(probe.panel, *self.filter_view(note))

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

    def handle_filter_input(self, message, text, reply):
        original = message.get("reply_to_message") or {}
        if not self.tuning.own_message(original):
            return False
        prompt_id = original.get("message_id")
        pending = self.filter_inputs.get(prompt_id)
        if pending is None:
            heading = original.get("text", "").partition("\n")[0]
            stale = any(
                heading == translate(language, "filter_input_title")
                for language in LANGUAGES
            )
            if stale:
                self.tuning.send(reply, "filter_input_stale")
            return stale
        if (
            message.get("from", {}).get("id") != pending.owner
            or message.get("message_thread_id") != pending.destination
            or message.get("sender_chat")
            or not self.is_admin(pending.owner)
        ):
            self.tuning.send(reply, "topic_input_denied")
            return True
        revision = self.generation_settings.get("content_filter_revision", 0)
        if revision != pending.revision:
            del self.filter_inputs[prompt_id]
            self.tuning.send(reply, "filter_input_stale")
            return True
        terms = parse_terms(text)
        if not terms and (
            text != "-"
            or self.generation_settings.get("content_filter_enabled")
            or self.filter_output_enabled()
        ):
            self.tuning.send(reply, "filter_empty")
            return True
        if self.has_split_filter_term(terms):
            text = self.tr("filter_term_too_long", limit=FILTER_CARD_LIMIT)
            self.tuning.request("sendMessage", {**reply, "text": text})
            return True
        if not self.save_generation_settings(
            content_filter_terms=terms,
            content_filter_revision=revision + 1,
        ):
            self.tuning.send(reply, "settings_save_failed")
            return True
        del self.filter_inputs[prompt_id]

        def confirmed_panel():
            heading, keyboard = self.filter_view("filter_saved")
            return {
                "chat_id": self.chat_id,
                "message_id": pending.panel,
                "text": heading,
                "reply_markup": {"inline_keyboard": keyboard},
            }

        self.tuning.request(
            "editMessageText",
            confirmed_panel,
            valid=lambda: self.generation_settings.get("content_filter_revision")
            == revision + 1,
            success=lambda result: (
                self.clean_input(prompt_id, message) if result else None
            ),
            failure=lambda: self.tuning.send(reply, "filter_saved"),
        )
        return True
