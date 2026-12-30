"""Manage group settings, status, and host controls."""

import html
import logging
import platform
import time

from app.chat.panels import NEGATIVE, SETTINGS, STATUS, TAGGER, THRESHOLDS
from app.comfy import state
from app.comfy.api import ComfyError
from app.comfy.comfy_launch import (
    PROFILE_LABELS,
    LaunchError,
    host_profiles,
    load_profile,
    save_profile,
)
from app.comfy.models import load_workflow
from app.comfy.process import comfy_queue, ensure_comfy, stop_comfy
from app.comfy.tagger import get_threshold
from app.messaging.private_menu import update_menu
from app.messaging.telegram_api import button, force_reply, rows, target
from app.messaging.telegram_api import request as telegram_request
from app.status import status
from app.translations import LANGUAGES
from app.workflow.canvas import prompt_node
from app.workflow.prompts import tidy_prompt
from app.workflow.settings import NUMBERS
from app.workflow.workflow_defaults import get_widget


class Panels:
    def language_view(self, from_settings=False):
        prefix = "lang:settings:" if from_settings else "lang:"
        keyboard = rows(
            [
                button(name, f"{prefix}{code}", code == self.language)
                for code, name in LANGUAGES.items()
            ],
            2,
        )
        if from_settings:
            keyboard.append([button(self.tr("back"), "menu:main")])
        return self.tr("choose_language"), keyboard

    def show_settings(self, note=""):
        text, keyboard = self.settings_view()
        self.send_room(
            SETTINGS,
            {
                "text": f"{note}\n\n{text}".strip(),
                "reply_markup": {"inline_keyboard": keyboard},
            },
        )

    def ask(self, name, user_id, problem=""):
        _, _, _, low, high, hint = NUMBERS[name]
        label = self.tr("batch_size") if name == "batch_size" else name
        self.asking = name, user_id
        self.send_room(
            SETTINGS,
            {
                "text": "\n".join(
                    filter(
                        None,
                        (
                            problem,
                            self.tr(
                                "ask_number", name=label, low=low, high=high, hint=hint
                            ),
                        ),
                    )
                ),
                "reply_markup": force_reply(placeholder=f"{low}–{high}"),
            },
        )

    def handle_settings(self, text, user_id):
        if self.asking is None:
            self.show_settings()
            return
        name, requester = self.asking
        if requester != user_id:
            return
        self.asking = None
        _, widget, kind, low, high, _ = NUMBERS[name]
        try:
            value = kind(text)
        except ValueError:
            value = None
        if value is None or not low <= value <= high:
            self.ask(name, user_id, self.tr("bad_number"))
            return
        if not self.save_generation_settings(**{widget: value}):
            self.show_settings(self.tr("settings_save_failed"))
            return
        label = self.tr("batch_size") if name == "batch_size" else name
        self.show_settings(self.tr("number_saved", name=label, value=value))

    # negative 房間

    def get_default_negative(self, workflow=None, *, thread_id=None):
        overrides = self.topic_overrides(thread_id)
        if "negative" in overrides:
            return overrides["negative"]
        if self.default_negative is not None:
            return self.default_negative
        if workflow is None:
            workflow = load_workflow()
        return get_widget(prompt_node(workflow, "negative"), "text")

    def show_negative(self, title="negative", *, menu=None):
        text = self.get_default_negative()
        fields = {
            "parse_mode": "HTML",
            "text": f"{self.tr(title)} ({self.tr('copy')})\n<code>{html.escape(text) or self.tr('none')}</code>\n\n"
            f"{self.tr('negative_edit')}",
            "reply_markup": {
                "inline_keyboard": [[button(self.tr("negative_show"), "negative:show")]]
            },
        }
        if menu is None:
            self.send_room(NEGATIVE, fields)
        else:
            update_menu(
                self.api,
                telegram_request,
                {**target(menu), **fields},
                menu["message_id"],
            )

    def handle_negative(self, text):
        negative = "" if text == "-" else tidy_prompt(text)
        try:
            self.save_rooms(default_negative=negative)
        except OSError as error:
            logging.warning(
                "Could not save the default negative prompt for chat %s (%s)",
                self.chat_id,
                type(error).__name__,
            )
            self.show_negative("negative_save_failed")
        else:
            self.default_negative = negative
            self.show_negative("negative_saved")

    # wd tagger 房間

    def tagging_threshold(self):
        if "tag_threshold" in self.generation_settings:
            return self.generation_settings["tag_threshold"]
        threshold = get_threshold()
        if self.initialized:
            self.save_generation_settings(tag_threshold=threshold)
        return threshold

    def threshold_view(self, note="threshold"):
        current = self.tagging_threshold()
        text = f"{self.tr(note)}\n{self.tr('current', value=f'{current:g}')}\n\n{self.tr('threshold_help')}"
        buttons = [
            button(value, f"threshold:{value}", float(value) == current)
            for value in THRESHOLDS
        ]
        return text, rows(buttons, 3)

    def show_threshold(self, *note):
        text, keyboard = self.threshold_view(*note)
        self.send_room(
            TAGGER, {"text": text, "reply_markup": {"inline_keyboard": keyboard}}
        )

    def handle_threshold(self, text):
        try:
            value = float(text)
        except ValueError:
            value = None
        if value is None or not 0.05 <= value <= 1:
            self.show_threshold("threshold_range")
            return
        saved = self.save_generation_settings(tag_threshold=value)
        self.show_threshold("threshold_saved" if saved else "settings_save_failed")

    # bot status 房間

    def status_view(self):
        queue, jobs = comfy_queue(), self.idle.pending_render()
        if queue is None:
            text = self.tr("booting" if self.booting or jobs else "offline")
        elif queue or jobs:
            text = self.tr("busy", jobs=jobs)
        elif not self.idle.shows_stop_time():
            text = self.tr("external")
        else:
            closing = time.localtime(
                time.time() + self.idle.deadline - time.monotonic()
            )
            text = self.tr("idle", time=time.strftime("%H:%M", closing))
        return text, [
            [
                button(self.tr("power_on"), "power:on"),
                button(self.tr("power_off"), "power:off"),
            ],
            [button(self.tr("refresh"), "power:refresh")],
        ]

    def show_status(self):
        with self.status_lock:
            text, keyboard = self.status_view()
            sent = self.send_room(
                STATUS, {"text": text, "reply_markup": {"inline_keyboard": keyboard}}
            )
            self.rooms[STATUS]["panel"] = sent["message_id"]
            self.save_rooms()
            self.status_text = text

    def refresh_status(self):
        """狀態有變才改寫看板，不另外發訊息。"""
        with self.status_lock:
            panel = self.rooms.get(STATUS, {}).get("panel")
            text, keyboard = self.status_view()
            if panel and text != self.status_text:
                self.edit(panel, text, keyboard)
                self.status_text = text

    def launch_entry(self):
        return button(self.tr("launch_title"), f"launch:{self.chat_id:x}:menu")

    def launch_view(self, error=None):
        try:
            selected = load_profile(state.COMFY_PROFILE)
        except LaunchError as problem:
            selected = None
            error = error or str(problem)
        choices = host_profiles(platform.system(), platform.machine())
        title = self.tr("launch_help")
        if selected not in choices and selected is not None:
            error = error or "launch_profile_mismatch"
        if error:
            title = self.tr(error) + "\n\n" + title
        keyboard = rows(
            [
                button(
                    self.tr(PROFILE_LABELS[value]),
                    f"launch:{self.chat_id:x}:{value}",
                    value == selected,
                )
                for value in choices
            ],
            2,
        )
        keyboard.append([button(self.tr("power_on"), "power:on")])
        return title, keyboard

    def handle_launch_profile(self, query, data):
        scope, _, value = data.partition(":")
        if scope != f"{self.chat_id:x}" or not self.tuning.own_message(
            query["message"]
        ):
            return
        if not self.is_admin(query["from"].get("id")):
            return
        error = None
        if value in host_profiles(platform.system(), platform.machine()):
            try:
                save_profile(state.COMFY_PROFILE, value)
            except OSError:
                error = "launch_save_failed"
        elif value != "menu":
            return
        self.edit(query["message"]["message_id"], *self.launch_view(error))

    def boot(self):
        try:
            ensure_comfy()
            self.send_room(STATUS, {"text": self.tr("launch_ready")})
        except ComfyError as error:
            status.failed("boot_failed" if error.values else str(error))
            self.send_room(STATUS, {"text": self.tr(str(error))})
        except Exception as error:  # 執行緒內的例外不記錄就會消失
            status.failed("boot_failed")
            logging.error("Startup failed (%s): %s", type(error).__name__, error)
        finally:
            self.booting = False

    def handle_power(self, value):
        if value == "on" and comfy_queue() is None and not self.booting:
            self.booting = True
            self.idle.jobs.append(self.renderer.submit(self.boot))
        elif value == "off":
            pending, busy = self.idle.pending_render(), comfy_queue()
            if busy is not None:
                try:
                    stop_comfy(pending or busy)
                except ComfyError as error:
                    self.send_room(STATUS, {"text": self.tr(str(error))})
            elif pending:
                self.send_room(STATUS, {"text": self.tr("stop_busy")})
        self.status_text = None
        self.refresh_status()
