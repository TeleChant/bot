"""Manage group settings, status, and host controls."""

import logging
import platform
import time
from urllib.error import HTTPError

from app.chat.bot.panel_messages import NETWORK_WAIT
from app.chat.panels import STATUS, THRESHOLDS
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
from app.messaging.telegram_api import button, rows, telegram_error
from app.messaging.telegram_api import request as telegram_request
from app.status import status
from app.translations import LANGUAGES
from app.workflow.canvas import prompt_node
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

    def get_default_negative(self, workflow=None, *, thread_id=None):
        overrides = self.topic_overrides(thread_id)
        if "negative" in overrides:
            return overrides["negative"]
        if self.default_negative is not None:
            return self.default_negative
        if workflow is None:
            workflow = load_workflow()
        return get_widget(prompt_node(workflow, "negative"), "text")

    def tagging_threshold(self):
        if "tag_threshold" in self.generation_settings:
            return self.generation_settings["tag_threshold"]
        return get_threshold()

    def threshold_view(self, note="threshold"):
        current = self.tagging_threshold()
        text = f"{self.tr(note)}\n{self.tr('current', value=f'{current:g}')}\n\n{self.tr('threshold_help')}"
        buttons = [
            button(value, f"threshold:{value}", float(value) == current)
            for value in THRESHOLDS
        ]
        return text, rows(buttons, 3)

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
