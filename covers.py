"""Keep sent photos covered or uncovered as last requested.

Every press only records what is wanted. One background worker makes the photos match,
so presses never wait for Telegram and never overwrite a later one.
"""

import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from http.client import HTTPException
from threading import Condition, Thread
from urllib.error import HTTPError

from telegram_api import button, telegram_error

EDIT_TIMEOUT = 5
RETRY_DELAY = 2
MAX_FAILURES = 3
MAX_RATE_LIMITS = 5
STOP_SECONDS = 20
# A press can arrive after a job ends, or before its photo is handed over.
KEEP_SECONDS = 60
PROMPT_MARKS = {"p": "positive", "n": "negative"}
ERRORS = (HTTPException, OSError, KeyError, IndexError, TypeError, ValueError)


def cover_button(tr, covered, owner, hidden_prompts):
    """Store the submitter and the hidden prompts in the button itself."""
    marks = "".join(
        mark for mark, name in PROMPT_MARKS.items() if name in hidden_prompts
    )
    return button(
        tr("uncover" if covered else "cover"),
        f"cover:{'off' if covered else 'on'}:{owner or ''}:{marks}",
    )


def cover_details(message):
    """Read the submitter and hidden prompts, or None if the photo has no button."""
    for row in (message.get("reply_markup") or {}).get("inline_keyboard", ()):
        for entry in row:
            action, *details = entry.get("callback_data", "").split(":")
            if action == "cover" and len(details) == 3:
                _, owner, marks = details
                hidden = frozenset(PROMPT_MARKS[mark] for mark in marks)
                return int(owner) if owner else None, hidden
    return None


@dataclass
class Photo:
    group: object
    message: dict
    covered: bool = False
    order: int = 0  # The press that asked for this state.
    failures: int = 0
    limits: int = 0
    job: object = None
    expires: float = 0


@dataclass
class Task:
    group: object
    run: object
    due: float = 0


@dataclass
class Notice:
    group: object
    message: dict
    key: str
    limits: int = 0


@dataclass
class JobState:
    """What the person asked for all images of one job."""

    covered: bool
    order: int = 0
    photos: list = field(default_factory=list)


