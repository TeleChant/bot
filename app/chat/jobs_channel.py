"""Maintain the optional shared queue in an owner-approved private Channel."""

import json
import stat
import time
from dataclasses import dataclass
from threading import Condition, Thread
from urllib.error import HTTPError

from app.chat.jobs_topic import (
    ERRORS,
    INTENT,
    JOB_ID,
    JobsTopics,
    RetryDisplay,
    StopDisplay,
    message_id,
    queue_reference,
)
from app.messaging.errors import RequestNotSent
from app.messaging.telegram_api import telegram_error
from app.messaging.topic_sessions import private_message_link
from app.storage.files import write_json
from app.translations import CATALOGS, DEFAULT_LANGUAGE, translate


def private_chat_id(value):
    return type(value) is int and -(2**52) < value < -(10**12)


@dataclass(frozen=True)
class ChannelDestination:
    """Trusted input from setup after validating the private channel and Bot rights."""

    chat_id: int
    bot_id: int
    language: str = DEFAULT_LANGUAGE

    def __post_init__(self):
        if (
            not private_chat_id(self.chat_id)
            or type(self.bot_id) is not int
            or not 0 < self.bot_id < 2**52
            or self.language not in CATALOGS
        ):
            raise ValueError("Invalid queue channel destination")

    def tr(self, key, **values):
        return translate(self.language, key, **values)


class ChannelIndex:
    """A Bot-scoped ledger of the exact source keys and Channel post identities."""

    def __init__(self, data, bot_id, chat_id):
        self.path = data / f"jobs-channel.{bot_id}.{chat_id}.local.json"
        self.bot_id = bot_id
        self.chat_id = chat_id
        self.dirty = False
        try:
            if not stat.S_ISREG(self.path.lstat().st_mode):
                raise ValueError("Invalid channel display index")
            index = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            index = {"bot_id": bot_id, "chat_id": chat_id, "sources": {}}
        if (
            not isinstance(index, dict)
            or set(index) != {"bot_id", "chat_id", "sources"}
            or type(index["bot_id"]) is not int
            or index["bot_id"] != bot_id
            or type(index["chat_id"]) is not int
            or index["chat_id"] != chat_id
            or not isinstance(index["sources"], dict)
        ):
            raise ValueError("Invalid channel display index")
        self.posts = {}
        known = set()
        for chat, jobs in index["sources"].items():
            source = int(chat)
            if (
                not private_chat_id(source)
                or source == chat_id
                or str(source) != chat
                or not isinstance(jobs, dict)
            ):
                raise ValueError("Invalid channel source index")
            for job, post in jobs.items():
                if (
                    not JOB_ID.fullmatch(job)
                    or type(post) is not int
                    or post != INTENT
                    and (not message_id(post) or post in known)
                ):
                    raise ValueError("Invalid channel post index")
                self.posts[source, job] = post
                if post:
                    known.add(post)

    def flush(self):
        if self.dirty:
            sources = {}
            for (chat, job), post in self.posts.items():
                sources.setdefault(str(chat), {})[job] = post
            write_json(
                self.path,
                {"bot_id": self.bot_id, "chat_id": self.chat_id, "sources": sources},
            )
            self.dirty = False

    def record(self, key, post):
        if post is None:
            self.posts.pop(key)
        else:
            self.posts[key] = post
        self.dirty = True
        self.flush()


