"""Show job progress and cancellation controls in Telegram."""

import logging
import threading
import time
from contextlib import suppress
from http.client import HTTPException
from urllib.error import HTTPError
from uuid import uuid4

from app.chat.covers import JobState, cover_button
from app.chat.jobs_topic import RetryDisplay
from app.comfy.api import cancel_job
from app.comfy.jobs import Cancelled
from app.comfy.process import SavedJobExpired
from app.messaging.telegram_api import button
from app.messaging.telegram_api import request as telegram_request
from app.messaging.telegram_api import telegram_error
from app.status import status
from app.storage.output_folders import topic_number


class SubmissionCheckpointUnavailable(Exception):
    pass


class Progress:
    """用編輯訊息的方式顯示生圖進度；群組不支援 Telegram 的串流草稿。"""

    INTERVAL = 5

    def __init__(
        self,
        api,
        reply,
        text,
        tr,
        *,
        spoiler=None,
        owner=None,
        restored=None,
    ):
        self.defer_final = None
        self.edit_timeout = lambda final: 30
        self.api = api
        self.tr = tr
        self.cover = None if spoiler is None else JobState(spoiler)
        self.sending = self.cancel_wanted = False
        self.closed = None
        self.send_lock = threading.Lock()
        self.message_lock = threading.Lock()  # Only one thread edits the message.
        self.owner = owner
        self.saved = restored
        self.restored = restored is not None
        self.expires_at = None
        self.reviewing_output = False
        self.submission_started = False
        self.needs_recovery = False
        self.retry_recovery = None
        self.observing = False
        self.observed_outage = 0
        self.stopped_prompts = set()
        self.chat_id = reply["chat_id"]
        self.thread_id = topic_number(reply.get("message_thread_id"))
        self.job_id = uuid4().hex
        self.message_id = None
        self.jobs_topic = None
        self.channel_reference = None
        self.display_missing_id = None
        self.note = ""  # Stays above every later text.
        self.shown = text
        self.edited = time.monotonic()
        self.sampling = None  # （節點, 開始時間, 開始步數）
        self.samplers = 0
        self.executing = None  # 正在執行的節點類型，progress 事件本身不帶
        self.cancelled = False
        self.process = None
        self.prompt_id = self.original_prompt_id = None
        if restored is not None:
            self.keep(restored)
            self.message_id = restored.data["progress_id"]
            self.prompt_id = self.original_prompt_id = restored.data["prompt_id"]
            return
        sent = self.call(
            "sendMessage",
            {
                **reply,
                "text": text,
                "disable_notification": True,
                "reply_markup": self.keyboard(),
            },
        )
        if sent:
            self.message_id = sent["message_id"]
            self.verify_display_route(sent)

    def verify_display_route(self, message):
        """Use the Bot message's route when Telegram returns message metadata."""
        if isinstance(message, dict) and isinstance(chat := message.get("chat"), dict):
            if (
                chat.get("id") != self.chat_id
                or message.get("message_id") != self.message_id
                or topic_number(message.get("message_thread_id")) != self.thread_id
            ):
                self.display_missing_id = self.message_id

    def keep(self, saved):
        """Use this record to go on after a restart."""
        self.saved = saved
        if saved is not None and not saved.done:
            self.job_id = saved.path.stem.partition("-")[2]
        if self.cover is not None:
            self.cover.saved = saved

    def call(self, method, fields, *, final=False, timeout=30, current=lambda: True):
        if not current():
            return
        try:
            return telegram_request(
                self.api,
                method,
                {"chat_id": self.chat_id, **fields},
                timeout=timeout,
            )["result"]
        except (
            HTTPException,
            OSError,
            ValueError,
        ) as error:  # 進度顯示失敗不能影響生圖
            if (
                self.jobs_topic is not None
                and method == "editMessageText"
                and fields["message_id"] == self.message_id
                and isinstance(error, HTTPError)
                and error.code in (400, 404)
            ):
                with error:
                    description, _ = telegram_error(error)
                self.note_progress_error(error.code, description)
            if (
                final
                and self.defer_final
                and (
                    isinstance(error, HTTPException)
                    or isinstance(error, OSError)
                    and not isinstance(error, HTTPError)
                )
            ):
                self.defer_final(
                    lambda: self.call(
                        method,
                        fields,
                        final=True,
                        timeout=self.edit_timeout(True),
                        current=current,
                    )
                )
            logging.warning(
                "Could not update progress (%s)",
                getattr(error, "code", type(error).__name__),
            )

    def note_progress_error(self, code, description):
        if (
            self.jobs_topic is not None
            and self.display_missing_id != self.message_id
            and code in (400, 404)
            and (
                "message to edit not found" in description
                or "message_id_invalid" in description
            )
        ):
            self.display_missing_id = self.message_id
            self.jobs_topic.link_changed(self)

    def keyboard(self):
        row = []
        if self.cover is not None:
            row.append(cover_button(self.cover.covered, self.owner))
        if not self.sending:
            value = self.job_id if self.message_id is not None or self.saved else ""
            row.append(button(self.tr("cancel"), f"cancel:{value}"))
        rows = [row] if row else []
        if self.jobs_topic is not None:
            if link := self.jobs_topic.channel_button(self):
                rows.append([link])
        return {"inline_keyboard": rows}

    def sync_channel_button(self, source):
        """Reconcile any markup changes made while the optional request was in flight."""
        if not self.message_lock.acquire(blocking=False):
            return False
        try:
            if self.jobs_topic.channel_progress(source) is not self:
                return True
            markup = self.channel_markup()
        finally:
            self.message_lock.release()

        problem = None
        try:
            telegram_request(
                self.api,
                "editMessageReplyMarkup",
                {
                    "chat_id": source.chat_id,
                    "message_id": source.message_id,
                    "reply_markup": markup,
                },
                timeout=4,
                background=True,
            )
        except HTTPError as error:
            with error:
                description, delay = telegram_error(error)
            problem = error.code, description, delay

        if not self.message_lock.acquire(blocking=False):
            return False
        try:
            if self.jobs_topic.channel_progress(source) is not self:
                return True
            if problem:
                code, description, delay = problem
                self.note_progress_error(code, description)
                if self.display_missing_id == source.message_id:
                    return True
                if "message is not modified" not in description:
                    raise RetryDisplay(delay if code == 429 else 0)
            return self.channel_markup() == markup
        finally:
            self.message_lock.release()

    def channel_markup(self):
        if self.closed is None or (
            self.needs_recovery and not (self.cancelled or self.cancel_wanted)
        ):
            return self.keyboard()
        return {"inline_keyboard": []}

    def draw_buttons(self):
        """Show the current choice. Return False if the message is being edited."""
        if not self.message_lock.acquire(blocking=False):
            return False
        try:
            if self.message_id and (
                self.closed is None
                or self.needs_recovery
                and not (self.cancelled or self.cancel_wanted)
            ):
                telegram_request(
                    self.api,
                    "editMessageReplyMarkup",
                    {
                        "chat_id": self.chat_id,
                        "message_id": self.message_id,
                        "reply_markup": self.keyboard(),
                    },
                    timeout=5,
                )
        finally:
            self.message_lock.release()
        return True

    def check(self):
        if self.cancelled or self.cancel_wanted:
            raise Cancelled

    def check_age(self):
        if self.expires_at is not None and time.time() >= self.expires_at:
            raise SavedJobExpired

    def begin_send(self):
        with self.send_lock:
            self.check()
            self.sending = True

    def pause_send(self):
        with self.send_lock:
            self.sending = False
            self.cancelled = self.cancelled or self.cancel_wanted
            if self.cancelled and self.saved is not None:
                self.saved.remove()

    def cancel(self, submit=None):
        with self.send_lock:
            if self.sending:
                self.cancel_wanted = True  # In case it must be sent again.
                if self.saved is not None:
                    self.saved.remove()
                return
            self.cancelled = True
            prompt_id = self.prompt_id or self.original_prompt_id
            process = self.process
            if self.saved is not None:
                self.saved.remove()
        if prompt_id:
            self.stop_prompt(prompt_id, submit)
        if process:
            with suppress(OSError):
                process.terminate()

    def stop_prompt(self, prompt_id, submit=None):
        with self.send_lock:
            if prompt_id in self.stopped_prompts:
                return
            self.stopped_prompts.add(prompt_id)
        if submit is None:
            cancel_job(prompt_id)
        else:
            submit(cancel_job, prompt_id)

    def show(self, text, final=False, timeout=None, *, retain_controls=False):
        if self.saved is not None and self.saved.leaving:
            return  # The next start goes on with this message.
        if self.note:
            text = f"{self.note}\n\n{text}"
        with self.message_lock:
            if (not final or retain_controls) and (
                self.cancelled or self.cancel_wanted
            ):
                return
            if final:
                self.closed = time.monotonic()
            timeout = timeout or self.edit_timeout(final)
            if self.message_id and text != self.shown and timeout is not None:
                markup = (
                    {"reply_markup": {"inline_keyboard": []}}
                    if final and not retain_controls
                    else {"reply_markup": self.keyboard()}
                )
                closed = self.closed
                if (
                    self.call(
                        "editMessageText",
                        {"message_id": self.message_id, "text": text, **markup},
                        final=final,
                        timeout=timeout,
                        current=lambda: self.closed == closed,
                    )
                    is not None
                ):
                    self.shown = text
                self.edited = time.monotonic()

    def on_event(self, event):
        now = time.monotonic()
        if event.get("type") == "queued":
            with self.send_lock:
                prompt_id = self.prompt_id = event["prompt_id"]
                if not self.reviewing_output:
                    self.original_prompt_id = prompt_id
                    if self.saved is not None:
                        self.saved.save(prompt_id=prompt_id)
                cancelled = self.cancelled
            if cancelled:  # 取消時還沒拿到工作 ID
                self.stop_prompt(prompt_id)
                self.check()
            return
        if event.get("type") == "executing":
            self.executing = event.get("class_type")
        if (
            event.get("type") == "progress"
            and self.executing == "KSampler"
            and event.get("total")
        ):
            done, total = event["completed"], event["total"]
            if self.sampling is None or self.sampling[0] != event["node"]:
                self.sampling = event["node"], now, done
                self.samplers += 1
                if self.samplers == 2:
                    status.detail()
            status.progress(done, total)
            _, started, first = self.sampling
            filled = 10 * done // total
            title = self.tr("generating" if self.samplers == 1 else "upscaling")
            text = f"{title} {'▓' * filled}{'░' * (10 - filled)} {100 * done // total}%({done}/{total})"
            if done > first:
                seconds = round((now - started) / (done - first) * (total - done))
                text += "\n" + self.tr("remaining", seconds=seconds)
        elif event.get("type") == "executing" and self.executing != "KSampler":
            text = self.tr("loading" if self.sampling is None else "saving")
        else:
            return
        if now - self.edited >= self.INTERVAL:
            self.show(text)

    def on_workflow(self, workflow):
        self.check_age()
        if self.reviewing_output:
            return
        self.check()
        if self.saved is not None and self.saved.data["stage"] == "queued":
            if not self.saved.checkpoint_submission(workflow):
                self.check_age()
                raise SubmissionCheckpointUnavailable
        self.check()
        self.submission_started = True

    def close(self):
        with self.message_lock:
            self.closed = time.monotonic()
            if self.message_id:
                self.call(
                    "deleteMessage",
                    {"message_id": self.message_id},
                    final=True,
                    timeout=self.edit_timeout(True),
                )
