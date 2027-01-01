"""Keep sent photos covered or uncovered as last requested.

Every press only records what is wanted. One background worker makes the photos match,
so presses never wait for Telegram and never overwrite a later one.
"""

import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from threading import Condition, Thread
from urllib.error import HTTPError

from app.messaging.telegram_api import button, delivery_uncertain, telegram_error

EDIT_TIMEOUT = 5
RETRY_DELAY = 2
MAX_FAILURES = 3
MAX_RATE_LIMITS = 5
STOP_SECONDS = 20
# A press can arrive a little after a job ends.
KEEP_SECONDS = 60
RECENT_PRESSES = 20000
# A slow upload can report a photo long after people can press its button.
UNCLAIMED_SECONDS = 30 * 60


def cover_button(covered, owner):
    """Show the current state. The data holds the new state and the submitter."""
    change = "off" if covered else "on"
    return button("🙈" if covered else "🙉", f"cover:{change}:{owner or ''}")


def cover_owner(message):
    """Return who submitted a photo, or None if only administrators can change it."""
    for row in (message.get("reply_markup") or {}).get("inline_keyboard", ()):
        for entry in row:
            action, *details = entry.get("callback_data", "").split(":")
            if action == "cover" and len(details) > 1 and details[1].isdecimal():
                return int(details[1])
    return None


@dataclass
class Photo:
    group: object
    message: dict
    covered: bool = False
    shown: bool | None = None  # What Telegram shows, or None if we cannot be sure.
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
    failures: int = 0
    limits: int = 0


@dataclass
class JobState:
    """What the person asked for all images of one job."""

    covered: bool
    order: int = 0
    failures: int = 0  # Failed updates of the progress button since the last press.
    photos: list = field(default_factory=list)
    saved: object = None  # The record for the next start of the Bot.