class JobsChannel:
    """Reconcile Channel messages on a worker separate from render and local Jobs."""

    def __init__(self, api, data, request, *, verify_destination=None):
        self.api, self.data, self.request = api, data, request
        self.verify_destination = verify_destination
        self.changed = Condition()
        self.destination = None
        self.entries = {}
        self.links = {}
        self.restored = False
        self.dirty = self.verify = self.stopped = False
        self.worker = Thread(target=self.work, name="jobs-channel", daemon=True)

    def start(self, sync_button):
        self.sync_button = sync_button
        self.worker.start()

    def close(self):
        with self.changed:
            self.stopped = True
            self.changed.notify()
        if self.worker.ident is not None:
            self.worker.join(timeout=0.2)

    def bind(self, destination):
        """Supply a validated binding, or None while the display is disabled."""
        if destination is not None and not isinstance(destination, ChannelDestination):
            raise ValueError("Expected a validated channel destination")
        with self.changed:
            self.destination = destination
            self.verify = self.dirty = True
            self.changed.notify()

    def update(self, entries):
        """Accept only ordered, verified source identifiers and queue positions."""
        desired = {source.key: (source, ahead) for source, ahead in entries}
        with self.changed:
            if not self.restored or tuple(desired.items()) != tuple(
                self.entries.items()
            ):
                self.restored = True
                self.entries = desired
                self.dirty = True
                self.changed.notify()

    def refresh(self):
        with self.changed:
            self.verify = self.dirty = True
            self.changed.notify()

    def backlink(self, source):
        with self.changed:
            link = self.links.get(source)
            if link is not None:
                destination, post = link
                if self.current_source(destination, source):
                    return private_message_link(destination.chat_id, post)

    def current_source(self, destination, source):
        """Check an exact binding and source while holding changed."""
        entry = self.entries.get(source.key)
        return (
            not self.stopped
            and self.destination is destination
            and entry is not None
            and entry[0] == source
        )

    def can_project(self, destination):
        if destination is None:
            return False
        if self.verify_destination is None:
            return True
        try:
            return self.verify_destination(destination) is True
        except HTTPError as error:
            error.close()
        except ERRORS:
            pass
        return False

    def work(self):
        indexes = {}
        displayed = {}
        pending_buttons = set()
        retry_at = 0
        while True:
            with self.changed:
                while not self.stopped:
                    delay = retry_at - time.monotonic()
                    if self.restored and self.dirty and delay <= 0:
                        break
                    self.changed.wait(delay if self.restored and self.dirty else None)
                if self.stopped:
                    return
                destination, entries = self.destination, self.entries
                if self.verify:
                    displayed.clear()
                self.verify = self.dirty = False
                for source, (bound, _) in tuple(self.links.items()):
                    if not self.current_source(bound, source):
                        del self.links[source]
                        pending_buttons.add(source)
            delay = 0
            try:
                if self.can_project(destination):
                    key = destination.bot_id, destination.chat_id
                    if key not in indexes:
                        indexes[key] = ChannelIndex(self.data, *key)
                    index = indexes[key]
                    index.flush()
                    self.reconcile(
                        destination, index, entries, displayed, pending_buttons
                    )
                elif destination is not None:
                    # Keep recorded posts intact. The next verified pass checks them again.
                    displayed.clear()
                    with self.changed:
                        pending_buttons.update(self.links)
                        self.links.clear()
            except StopDisplay:
                pass  # A replacement binding may already be waiting.
            except RetryDisplay as error:
                delay = max(2, error.delay)
            except (*ERRORS, RecursionError):
                delay = 2

            if self.stopped:
                return
            for source in tuple(pending_buttons):
                try:
                    if self.sync_button(source):
                        pending_buttons.remove(source)
                    else:
                        delay = max(delay, 0.25)
                except RetryDisplay as error:
                    delay = max(delay, 2, error.delay)
                except ERRORS:
                    delay = max(delay, 2)
            retry_at = time.monotonic() + delay
            if delay:
                with self.changed:
                    self.dirty = True

    def call(self, destination, method, fields):
        with self.changed:
            if self.stopped or self.destination is not destination:
                raise StopDisplay
        return self.request(
            self.api,
            method,
            {"chat_id": destination.chat_id, **fields},
            timeout=4,
            background=True,
        )["result"]

    @staticmethod
    def confirmed(destination, response):
        if isinstance(response, dict):
            chat, post = response.get("chat"), response.get("message_id")
            if (
                isinstance(chat, dict)
                and private_chat_id(chat.get("id"))
                and chat.get("id") == destination.chat_id
                and chat.get("type") == "channel"
                and message_id(post)
            ):
                return post

    def create(self, destination, index, key):
        try:
            index.record(key, INTENT)
        except OSError:
            # No API request was made. Flush the rollback before any later operations.
            index.posts.pop(key, None)
            index.dirty = True
            raise
        try:
            response = self.call(
                destination,
                "sendMessage",
                {
                    **JobsTopics.payload(destination.tr("jobs_channel_unavailable")),
                    "disable_notification": True,
                },
            )
        except (RequestNotSent, StopDisplay):
            index.record(key, None)
            raise
        except HTTPError as error:
            with error:
                _, delay = telegram_error(error)
            if 400 <= error.code < 500 and error.code != 408:
                index.record(key, None)
            raise RetryDisplay(delay if error.code == 429 else 0) from None
        post = self.confirmed(destination, response)
        if post and post not in index.posts.values():
            index.record(key, post)
            return post

    def edit(self, destination, post, fields):
        try:
            response = self.call(
                destination, "editMessageText", {**fields, "message_id": post}
            )
        except HTTPError as error:
            with error:
                description, delay = telegram_error(error)
            if error.code in (400, 404):
                if "message is not modified" in description:
                    return True
                if "message to edit not found" in description:
                    return False
            raise RetryDisplay(delay if error.code == 429 else 0) from None
        if self.confirmed(destination, response) != post:
            raise RetryDisplay
        return True

    def remove(self, destination, post):
        try:
            if self.call(destination, "deleteMessage", {"message_id": post}) is True:
                return
        except HTTPError as error:
            with error:
                description, delay = telegram_error(error)
            if (
                error.code in (400, 404)
                and "message to delete not found" in description
            ):
                return
            if error.code == 403 or (
                error.code == 400 and "message can't be deleted" in description
            ):
                self.edit(
                    destination,
                    post,
                    JobsTopics.payload(destination.tr("jobs_channel_unavailable")),
                )
                return
            raise RetryDisplay(delay if error.code == 429 else 0) from None
        raise RetryDisplay

    @staticmethod
    def payload(destination, source, ahead):
        status = (
            destination.tr("jobs_channel_active")
            if ahead is None
            else destination.tr("jobs_channel_waiting", count=ahead)
        )
        text = f"{status} · {queue_reference(source.job_id)}"
        if url := source.link:
            return JobsTopics.payload(
                text, [[{"text": destination.tr("jobs_topic_progress"), "url": url}]]
            )
        return JobsTopics.payload(f"{text}\n{destination.tr('jobs_topic_no_progress')}")

    def unlink(self, destination, post, pending):
        with self.changed:
            for source, link in tuple(self.links.items()):
                if link == (destination, post):
                    del self.links[source]
                    pending.add(source)

    def reconcile(self, destination, index, entries, displayed, pending):
        desired = [key for key in entries if key[0] != destination.chat_id]
        active = set(desired)

        def check_snapshot():
            with self.changed:
                if (
                    self.stopped
                    or self.entries is not entries
                    or self.destination is not destination
                ):
                    raise StopDisplay

        def drop(key, *, missing=False):
            if not missing:
                check_snapshot()
            post = index.posts[key]
            self.unlink(destination, post, pending)
            displayed.pop((destination.chat_id, post), None)
            if not missing:
                self.remove(destination, post)
            index.record(key, None)

        for key, post in tuple(index.posts.items()):
            if post and key not in active:
                drop(key)
        for position, key in enumerate(desired):
            check_snapshot()
            source, ahead = entries[key]
            post = index.posts.get(key)
            if post == INTENT:
                continue
            later = [item for item in desired[position + 1 :] if index.posts.get(item)]
            out_of_order = post and any(index.posts[item] < post for item in later)
            fields = self.payload(destination, source, ahead)
            if post and not out_of_order:
                if displayed.get((destination.chat_id, post)) != fields:
                    if self.edit(destination, post, fields):
                        displayed[destination.chat_id, post] = fields
                    else:
                        drop(key, missing=True)
                        post = None
            if out_of_order:
                drop(key)
                post = None
            if not post:
                # Telegram appends new posts. Rebuild only the known suffix.
                for item in reversed(later):
                    drop(item)
                with self.changed:
                    if not self.current_source(destination, source):
                        continue
                post = self.create(destination, index, key)
                if not post:
                    continue
                with self.changed:
                    if not self.current_source(destination, source):
                        continue
                if not self.edit(destination, post, fields):
                    drop(key, missing=True)
                    raise RetryDisplay
                displayed[destination.chat_id, post] = fields
            with self.changed:
                if source.link and self.current_source(destination, source):
                    link = destination, post
                    if self.links.get(source) != link:
                        self.links[source] = link
                        pending.add(source)
