"""Show setup progress in Telegram."""

import json
import logging
import re
import time
from http.client import HTTPException
from pathlib import PurePosixPath
from urllib.error import HTTPError

from app.messaging.telegram_api import telegram_error
from app.setup.assets import BUILTIN_MODELS
from app.setup.engine import COMFY_COMMIT, COMFY_SOURCE, COMFY_VERSION
from app.setup.install_progress import (
    ProgressWarning,
    STAGES,
    install_stopping,
    model_percent,
)
from app.setup.telegram_setup.requests import ProgressUpdate, StartRequest
from app.storage.files import write_json
from app.translations import LANGUAGES, translate

# The commands that our own texts mention. Japanese has no space before them.
COMMANDS = re.compile(
    r"(?<![A-Za-z0-9_./\\~:-])/(?:start|settings)(?=$|[\s。､，、）)]|[.,](?=$|\s))"
)
PROGRESS_RATIO = re.compile(
    r" *(?:\([0-9]+/[0-9]+\)|（[0-9]+/[0-9]+）|[0-9]+(?:\.[0-9]+)?/[0-9]+(?:\.[0-9]+)? (?:MB|GB))"
)


def model_name(progress):
    if progress.model in BUILTIN_MODELS:
        return PurePosixPath(progress.model).stem
    return None


def step_name(tr, progress):
    if progress.step == "model":
        name = model_name(progress)
        return tr("install_download_model", name=name) if name else None
    return tr(f"host_status_install_{progress.step}")


def download_size(tr, size):
    if size >= 10**9:
        return tr("install_gb", size=f"{size / 10**9:.1f}")
    return tr("install_mb", size=f"{size / 10**6:.0f}")


def after_engine(tracker, progress, key):
    if tracker and tracker.engine_done:
        if progress is None or progress.step == "check":
            return (
                "setup_configuring" if key == "setup_configuring" else "setup_checking"
            )
        if progress.complete and key in ("setup_configuring", "setup_checking"):
            return key
    return None