class CoverUpdates:
    def __init__(self, request, *, threaded=True):
        self.request = request
        self.threaded = threaded
        self.changed = Condition()  # Guards everything below and every JobState.
        self.photos = {}
        self.latest = OrderedDict()  # The last requested state of each photo.
        self.tasks = OrderedDict()
        self.active = None  # The task that is running now.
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
            job.covered, job.order, job.failures = covered, self.order, 0
            if progress.saved is not None:
                progress.saved.save(spoiler=covered)
            for photo in job.photos:
                self.want(photo, covered)
            self.refresh_buttons(group, progress)

    def refresh_buttons(self, group, progress):
        with self.changed:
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
                # An old press can carry an old message, so do not trust its state.
                photo.shown = self.latest.get(key)
                photo.expires = time.monotonic() + UNCLAIMED_SECONDS
            self.want(photo, covered)

    def add_photo(self, group, message, job, sent):
        """Take over a photo that was just sent, unless a later press already did."""
        with self.changed:
            key = group.chat_id, message["message_id"]
            photo = self.photos.get(key)
            if photo is None:
                photo = self.photos[key] = Photo(group, message, sent)
            if photo.shown is None:
                photo.shown = sent
            photo.job, photo.expires = job, 0
            job.photos.append(photo)
            if photo.order < job.order and (photo.order or job.covered != sent):
                self.want(photo, job.covered, job.order)

    def restore_photo(self, group, message, job, sent, covered):
        """Take over a photo from before a restart, and finish a change to it."""
        with self.changed:
            self.add_photo(group, message, job, sent)
            # It may have changed more than once, so what it shows is not certain.
            if covered is not None:
                self.order += 1
                self.want(self.photos[group.chat_id, message["message_id"]], covered)

    def state(self, chat_id, message_id):
        """Return the last requested state of a photo, or None if nobody changed it."""
        with self.changed:
            return self.latest.get((chat_id, message_id))

    def end_job(self, job):
        """Stop keeping a job's photos. Changes already asked for still finish."""
        with self.changed:
            for photo in job.photos:
                photo.job = None
                self.release(photo)
            job.photos.clear()

    def stop(self):
        """Finish accepted changes within a time limit and drop the rest."""
        with self.changed:
            self.deadline = time.monotonic() + STOP_SECONDS
            self.changed.notify_all()
        if self.worker is not None:
            self.worker.join()

    # The rest runs with the lock held, except the requests.

    def want(self, photo, covered, order=None):
        photo.covered, photo.order = covered, order or self.order
        photo.failures = photo.limits = 0
        key = photo.group.chat_id, photo.message["message_id"]
        if photo.job is not None and photo.job.saved is not None:
            photo.job.saved.cover(key[1], covered)
        self.latest[key] = covered
        self.latest.move_to_end(key)
        if len(self.latest) > RECENT_PRESSES:
            self.latest.popitem(last=False)
        self.add_task(
            ("photo", *key),
            photo.group,
            lambda: self.edit(photo),
        )

    def restore(self, photo):
        """After a failure, go back to what the photo really shows, if we know it."""
        key = photo.group.chat_id, photo.message["message_id"]
        if photo.shown is None:
            self.latest.pop(key, None)
        elif key in self.latest:
            self.latest[key] = photo.shown

    def add_task(self, key, group, run):
        task = self.tasks.get(key)
        if task is None:
            self.tasks[key] = Task(group, run)
        else:
            task.run, task.due = run, 0
        if self.threaded and (self.worker is None or not self.worker.is_alive()):
            self.worker = Thread(target=self.work, name="photo-covers", daemon=True)
            self.worker.start()
        self.changed.notify_all()

    def release(self, photo):
        key = photo.group.chat_id, photo.message["message_id"]
        if (
            photo.job is None
            and photo.expires <= time.monotonic()
            and ("photo", *key) not in (self.active, *self.tasks)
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
                if self.deadline is not None and now >= self.deadline:
                    if self.tasks:
                        logging.warning(
                            "Stopped before %s photo updates finished", len(self.tasks)
                        )
                        self.tasks.clear()
                    return False
                ready, soonest = [], None
                for key, task in self.tasks.items():
                    due = max(task.due, self.resume.get(task.group.chat_id, 0))
                    if due <= now:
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
            self.active = ready
        failed = False
        try:
            delay = task.run()
        except Exception as error:  # One task must not stop the others.
            logging.error("A photo update failed (%s)", type(error).__name__)
            delay, failed = None, True
        with self.changed:
            self.active = None
            photo = self.photos.get(ready[1:])
            if failed and photo is not None and ready not in self.tasks:
                self.restore(photo)
                self.notify(photo.group, photo.message, photo.order)
            if delay is not None and ready not in self.tasks:
                # Go behind the tasks of other groups.
                self.tasks[ready] = task
                task.due = time.monotonic() + delay
            elif photo is not None:
                self.release(photo)
        return True

    def notify(self, group, message, order):
        """Report a press once, even if it changed several photos."""
        if order in self.noticed:
            return
        # Much older presses can no longer fail.
        recent = {number for number in self.noticed if number > order - 1000}
        self.noticed = recent | {order}
        notice = Notice(group, message)
        self.add_task(("notice", order), group, lambda: self.send_notice(notice))

    def limited(self, group, error):
        _, delay = telegram_error(error)
        with self.changed:
            self.resume[group.chat_id] = time.monotonic() + delay

    def failure(self, group, error, *, progress=None):
        """Return "limited", "retry", "refused", or "done" for a failed request."""
        if not isinstance(error, HTTPError):
            logging.warning("Could not update a photo (%s)", type(error).__name__)
            return "retry"
        if error.code == 429:
            self.limited(group, error)
            return "limited"
        if error.code >= 500:
            return "retry"
        description, _ = telegram_error(error)
        if getattr(progress, "jobs_topic", None) is not None:
            progress.note_progress_error(error.code, description)
        return "done" if "message is not modified" in description else "refused"

    def edit(self, photo):
        key = "photo", photo.group.chat_id, photo.message["message_id"]
        with self.changed:
            covered, order = photo.covered, photo.order
            # This handles the newest press, so a task added just now has nothing to do.
            self.tasks.pop(key, None)
        outcome = "done"
        try:
            self.request(
                photo.group.api,
                "editMessageMedia",
                cover_fields(photo.message, covered),
                timeout=EDIT_TIMEOUT,
            )
        except Exception as error:
            outcome = self.failure(photo.group, error)
        with self.changed:
            if outcome == "done":
                photo.shown = covered
            if photo.order != order:
                return 0  # Someone pressed again, so this result no longer matters.
            if outcome == "limited" and photo.limits < MAX_RATE_LIMITS:
                photo.limits += 1
                return 0
            if outcome == "retry" and photo.failures < MAX_FAILURES - 1:
                photo.failures += 1
                return RETRY_DELAY
            if outcome != "done":
                logging.warning("Could not change a photo after a press")
                self.restore(photo)
                self.notify(photo.group, photo.message, order)
        return None

    def draw(self, group, progress):
        """Show the latest choice on the progress message."""
        job = progress.cover
        with self.changed:
            order = job.order
        try:
            if not progress.draw_buttons():
                return 0.1
            outcome = "done"
        except Exception as error:
            outcome = self.failure(group, error, progress=progress)
        with self.changed:
            if job.order != order:
                return 0
            if outcome not in ("limited", "retry") or job.failures >= MAX_RATE_LIMITS:
                return None
            job.failures += 1
        return 0 if outcome == "limited" else RETRY_DELAY

    def send_notice(self, notice):
        message = notice.message
        fields = {
            "chat_id": notice.group.chat_id,
            "text": notice.group.tr("cover_failed"),
            "reply_parameters": {
                "message_id": message["message_id"],
                "allow_sending_without_reply": True,
            },
        }
        if message.get("message_thread_id") is not None:
            fields["message_thread_id"] = message["message_thread_id"]
        try:
            self.request(notice.group.api, "sendMessage", fields, timeout=EDIT_TIMEOUT)
        except Exception as error:
            outcome = self.failure(notice.group, error)
            if outcome == "limited" and notice.limits < MAX_RATE_LIMITS:
                notice.limits += 1
                return 0
            if (
                outcome == "retry"
                and not delivery_uncertain(error)  # It would be reported twice.
                and notice.failures < MAX_FAILURES - 1
            ):
                notice.failures += 1
                return RETRY_DELAY
            logging.warning("Could not report a failed change")
        return None


def cover_fields(message, covered):
    """Edit a sent photo in place, keeping its file and other buttons."""
    owner = cover_owner(message)
    keyboard = [
        [
            (
                cover_button(covered, owner)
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
