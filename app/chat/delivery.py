"""Deliver completed Telegram replies in order on one worker."""

import hashlib
import logging
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from threading import Condition
from time import monotonic, sleep
from urllib.error import HTTPError

from app.comfy.api import ComfyError
from app.messaging.errors import RequestNotSent
from app.messaging.telegram_api import (
    interrupt_poll,
    telegram_error,
)
from app.status import status

RETRY_SECONDS = 2
STOP_SECONDS = 15  # For an outage that begins after the polling has ended.
CONNECT_SECONDS = 30
OFFLINE_EDIT_SECONDS = 5
LIMITED_ATTEMPTS = 4  # How often a stop waits for a limited group.
LIMITED_SECONDS = 60


class LeaveReply(Exception):
    """Keep a prepared reply for the next Bot session."""


@dataclass
class PreparedImage:
    path: str | None
    output_ref: tuple | None
    digest: str | None = None
    buttons: bool = False
    notice: str | None = None
    file: object = field(default=None, repr=False)
    content: bytes | None = field(default=None, repr=False)
    message_id: int | None = None
    uncertain_attempts: int = 0
    telegram_photo: dict | None = None

    def read(self):
        if self.file is not None:
            self.file.seek(0)
            return self.file.read()
        if self.path is None:
            return self.content
        try:
            content = Path(self.path).read_bytes()
        except OSError:
            raise ComfyError("image_retrieve_failed") from None
        if (
            self.digest is not None
            and hashlib.sha256(content).hexdigest() != self.digest
        ):
            raise ComfyError("image_retrieve_failed")
        return content


@dataclass
class PreparedReply:
    images: list[PreparedImage] = field(default_factory=list)
    total: int = 0
    unavailable: int = 0
    can_upscale: bool = False
    text: str | None = None
    message_id: int | None = None
    uncertain_attempts: int = 0
    next_image: int = 0

    @property
    def sent_count(self):
        return sum(image.message_id is not None for image in self.images)

    @property
    def has_uncertain(self):
        return self.uncertain_attempts or any(
            image.uncertain_attempts for image in self.images[self.next_image :]
        )

    def release(self):
        for image in self.images:
            image.content = None
            if image.file is not None:
                image.file.close()
                image.file = None


@dataclass(eq=False)
class PendingReply:
    group: object
    reply: dict
    progress: object
    result: PreparedReply
    future: object
    offline: bool = False
    given_up: bool = False
    limited: int = 0  # Since the stop.

    def complete(self):
        self.result.release()
        if self.progress.closed is None:
            self.progress.closed = monotonic()
        self.future.set_result(None)