def installation_text(start, progress, key, values):
    tr, tracker = start.group.tr, start.installation
    now = time.monotonic()
    version = f"ComfyUI v{COMFY_VERSION}"
    if progress and progress.overall_started <= now:
        started = progress.overall_started
    else:
        started = tracker.started if tracker else now
    minutes = max(0, int(now - started) // 60)
    elapsed = (
        tr("install_elapsed", minutes=minutes)
        if minutes
        else tr("install_just_started")
    )
    lines = []
    engine = tracker and tracker.backend and not tracker.engine_done
    engine_done = tracker and tracker.engine_done
    followup = after_engine(tracker, progress, key)
    if engine_done:
        lines.append(f"✅ {version}")
    if followup:
        lines.append(tr(followup))
    elif progress and progress.step == "model" and (name := model_name(progress)):
        lines.append(tr("install_downloading_model", name=name))
        if progress.total:
            done = progress.downloaded or 0
            percent = model_percent(done, progress.total, progress.complete)
            filled = min(10 if progress.complete else 9, (percent + 5) // 10)
            bar = f"{'▓' * filled}{'░' * (10 - filled)} {percent}%"
            gb = progress.total >= 10**9
            divisor, decimals = (10**9, 1) if gb else (10**6, 0)
            ratio = tr(
                "install_size_ratio",
                done=f"{done / divisor:.{decimals}f}",
                total=f"{progress.total / divisor:.{decimals}f}",
                unit="GB" if gb else "MB",
            )
            lines.append(f"{bar}  {ratio}" if done >= 10**6 else bar)
        if engine_done and progress.complete:
            lines.append(tr("setup_configuring"))
    elif engine:
        lines.append(tr("install_engine", version=version))
        if tracker.engine_events and progress and progress.step in STAGES[:5]:
            lines[-1] += tr("install_step_count", step=progress.order, total=5)
            for number, step in enumerate(STAGES[:5], 1):
                icon = (
                    "✅"
                    if number < progress.order
                    else "⏳" if number == progress.order else "▫️"
                )
                line = f"{icon} {tr(f'host_status_install_{step}')}"
                if number == progress.order and (progress.downloaded or 0) >= 10**6:
                    line += tr(
                        "install_downloaded",
                        size=download_size(tr, progress.downloaded),
                    )
                lines.append(line)
        lines.append(
            tr(
                "install_comfy_source",
                version=COMFY_VERSION,
                commit=COMFY_COMMIT,
                source=COMFY_SOURCE,
                license=f"{COMFY_SOURCE}/blob/{COMFY_COMMIT}/LICENSE",
            )
        )
    elif progress and progress.step != "model":
        lines.append(f"⏳ {step_name(tr, progress)}")
    elif not tracker:
        return tr(key, **values)
    else:
        lines.append(
            tr(
                key if key != "setup_progress" else "setup_installing",
                **({} if key == "setup_progress" else values),
            )
        )
    if (
        tracker
        and tracker.backend
        and not tracker.engine_done
        and tracker.engine_events
    ):
        hardware = {"nvidia": "NVIDIA", "amd": "AMD"}.get(tracker.backend)
        elapsed = elapsed.rstrip("。")
        punctuation = ". " if start.group.language == "en" else "。"
        elapsed += punctuation + (
            tr("install_large", hardware=hardware) if hardware else tr("install_wait")
        )
    lines.append(elapsed)
    if progress and (not engine or tracker.engine_events) and progress.stalled(now):
        lines.extend(
            ("", tr("install_stalled", minutes=int(now - progress.activity) // 60))
        )
    return "\n".join(lines)


def installation_failure(
    start, key, values, retry=False, *, progress=None, stopped=None
):
    tr = start.group.tr
    lines = [tr("install_failed")]
    if progress and not progress.complete and (step := step_name(tr, progress)):
        end = stopped if stopped is not None else time.monotonic()
        minute = int(end - progress.overall_started) // 60
        lines.append(
            tr("install_stopped_at", step=step, minute=minute)
            if minute >= 1
            else tr("install_stopped_at_step", step=step)
        )
    if key == "setup_failed_download":
        lines.append(tr("install_network_retry" if retry else "install_network_start"))
    else:
        lines.append(tr(key, **values))
    return "\n".join(lines)


def recoverable_result(tr, text, keyboard):
    if text is None:
        return None
    if keyboard:
        text = text.replace(tr("install_network_retry"), tr("install_network_start"))
        text = text.replace(tr("setup_restart_offer"), tr("setup_restart"))
        for state in ("wait", "web", "restarting"):
            key = (
                "setup_restarting"
                if state == "restarting"
                else f"setup_restart_{state}"
            )
            text = text.replace(tr(key), tr("setup_restart"))
        if "/start" not in text:
            text += "\n\n" + tr("setup_restart_again")
    # Setup results may include a local diagnostic or name. Keep other lines intact.
    return "\n".join(
        (
            "…"
            if "\\" in line
            or ("/" in COMMANDS.sub("", line) and not PROGRESS_RATIO.fullmatch(line))
            else line
        )
        for line in text.splitlines()
    )


class ProgressMessages:
    def remember_install(self, start):
        start.installation = None
        self.install_warning = ProgressWarning()
        panel = self.panels.get(start.panel)
        if panel is not None:
            self.install_messages[start.panel] = {
                "chat_id": start.group.chat_id,
                "message_id": panel,
                "panel": "options" if start.optional else "start",
            }
            language = start.group.language
            if isinstance(language, str) and language in LANGUAGES:
                self.install_messages[start.panel]["language"] = language
            self.save_installs()
        self.install_text = self.install_fields = self.install_sent = None

    def save_installs(self):
        try:
            if self.install_messages:
                write_json(self.install_file, list(self.install_messages.values()))
            else:
                self.install_file.unlink(missing_ok=True)
        except OSError:
            self.install_warning()

    def restore_interrupted(self, group_for):
        try:
            records = json.loads(self.install_file.read_text(encoding="utf-8"))
            if not isinstance(records, list):
                raise ValueError
            for record in records:
                chat, message, panel = (
                    record[key] for key in ("chat_id", "message_id", "panel")
                )
                if (
                    type(chat) is not int
                    or not -(2**52) < chat < 0
                    or type(message) is not int
                    or not 0 < message < 2**31
                    or panel not in ("start", "options")
                    or (
                        record.get("result") is not None
                        and (
                            not isinstance(record["result"], str)
                            or not 0 < len(record["result"]) <= 4096
                        )
                    )
                    or record.keys()
                    - {"chat_id", "message_id", "panel", "result", "language"}
                ):
                    raise ValueError
        except FileNotFoundError:
            return set()
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            self.save_installs()
            return set()
        starts = {}
        for record in records:
            start = StartRequest(
                group_for(record["chat_id"]),
                {},
                {},
                None,
                optional=record["panel"] == "options",
            )
            self.install_messages[start.panel] = record
            self.panels[start.panel] = record["message_id"]
            starts[start.panel] = start
        for start in starts.values():
            record = self.install_messages[start.panel]
            if "result" in record:
                self.show(
                    start,
                    text=recoverable_result(start.group.tr, record["result"], ()),
                    recovered=True,
                )
            else:
                language = record.get("language")
                text = (
                    translate(language, "install_interrupted")
                    if isinstance(language, str) and language in LANGUAGES
                    else start.group.tr("install_interrupted")
                )
                self.show(start, text=text, recovered=True)
        if not starts:
            self.save_installs()
        return set(starts)

    def show_installation(self, start, progress):
        if self.install_text is None and start.installation is None:
            return
        try:
            key, values = self.install_text or ("setup_installing", {})
            followup = after_engine(start.installation, progress, key)
            step = followup or (
                (progress.step, progress.started) if progress is not None else key
            )
            text = installation_text(start, progress, key, values)
            if text != self.install_fields:
                self.install_fields = text
                self.show(start, text=text, live=True, step=step)
        except Exception:
            self.install_warning()

    def restore_completed_progress(self, group):
        if (
            group.initialized
            and not group.start_panel_pending
            and group.start_progress_id
        ):
            self.panels[group.chat_id] = group.start_progress_id
            self.show(StartRequest(group, {}, {}, None))

    def show(
        self,
        start,
        key=None,
        *,
        text=None,
        keyboard=(),
        live=False,
        step=None,
        recovered=False,
        **values,
    ):
        """Write the message of a request, or delete it without a text."""
        if key is not None:
            text = start.group.tr(key, **values)
        if start.note:
            text = f"{start.note}\n\n{text}" if text else start.note
        fields = (
            None
            if text is None
            else {"text": text, "reply_markup": {"inline_keyboard": list(keyboard)}}
        )
        queued = self.progress.get(start.panel)
        final = (
            not live
            and start.panel in self.install_messages
            and key != "setup_activation_wait"
        )
        if final and not recovered:
            # Save the result before Telegram can acknowledge it.
            self.install_messages[start.panel]["result"] = recoverable_result(
                start.group.tr, text, keyboard
            )
            self.save_installs()
        due = max(
            queued.due if queued and (not queued.disconnected or live) else 0,
            self.cooldown.get(start.group.chat_id, 0),
        )
        self.progress[start.panel] = ProgressUpdate(
            start.group,
            start.panel,
            fields,
            due,
            attempts=queued.attempts if live and queued and queued.disconnected else 0,
            live=live,
            final=final,
            disconnected=bool(live and queued and queued.disconnected),
            step=step,
        )
        self.pump_progress(start.panel)

    def pump_progress(self, key):
        update = self.progress[key]
        pending = self.progress_inflight.get(key)
        if pending is not None:
            sent, method, panel, future = pending
            if not future.done():
                return
            del self.progress_inflight[key]
            self.progress_response(key, sent, method, panel, future.result)
            if key not in self.progress or sent is update:
                return
            update = self.progress[key]
        now = time.monotonic()
        if now < max(update.due, self.cooldown.get(update.group.chat_id, 0)):
            return
        if update.live and self.install_sent is not None:
            step, sent = self.install_sent
            if update.step == step and now - sent < 10:
                return
        chat_id = update.group.chat_id
        panel = self.panels.get(key)
        payload = {"chat_id": chat_id}
        if panel is not None:
            payload["message_id"] = panel
        if update.fields is None:
            if panel is None:
                self.finish_message(key, update, delivered=True)
                return
            method = "deleteMessage"
        else:
            payload.update(update.fields)
            method = "editMessageText" if panel is not None else "sendMessage"
        if update.live:
            self.install_sent = update.step, now
        if self.submit is not None and (update.live or update.final):
            try:
                future = self.submit(self.api, method, payload, 5)
            except Exception as error:
                self.progress_retry(key, update, error)
            else:
                self.progress_inflight[key] = update, method, panel, future
            return
        self.progress_response(
            key,
            update,
            method,
            panel,
            lambda: self.request(self.api, method, payload, timeout=5),
        )

    def progress_response(self, key, update, method, panel, response):
        chat_id = update.group.chat_id
        remembered = key == chat_id  # The group remembers this one for a restart.
        delivered = False
        try:
            response = response()
        except HTTPError as error:
            reason, retry = telegram_error(error)
            if error.code == 429 or (error.code >= 500 and panel is not None):
                update.attempts += 1
                update.due = time.monotonic() + (retry or 5)
                if error.code == 429:
                    self.cooldown[chat_id] = update.due
                if update.attempts <= 3:
                    queued = self.progress.get(key)
                    if queued is not None:
                        queued.due = max(queued.due, update.due)
                    return
            if error.code == 400 and "message to edit not found" in reason:
                if update.live:
                    self.finish_message(key, update, delivered=False)
                    return
                self.panels.pop(key, None)
                queued = self.progress.get(key)
                if queued is not None:
                    queued.due = time.monotonic() + 1
                return
            if (
                method == "deleteMessage"
                and error.code == 400
                and "not found" in reason
            ):
                self.panels.pop(key, None)
                delivered = True
                if remembered and update.group.start_progress_id == panel:
                    update.group.save_start_progress(None)
            if "message is not modified" in reason:
                delivered = True
            else:
                logging.warning(
                    "Could not update host setup progress (HTTP %s)", error.code
                )
        except Exception as error:
            self.progress_retry(key, update, error)
            return
        else:
            delivered = True
            if method == "sendMessage":
                try:
                    sent_id = response["result"]["message_id"]
                except (KeyError, TypeError) as error:
                    self.progress_retry(key, update, error)
                    return
                self.panels[key] = sent_id
                if remembered and update.group.start_progress_id is not None:
                    update.group.save_start_progress(sent_id)
            elif method == "deleteMessage":
                self.panels.pop(key, None)
                if remembered and update.group.start_progress_id == panel:
                    update.group.save_start_progress(None)
        self.finish_message(key, update, delivered)

    def progress_retry(self, key, update, error):
        queued = self.progress.get(key)
        if (
            queued is not None
            and (update.live or update.final)
            and isinstance(error, (OSError, HTTPException))
        ):
            if queued is update or queued.live:
                queued.disconnected = update.live
                queued.due = time.monotonic() + (60 if update.live else 5)
            self.install_warning()
            return
        logging.warning(
            "Could not update host setup progress (%s)", type(error).__name__
        )
        self.finish_message(key, update, delivered=False)

    def finish_message(self, key, update, delivered):
        if (
            delivered
            and update.final
            and self.progress.get(key) is update
            and key in self.install_messages
            and not install_stopping.is_set()
        ):
            del self.install_messages[key]
            self.save_installs()
            if (
                key == update.group.chat_id
                and update.group.start_progress_id == self.panels.get(key)
            ):
                update.group.save_start_progress(None)
        if self.progress.get(key) is update:
            del self.progress[key]

    def drop_panel(self, start):
        """Remove an old message, so that the next one appears at the end."""
        self.progress.pop(start.panel, None)
        panel = self.panels.pop(start.panel, None)
        if panel is None:
            return
        try:
            self.request(
                self.api,
                "deleteMessage",
                {"chat_id": start.group.chat_id, "message_id": panel},
                timeout=5,
            )
        except (OSError, HTTPException, ValueError) as error:
            logging.warning(
                "Could not delete the old host setup message (%s)",
                type(error).__name__,
            )
