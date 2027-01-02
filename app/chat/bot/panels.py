"""Manage group settings, status, and host controls."""

import html
from http.client import HTTPException
import logging
import platform
import time
from urllib.error import HTTPError

from app.chat.bot.panel_messages import NETWORK_WAIT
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
from app.comfy.folders import verify_desktop
from app.comfy.models import load_workflow
from app.comfy.process import comfy_queue, ensure_comfy, stop_comfy
from app.comfy.tagger import get_threshold
from app.messaging.private_menu import update_menu
from app.messaging.telegram_api import button, force_reply, rows, target, telegram_error
from app.messaging.telegram_api import request as telegram_request
from app.status import status
from app.translations import LANGUAGES
from app.workflow.canvas import prompt_node
from app.workflow.prompts import tidy_prompt
from app.workflow.settings import NUMBERS
from app.workflow.workflow_defaults import get_widget

STATUS_RECOVERY_ATTEMPTS = 3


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

    def show_settings(
        self, note="", *, message=None, authorized=False, activating=False
    ):
        room = (
            SETTINGS if message is None or self.room_of(message) == SETTINGS else None
        )
        place = self.room_target(room) if room else target(message)
        text, keyboard = self.settings_view()
        return self.replace_panel(
            "settings",
            place,
            {
                "text": f"{note}\n\n{text}".strip(),
                "reply_markup": {"inline_keyboard": keyboard},
            },
            room=room,
            trigger=message if authorized else None,
            activating=activating,
        )

    def ask(self, name, user_id, origin, problem="", *, reply_id=None):
        _, _, _, low, high, hint = NUMBERS[name]
        label = self.tr("batch_size") if name == "batch_size" else name
        place = self.room_target(SETTINGS)
        sent = self.send_room(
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
            timeout=5,
        )
        previous = self.asking.get(user_id)
        destination = self.rooms[SETTINGS]["thread"]
        prompt = self.sent_panel_id(sent, destination)
        self.asking[user_id] = name, origin, prompt, destination
        self.remember(prompt, own=True)
        old = ()
        if previous and previous[3] == place.get("message_thread_id") == destination:
            old = (previous[2],)
            self.forget_settings_messages(*old, reply_id)
        self.discard((reply_id,), bot_ids=old)

    def cancel_number_input(self, user_id):
        pending = self.asking.pop(user_id, None)
        if pending and pending[3] == self.rooms[SETTINGS]["thread"]:
            self.forget_settings_messages(pending[2])
            self.discard(bot_ids=(pending[2],))

    def handle_settings(self, text, user_id, message):
        pending = self.asking.get(user_id)
        if pending is None:
            if not self.asking:
                self.show_settings()
            return
        name, origin, prompt, destination = pending
        if destination != message.get("message_thread_id"):
            return
        replied = (message.get("reply_to_message") or {}).get("message_id")
        # Without a reply, Telegram names the message that started the topic.
        if replied not in (None, destination, prompt):
            return  # Such as another member's prompt, which can still be there.
        _, widget, kind, low, high, _ = NUMBERS[name]
        try:
            value = kind(text)
        except ValueError:
            value = None
        reply_id = self.setting_message_id(message, destination)
        if value is None or not low <= value <= high:
            self.ask(name, user_id, origin, self.tr("bad_number"), reply_id=reply_id)
            return
        if not self.save_generation_settings(**{widget: value}):
            note = self.tr("settings_save_failed")
        else:
            label = self.tr("batch_size") if name == "batch_size" else name
            note = self.tr("number_saved", name=label, value=value)
        try:
            sent = self.show_settings(note)
        finally:
            del self.asking[user_id]
        if sent:
            self.forget_settings_messages(prompt)
            self.discard(bot_ids=(prompt,))
        if origin != destination:
            panel = self.current_panel(origin, "settings")
            if panel is not None:
                try:
                    self.edit(panel, *self.settings_view())
                except (OSError, HTTPException, ValueError):
                    pass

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

    def show_negative(
        self, title="negative", *, menu=None, trigger=None, activating=False
    ):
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
            self.replace_panel(
                "negative",
                self.room_target(NEGATIVE),
                fields,
                room=NEGATIVE,
                trigger=trigger,
                activating=activating,
            )
        else:
            replacement = update_menu(
                self.api,
                telegram_request,
                {**target(menu), **fields},
                menu["message_id"],
            )
            thread = menu.get("message_thread_id")
            if replacement != menu["message_id"]:
                previous = self.panel_ids(thread, "negative")
                self.record_panel(thread, "negative", (replacement,))
                self.discard(menus=previous)

    def handle_negative(self, text, message):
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
            self.show_negative("negative_saved", trigger=message)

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

    def show_threshold(self, *note, trigger=None, activating=False):
        text, keyboard = self.threshold_view(*note)
        self.replace_panel(
            "threshold",
            self.room_target(TAGGER),
            {"text": text, "reply_markup": {"inline_keyboard": keyboard}},
            room=TAGGER,
            trigger=trigger,
            activating=activating,
        )

    def handle_threshold(self, text, message):
        try:
            value = float(text)
        except ValueError:
            value = None
        if value is None or not 0.05 <= value <= 1:
            # Words are more likely to be chat than a threshold.
            self.show_threshold(
                "threshold_range", trigger=message if value is not None else None
            )
            return
        saved = self.save_generation_settings(tag_threshold=value)
        self.show_threshold(
            "threshold_saved" if saved else "settings_save_failed",
            trigger=message if saved else None,
        )

    # bot status 房間

    def status_view(self, *, configured=True):
        desktop = state.desktop_mode()
        queue = comfy_queue() if configured else None
        jobs = self.idle.pending_render()
        if queue is None:
            key = (
                "comfy_desktop_start"
                if desktop
                else "booting" if self.booting or jobs else "offline"
            )
            text = self.tr(key)
        elif queue or jobs:
            text = self.tr("busy", jobs=jobs)
        elif desktop or not self.idle.shows_stop_time():
            text = self.tr("external")
        else:
            closing = time.localtime(
                time.time() + self.idle.deadline - time.monotonic()
            )
            text = self.tr("idle", time=time.strftime("%H:%M", closing))
        if desktop and queue is not None:
            text += "\n" + self.tr("host_comfy_desktop_writes")
        elif not desktop and state.GPU_NOTICE is not None:
            text += "\n" + self.tr(state.GPU_NOTICE)
        keyboard = [[button(self.tr("refresh"), "power:refresh")]]
        if not desktop:
            keyboard.insert(
                0,
                [
                    button(self.tr("power_on"), "power:on"),
                    button(self.tr("power_off"), "power:off"),
                ],
            )
        return text, keyboard

    def status_panel_view(self, thread, *, configured=True):
        text, keyboard = self.status_view(configured=configured)
        if thread is None and self.jobs_topics is not None:
            if url := self.jobs_topics.invitation_for(self):
                keyboard.append([{"text": self.tr("jobs_topic_apply"), "url": url}])
        return text, keyboard

    def show_status(self, *, activating=False, configured=True):
        with self.status_lock:
            room = self.rooms[STATUS]
            thread = room["thread"]
            text, keyboard = self.status_view(configured=configured)
            panel = self.current_panel(thread, "status", room.get("panel"))
            if (
                thread is None
                and panel
                and panel != self.status_missing
                and self.jobs_topics is not None
                and not self.jobs_topics.local_display()
            ):
                # Clear the old invitation while its ID is still tracked.
                if (
                    not self.edit_general_status(panel, text, keyboard)
                    and self.status_missing != panel
                ):
                    return
            sent = self.replace_panel(
                "status",
                self.room_target(STATUS),
                {"text": text, "reply_markup": {"inline_keyboard": keyboard}},
                room=STATUS,
                legacy=room.get("panel"),
                activating=activating,
            )
            if sent:
                self.status_missing = None
                self.status_recover_after = 0
                self.status_recovery_attempts = 0
                self.status_probe_view = None
                self.status_snapshot = sent, text, keyboard
            return sent

    def edit_general_status(self, panel, text, keyboard):
        self.status_snapshot = None
        try:
            response = telegram_request(
                self.api,
                "editMessageText",
                {
                    "chat_id": self.chat_id,
                    "message_id": panel,
                    "text": text,
                    "reply_markup": {"inline_keyboard": keyboard},
                },
                timeout=5,
            )
            if not isinstance(response, dict) or not response.get("result"):
                return False
        except HTTPError as error:
            with error:
                description, _ = telegram_error(error)
            if error.code in (400, 404) and "message to edit not found" in description:
                self.status_missing = panel
                return False
            if error.code != 400 or "message is not modified" not in description:
                raise
        self.status_snapshot = panel, text, keyboard
        return True

    def refresh_status(self, *, configured=True):
        with self.status_lock:
            room = self.rooms.get(STATUS)
            if room is None:
                return
            thread = room["thread"]
            panel = self.current_panel(thread, "status", room.get("panel"))
            verified = (
                thread is None
                and self.jobs_topics is not None
                and self.jobs_topics.invitation_for(self)
            )
            now = time.monotonic()
            if not panel or (thread is None and panel == self.status_missing):
                if (
                    not verified
                    or self.status_recovery_attempts >= STATUS_RECOVERY_ATTEMPTS
                    or now < self.status_recover_after
                ):
                    return
                self.status_recovery_attempts += 1
                self.status_recover_after = now + NETWORK_WAIT
                panel = self.show_status(configured=configured)
                if not panel:
                    return
            text, keyboard = self.status_panel_view(thread, configured=configured)
            snapshot = panel, text, keyboard
            unchanged = snapshot == self.status_snapshot
            probing = verified and (unchanged or snapshot == self.status_probe_view)
            if probing and now < self.status_revalidate_after:
                return
            if unchanged and not probing:
                return
            if thread is None:
                # An uncertain periodic probe retries on the same cadence. A changed
                # view, including a revoked invitation, can still be applied immediately.
                self.status_probe_view = snapshot if probing else None
                self.status_revalidate_after = now + NETWORK_WAIT
                if self.edit_general_status(panel, text, keyboard):
                    self.status_probe_view = None
            else:
                self.edit(panel, text, keyboard)
                self.status_snapshot = snapshot

    def launch_entry(self, prefix=""):
        return button(self.tr("launch_title"), f"{prefix}launch:{self.chat_id:x}:menu")

    def desktop_power_notice(self):
        try:
            verify_desktop()
        except ComfyError as error:
            return self.tr(str(error))
        return self.tr("host_comfy_desktop_writes")

    def launch_view(self, error=None, *, prefix=""):
        if state.desktop_mode():
            return self.desktop_power_notice(), []
        try:
            selected = load_profile(state.COMFY_PROFILE)
        except LaunchError as problem:
            selected = None
            error = error or str(problem)
        system = platform.system()
        choices = host_profiles(system, platform.machine())
        title = self.tr("launch_help")
        if selected not in choices and selected is not None:
            error = error or "launch_profile_mismatch"
        if error:
            title = self.tr(error) + "\n\n" + title
        keyboard = rows(
            [
                button(
                    self.tr(PROFILE_LABELS[value]),
                    f"{prefix}launch:{self.chat_id:x}:{value}",
                    value == selected,
                )
                for value in choices
            ],
            2,
        )
        if system in {"Windows", "Linux"} and not state.EXTERNAL_COMFY:
            keyboard.append(
                [button(self.tr("gpu_title"), f"launch-gpu:{self.chat_id:x}:open")]
            )
        keyboard.append([button(self.tr("power_on"), prefix + "power:on")])
        return title, keyboard

    def handle_launch_profile(self, query, data, *, prefix=""):
        scope, _, value = data.partition(":")
        if scope != f"{self.chat_id:x}" or not self.tuning.own_message(
            query["message"]
        ):
            return
        if not self.is_admin(query["from"].get("id")):
            return
        error = None
        if state.desktop_mode():
            self.edit(query["message"]["message_id"], *self.launch_view(prefix=prefix))
            return
        if value in host_profiles(platform.system(), platform.machine()):
            try:
                save_profile(state.COMFY_PROFILE, value)
            except OSError:
                error = "launch_save_failed"
        elif value != "menu":
            return
        self.edit(
            query["message"]["message_id"], *self.launch_view(error, prefix=prefix)
        )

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
        if state.desktop_mode() and value in {"on", "off"}:
            self.send_room(STATUS, {"text": self.desktop_power_notice()})
        elif value == "on" and comfy_queue() is None and not self.booting:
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
        self.status_snapshot = None
        self.refresh_status()