class Delivery:
    def __init__(self, *, polling=False):
        self.changed = Condition()
        self.pending = []
        self.polling = polling
        self.outage = 0
        self.drained_outage = 0
        self.waiting_for_poll = False
        self.final_edits = deque()
        self.resume = {}
        self.retry_at = None
        self.ending = False  # The polling has ended. Images can still come.
        self.stopping = False
        self.deadline = None  # For one outage after the polling has ended.
        self.tell_until = None  # For the last edits after the polling has ended.
        self.abandoned = False
        self.sending = None
        self.rendering = None
        self.render_progress = None
        self.keep = None
        self.keep_progress = None
        self.draining_current = False
        self.restoring = False
        self.stop_requested = lambda: False
        self.worker = ThreadPoolExecutor(1, thread_name_prefix="telegram-delivery")

    def __enter__(self):
        self.draining = self.worker.submit(self.work)
        return self

    def __exit__(self, *_):
        self.end_polling()
        with self.changed:
            self.stopping = True
            self.changed.notify()
        # Stay interruptible on Windows while the delivery worker drains.
        while not self.draining.done():
            sleep(0.1)
        self.worker.shutdown(wait=False)

    def end_polling(self, *, keep_current=False, offline=False):
        """Nothing tells anymore when an outage is over, so what waits is given up."""
        with self.changed:
            if not self.ending:
                if keep_current:
                    self.draining_current = True
                    self.keep = (
                        None
                        if self.restoring
                        else self.rendering
                        or self.sending
                        or (self.pending[0].future if self.pending else None)
                    )
                    if self.keep is not None:
                        self.keep_progress = (
                            self.render_progress
                            if self.keep is self.rendering
                            else next(
                                (
                                    job.progress
                                    for job in self.pending
                                    if job.future is self.keep
                                ),
                                None,
                            )
                        )
                    for job in self.pending:
                        if job.future is not self.keep and not job.progress.cancelled:
                            job.given_up = True
                self.ending = True
                if offline or self.waiting_for_poll:
                    self.abandon()
                self.changed.notify_all()

    def start_render(self, future, progress):
        with self.changed:
            self.changed.wait_for(lambda: not self.restoring or self.ending)
            if self.ending or self.stop_requested():
                future.cancel()
                return False
            if not future.running() and not future.set_running_or_notify_cancel():
                return False
            self.rendering = future
            self.render_progress = progress
            return True

    def finish_render(self, future):
        with self.changed:
            if self.rendering is future:
                self.rendering = None
                self.render_progress = None

    def abandon(self):
        images = sum(
            len(job.result.images) - job.result.next_image for job in self.pending
        )
        logging.warning(
            "Stopped while Telegram was unreachable. %s images were not sent (%s replies pending).",
            images,
            len(self.pending),
        )
        for job in self.pending:
            job.given_up = True
        self.release_given_up()
        self.abandoned, self.waiting_for_poll = True, False
        self.retry_at = self.deadline = None

    def release_given_up(self):
        for job in [job for job in self.pending if job.given_up]:
            if job.future is not self.sending:  # Otherwise when that has ended.
                self.pending.remove(job)
                job.complete()

    def connected(self):
        with self.changed:
            if self.ending:
                self.retry_at = self.deadline = None

    def edit_timeout(self, final):
        """Return how long a progress edit may take, or None to leave it out."""
        if self.abandoned:
            return None
        if self.ending and self.retry_at is not None:
            return STOP_SECONDS if final else None
        if self.waiting_for_poll:
            return OFFLINE_EDIT_SECONDS if final else None
        return CONNECT_SECONDS

    def add(self, group, reply, progress, result, future):
        with self.changed:
            self.pending.append(
                PendingReply(
                    group,
                    reply,
                    progress,
                    result,
                    future,
                    offline=self.retry_at is not None,
                    given_up=self.abandoned
                    or self.draining_current
                    and future is not self.keep,
                )
            )
            self.changed.notify()

    def wake(self):
        with self.changed:
            self.changed.notify()

    def poll_start(self):
        with self.changed:
            return (self.outage if self.waiting_for_poll else None), monotonic()

    def poll_failed(self):
        """Hold pending replies until polling drains the updates after an outage."""
        with self.changed:
            if not self.waiting_for_poll:
                self.outage += 1
                self.waiting_for_poll = True

    def poll_done(self, outage, started):
        with self.changed:
            self.restoring = False
            if self.waiting_for_poll and outage == self.outage:
                self.drained_outage = outage
                self.waiting_for_poll = False
            self.changed.notify_all()
            if self.final_edits and self.final_edits[0][0] <= started:
                return self.final_edits.popleft()[1]

    def defer_final(self, edit):
        with self.changed:
            if self.abandoned:
                return
            if not self.ending:
                self.final_edits.append((monotonic(), edit))
                return
            now = monotonic()
            if self.tell_until is None:
                self.tell_until = now + STOP_SECONDS
            again = now + RETRY_SECONDS < self.tell_until
        if again:  # No polling thread is left to do it later.
            sleep(RETRY_SECONDS)
            edit()
        else:
            logging.warning("Stopped before a chat could be told how its job ended")

    def take(self):
        with self.changed:
            while True:
                self.release_given_up()
                if self.stopping and not self.pending:
                    break
                now = monotonic()
                for job in self.pending:
                    if job.progress.cancelled:
                        self.sending = job.future
                        return job, CONNECT_SECONDS
                if self.waiting_for_poll or (
                    not self.ending and (self.restoring or self.stop_requested())
                ):
                    self.changed.wait()
                    continue
                if self.deadline is not None and now >= self.deadline:
                    self.abandon()
                    continue
                self.resume = {
                    chat: due for chat, due in self.resume.items() if due > now
                }
                limit = CONNECT_SECONDS
                if self.deadline is not None:
                    limit = min(limit, self.deadline - now)
                times = []
                for job in self.pending:
                    due = max(self.retry_at or 0, self.resume.get(job.group.chat_id, 0))
                    if self.ending and (
                        job.limited > LIMITED_ATTEMPTS or due - now > LIMITED_SECONDS
                    ):
                        self.sending = job.future
                        return job, None
                    if due <= now:
                        self.sending = job.future
                        return job, limit
                    times.append(due)
                if self.deadline is not None:
                    times.append(self.deadline)
                self.changed.wait(min(times) - now if times else None)
        return None, None

    def give_up(self, job):
        result, tr = job.result, job.group.tr
        logging.warning("Stopped while Telegram limited a group. A reply was not sent.")
        if job.progress.saved is None:
            job.progress.show(
                (
                    tr("telegram_partial", sent=result.sent_count, total=result.total)
                    if result.sent_count
                    else tr("telegram_failed")
                ),
                final=True,
            )
        with self.changed:
            self.pending.remove(job)
        job.complete()

    def work(self):
        while True:
            job, limit = self.take()
            if job is None:
                return
            try:
                if limit is None:
                    self.give_up(job)
                else:
                    self.send(job, limit)
            finally:
                with self.changed:
                    self.sending = None

    def send(self, job, limit):
        progress, group = job.progress, job.group
        waiting = group.tr(
            "delivery_waiting" if job.result.text is None else "tag_delivery_waiting"
        )
        sent = job.result.sent_count
        try:
            if job.offline and not progress.cancelled and not self.ending:
                progress.show(waiting)
            with status.doing("send"):
                group.finish(
                    lambda: group.deliver(
                        job.reply,
                        progress,
                        job.result,
                        connect_limit=limit,
                        resend=lambda: not self.ending,
                        proceed=lambda: not job.given_up
                        and (
                            self.ending
                            or not self.stop_requested()
                            or self.rendering in (None, job.future)
                        ),
                    ),
                    job.reply,
                    progress,
                    delivery=True,
                )
        except LeaveReply:
            with self.changed:
                self.pending.remove(job)
            job.complete()
            return
        except RequestNotSent:
            progress.pause_send()
            with self.changed:
                ending = self.ending or self.stop_requested()
                if job.given_up or (
                    ending and progress.saved is not None and job.result.has_uncertain
                ):
                    job.given_up = True
                    self.pending.remove(job)
                    job.complete()
                    return
                first = self.retry_at is None
                if job.result.sent_count > sent:
                    self.deadline = None
                self.retry_at = monotonic() + RETRY_SECONDS
                self.outage += 1
                self.waiting_for_poll = self.polling and not ending
                if ending and self.deadline is None:
                    self.deadline = monotonic() + STOP_SECONDS
                for pending in self.pending:
                    pending.offline = True
            if self.waiting_for_poll:
                interrupt_poll()
            if first and not ending and not progress.cancelled:
                progress.show(waiting, timeout=OFFLINE_EDIT_SECONDS)
            return
        except HTTPError as error:  # finish propagates only HTTP 429.
            progress.pause_send()
            with error:
                _, delay = telegram_error(error)
            if not self.ending and progress.cover is not None:
                group.covers.refresh_buttons(group, progress)
            with self.changed:
                self.retry_at = None
                self.deadline = None
                self.resume[group.chat_id] = monotonic() + delay
                job.limited += self.ending
            return
        if not progress.cancelled:
            with self.changed:
                self.retry_at = None
                self.deadline = None
        with self.changed:
            self.pending.remove(job)
        if progress.saved is not None and not progress.needs_recovery:
            progress.saved.complete()
        job.complete()
