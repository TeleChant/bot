"""Show job progress and cancellation controls in Telegram."""

import logging
import threading
import time
from http.client import HTTPException
from urllib.error import HTTPError

from app.chat.covers import JobState, cover_button
from app.comfy.api import post_comfy
from app.comfy.jobs import Cancelled
from app.messaging.telegram_api import button
from app.messaging.telegram_api import request as telegram_request
from app.status import status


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
        self.saved_workflow = False
        self.chat_id = reply["chat_id"]
        self.message_id = None
        self.note = ""  # Stays above every later text.
        self.shown = text
        self.edited = time.monotonic()
        self.sampling = None  # （節點, 開始時間, 開始步數）
        self.samplers = 0
        self.executing = None  # 正在執行的節點類型，progress 事件本身不帶
        self.cancelled = False
        self.process = None
        self.prompt_id = None
        if restored is not None:
            self.keep(restored)
            self.message_id = restored.data["progress_id"]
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

    def keep(self, saved):
        """Use this record to go on after a restart."""
        self.saved = saved
        if self.cover is not None:
            self.cover.saved = saved

    def call(self, method, fields, *, final=False, timeout=30):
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
                        method, fields, final=True, timeout=self.edit_timeout(True)
                    )
                )
            logging.warning(
                "Could not update progress (%s)",
                getattr(error, "code", type(error).__name__),
            )

    def keyboard(self):
        row = []
        if self.cover is not None:
            row.append(cover_button(self.cover.covered, self.owner))
        if not self.sending:
            row.append(button(self.tr("cancel"), "cancel:"))
        return {"inline_keyboard": [row] if row else []}

    def draw_buttons(self):
        """Show the current choice. Return False if the message is being edited."""
        if not self.message_lock.acquire(blocking=False):
            return False
        try:
            if self.message_id and self.closed is None:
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
        if self.cancelled:
            raise Cancelled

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

    def cancel(self):
        with self.send_lock:
            if self.sending:
                self.cancel_wanted = True  # In case it must be sent again.
                return
            self.cancelled = True
            if self.saved is not None:
                self.saved.remove()
        prompt_id, process = self.prompt_id, self.process
        if prompt_id:
            self.stop_prompt(prompt_id)
        if process:
            process.terminate()

    def stop_prompt(self, prompt_id):
        """只停這一個工作，不影響網頁介面送出的其他工作。"""
        post_comfy("queue", {"delete": [prompt_id]})
        post_comfy("interrupt", {"prompt_id": prompt_id})

    def show(self, text, final=False, timeout=None):
        if self.saved is not None and self.saved.leaving:
            return  # The next start goes on with this message.
        if self.note:
            text = f"{self.note}\n\n{text}"
        with self.message_lock:
            if final:
                self.closed = time.monotonic()
            timeout = timeout or self.edit_timeout(final)
            if self.message_id and text != self.shown and timeout is not None:
                markup = {} if final else {"reply_markup": self.keyboard()}
                if (
                    self.call(
                        "editMessageText",
                        {"message_id": self.message_id, "text": text, **markup},
                        final=final,
                        timeout=timeout,
                    )
                    is not None
                ):
                    self.shown = text
                self.edited = time.monotonic()

    def on_event(self, event):
        now = time.monotonic()
        if event.get("type") == "queued":
            prompt_id = self.prompt_id = event["prompt_id"]
            if self.saved is not None:
                self.saved.save(prompt_id=prompt_id)
            if self.cancelled:  # 取消時還沒拿到工作 ID
                self.stop_prompt(prompt_id)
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
        if (
            self.saved is not None
            and not self.saved_workflow
            and self.saved.data["kind"] == "image"
            and self.saved.data["stage"] == "running"
        ):
            from app.chat.saved_jobs import saved_workflow

            self.saved_workflow = True
            self.saved.save(argument=saved_workflow(workflow), fixed_models=True)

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