class CoverUpdates:
    def __init__(self, request, *, threaded=True):
        self.request = request
        self.threaded = threaded
        self.changed = Condition()  # Guards everything below and every JobState.
        self.photos = {}
        self.tasks = OrderedDict()
        self.resume = {}  # When each rate-limited chat can be used again.
        self.order = 0
        self.noticed = set()
        self.served = {}  # Lets every chat take its turn.
        self.worker = None
        self.deadline = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stop()

    # Called by the polling and sending threads. None of these use the network.

    def set_job(self, group, progress, covered):
        with self.changed:
            self.order += 1
            job = progress.cover
            job.covered, job.order = covered, self.order
            for photo in job.photos:
                self.want(photo, covered)
            self.add_task(
                ("buttons", id(progress)), group, lambda: self.draw(group, progress)
            )

    def set_photo(self, group, message, covered):
        with self.changed:
            self.order += 1
            key = group.chat_id, message["message_id"]
            photo = self.photos.get(key)
            if photo is None:
                self.forget_old_photos()
                photo = self.photos[key] = Photo(group, message)
                photo.expires = time.monotonic() + KEEP_SECONDS
            self.want(photo, covered)

    def add_photo(self, group, message, job, sent):
        """Take over a photo that was just sent, unless a later press already did."""
        with self.changed:
            key = group.chat_id, message["message_id"]
            photo = self.photos.get(key)
            if photo is None:
                photo = self.photos[key] = Photo(group, message, sent)
            photo.job, photo.expires = job, 0
            job.photos.append(photo)
            if photo.order < job.order and (photo.order or job.covered != sent):
                self.want(photo, job.covered, job.order)

    def end_job(self, job):
        """Stop keeping a job's photos. Changes already asked for still finish."""
        with self.changed:
            for photo in job.photos:
                photo.job = None
                self.release(photo)
            job.photos.clear()

    def stop(self):
        """Finish accepted changes, or say which ones were not made."""
        with self.changed:
            self.deadline = time.monotonic() + STOP_SECONDS
            self.changed.notify_all()
        if self.worker is not None:
            self.worker.join()

    # The rest runs with the lock held, except the requests.

    def want(self, photo, covered, order=None):
        photo.covered, photo.order = covered, order or self.order
        photo.failures = photo.limits = 0
        self.add_task(
            ("photo", photo.group.chat_id, photo.message["message_id"]),
            photo.group,
            lambda: self.edit(photo),
        )

    def add_task(self, key, group, run):
        task = self.tasks.get(key)
        if task is None:
            self.tasks[key] = Task(group, run)
        else:
            task.due = 0
        if self.threaded and self.worker is None:
            self.worker = Thread(target=self.work, name="photo-covers", daemon=True)
            self.worker.start()
        self.changed.notify_all()

    def release(self, photo):
        key = photo.group.chat_id, photo.message["message_id"]
        if (
            photo.job is None
            and photo.expires <= time.monotonic()
            and ("photo", *key) not in self.tasks
        ):
            self.photos.pop(key, None)

    def forget_old_photos(self):
        for photo in list(self.photos.values()):
            self.release(photo)

    def work(self):
        while self.step(wait=True):
            pass

    def step(self, *, wait=False):
        """Run one task that is due. Return False when there is nothing more to do."""
        with self.changed:
            while True:
                now = time.monotonic()
                late = self.deadline is not None and now >= self.deadline
                if late:
                    self.give_up()
                ready, soonest = [], None
                for key, task in self.tasks.items():
                    due = max(task.due, self.resume.get(task.group.chat_id, 0))
                    if due <= now or late:
                        ready.append(key)
                    else:
                        soonest = due if soonest is None else min(soonest, due)
                if ready:
                    break
                if not wait or (self.deadline is not None and not self.tasks):
                    return False
                limits = [t for t in (soonest, self.deadline) if t is not None]
                self.changed.wait(max(0, min(limits) - now) if limits else None)
            ready = min(
                ready, key=lambda key: self.served.get(self.tasks[key].group.chat_id, 0)
            )
            task = self.tasks.pop(ready)
            self.served[task.group.chat_id] = now
        delay = task.run()
        with self.changed:
            if delay is not None and ready not in self.tasks:
                # Go behind the tasks of other groups.
                self.tasks[ready] = task
                task.due = time.monotonic() + delay
        return True

    def give_up(self):
        """Turn unfinished changes into notices. Each of those is tried once."""
        for key, task in list(self.tasks.items()):
            if key[0] == "notice":
                continue
            del self.tasks[key]
            if key[0] == "photo":
                photo = self.photos[key[1:]]
                self.notify(photo.group, photo.message, photo.order, "cover_stopped")

    def notify(self, group, message, order, text):
        """Report a press once, even if it changed several photos."""
        if order in self.noticed:
            return
        self.noticed.add(order)
        notice = Notice(group, message, text)
        self.add_task(("notice", order), group, lambda: self.send_notice(notice))

    def limited(self, group, error):
        _, delay = telegram_error(error)
        with self.changed:
            self.resume[group.chat_id] = time.monotonic() + delay

    def edit(self, photo):
        with self.changed:
            covered, order = photo.covered, photo.order
        delay, failed = None, False
        try:
            self.request(
                photo.group.api,
                "editMessageMedia",
                cover_fields(photo.message, covered, photo.group.tr),
                timeout=EDIT_TIMEOUT,
            )
        except HTTPError as error:
            if error.code == 429:
                self.limited(photo.group, error)
                photo.limits += 1
                delay, failed = 0, photo.limits > MAX_RATE_LIMITS
            else:
                description, _ = telegram_error(error)
                if error.code >= 500:
                    photo.failures += 1
                    delay, failed = RETRY_DELAY, photo.failures >= MAX_FAILURES
                else:
                    failed = "message is not modified" not in description
        except ERRORS as error:
            logging.warning("Could not change a photo (%s)", type(error).__name__)
            photo.failures += 1
            delay, failed = RETRY_DELAY, photo.failures >= MAX_FAILURES
        with self.changed:
            if photo.order != order:
                return 0  # Someone pressed again during the request.
            if failed:
                logging.warning("Could not change a photo after a press")
                self.notify(photo.group, photo.message, order, "cover_failed")
                delay = None
            if delay is None:
                self.release(photo)
        return delay

    def draw(self, group, progress):
        try:
            return None if progress.draw_buttons() else 0.1
        except HTTPError as error:
            if error.code == 429:
                self.limited(group, error)
                return 0
        except ERRORS:
            pass
        return None  # The next progress update draws the buttons again.

    def send_notice(self, notice):
        message = notice.message
        fields = {
            "chat_id": notice.group.chat_id,
            "text": notice.group.tr(notice.key),
            "reply_parameters": {
                "message_id": message["message_id"],
                "allow_sending_without_reply": True,
            },
        }
        if message.get("message_thread_id") is not None:
            fields["message_thread_id"] = message["message_thread_id"]
        try:
            self.request(notice.group.api, "sendMessage", fields, timeout=EDIT_TIMEOUT)
        except HTTPError as error:
            if error.code == 429 and notice.limits < MAX_RATE_LIMITS:
                self.limited(notice.group, error)
                notice.limits += 1
                return 0 if self.deadline is None else None
            logging.warning("Could not report a failed change (HTTP %s)", error.code)
        except ERRORS as error:
            logging.warning(
                "Could not report a failed change (%s)", type(error).__name__
            )
        return None


def cover_fields(message, covered, tr):
    """Edit a sent photo in place, keeping its file and other buttons."""
    owner, hidden = cover_details(message)
    keyboard = [
        [
            (
                cover_button(tr, covered, owner, hidden)
                if entry.get("callback_data", "").startswith("cover:")
                else entry
            )
            for entry in row
        ]
        for row in message["reply_markup"]["inline_keyboard"]
    ]
    return {
        "chat_id": message["chat"]["id"],
        "message_id": message["message_id"],
        "media": {
            "type": "photo",
            "media": message["photo"][-1]["file_id"],
            "has_spoiler": covered,
        },
        "reply_markup": {"inline_keyboard": keyboard},
    }
