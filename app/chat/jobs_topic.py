"""Project the Bot's shared render queue into private per-group display indexes."""

import json
import re
import stat
import time
import unicodedata
from concurrent.futures import CancelledError
from dataclasses import dataclass
from hashlib import blake2s
from http.client import HTTPException
from threading import Condition, Event, Thread
from urllib.error import HTTPError

from app.messaging.errors import RequestNotSent
from app.messaging.telegram_api import telegram_error
from app.messaging.topic_sessions import (
    forum_link,
    forum_message_link,
    private_message_link,
)
from app.storage.files import write_json

JOB_ID = re.compile(r"[0-9a-f]{32}")
POSTS = ("notice", "card")
INVITATION = "invitation"
INTENT = 0
EXHAUSTED = -1
NEUTRAL_INTENTS = (INTENT, EXHAUSTED)
MESSAGE_LIMIT = 2**31
RETRY_DELAYS = (0, 2, 10)
ERRORS = (HTTPException, OSError, ValueError, KeyError, TypeError, CancelledError)


def display_text(value, limit=1400):
    """Format already scoped text for a plain Telegram message."""
    if not isinstance(value, str):
        return None
    plain = "".join(
        char
        for char in value.replace("\r\n", "\n").replace("\r", "\n")
        if char in "\n\t" or (unicodedata.category(char) not in ("Cc", "Cf", "Cs"))
    )
    # Telegram measures entities in UTF-16. Leave room for labels and links.
    return (
        plain.strip().encode("utf-16-le")[: 2 * limit].decode("utf-16-le", "ignore")
        or None
    )


def message_id(value):
    return type(value) is int and 0 < value < MESSAGE_LIMIT


class RetryDisplay(Exception):
    def __init__(self, delay=0):
        self.delay = delay


class TopicDeleted(Exception):
    pass


class StopDisplay(Exception):
    pass


@dataclass
class Card:
    progress: object
    prompt: str | None
    waiting: bool
    wait: int
    awaits_evidence: bool = False
    original_state: str | None = None


@dataclass(frozen=True)
class QueueSource:
    chat_id: int
    thread_id: int
    message_id: int | None
    job_id: str

    @property
    def key(self):
        return self.chat_id, self.job_id

    @property
    def link(self):
        if self.thread_id == 1 and message_id(self.message_id):
            return private_message_link(self.chat_id, self.message_id)
        return forum_message_link(self.chat_id, self.thread_id, self.message_id)


def queue_reference(job_id):
    alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    number = int.from_bytes(
        blake2s(bytes.fromhex(job_id), digest_size=3).digest(), "big"
    )
    return "".join(alphabet[(number >> shift) & 31] for shift in (15, 10, 5, 0))


def read_index(path, chat_id):
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError
        index = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"chat_id": chat_id, "thread": None, "jobs": {}}
    if (
        not isinstance(index, dict)
        or set(index) - {INVITATION} != {"chat_id", "thread", "jobs"}
        or type(index["chat_id"]) is not int
        or index["chat_id"] != chat_id
    ):
        raise ValueError
    thread, jobs = index["thread"], index["jobs"]
    if not isinstance(jobs, dict) or not (
        thread is None
        or type(thread) is int
        and (thread == INTENT or 1 < thread < MESSAGE_LIMIT)
    ):
        raise ValueError
    known = set()
    invitation = index.get(INVITATION)
    if invitation is not None:
        if (
            type(invitation) is not int
            or not message_id(thread)
            or invitation not in NEUTRAL_INTENTS
            and not thread < invitation < MESSAGE_LIMIT
        ):
            raise ValueError
        if invitation:
            known.add(invitation)
    for job_id, entry in jobs.items():
        if (
            not isinstance(entry, dict)
            or not JOB_ID.fullmatch(job_id)
            or set(entry) != {*POSTS, "wait", "waiting"}
            or type(entry["wait"]) is not int
            or not 0 <= entry["wait"] < MESSAGE_LIMIT
            or type(entry["waiting"]) is not bool
        ):
            raise ValueError
        for field in POSTS:
            post = entry[field]
            if post is None:
                continue
            if (
                type(post) is not int
                or not message_id(thread)
                or post != INTENT
                and (not thread < post < MESSAGE_LIMIT or post in known)
            ):
                raise ValueError
            if post:
                known.add(post)
    return index


class JobsTopics:
    """Track the shared renderer and reconcile each group's local Jobs topic."""

    def __init__(self, api, data, request, *, channel=None, current_binding=None):
        self.api, self.data, self.request = api, data, request
        self.changed = Condition()
        self.ready = Event()
        self.restored = False
        self.stopped = False
        self.groups = {}
        self.cards = {}
        self.render_queue = {}
        self.channel_order = {}
        self.channel = channel
        self.current_binding = current_binding
        self.channel_sources = None
        self.channel_invitation = None
        self.invitation_repairs = set()
        self.open_requested = set()
        self.dirty = {}
        self.threads = {}
        self.indexes = {}
        self.worker = Thread(target=self.work, name="jobs-topic", daemon=True)

    @staticmethod
    def eligible(group):
        return group.initialized and bool(forum_link(group.chat_id, 1))

    def start(self, groups):
        with self.changed:
            for group in groups:
                if self.eligible(group):
                    self.groups[group.chat_id] = group
        self.worker.start()
        if self.channel is not None:
            self.channel.start(self.sync_channel_button)

    def close(self):
        if self.channel is not None:
            self.channel.close()
        with self.changed:
            self.stopped = True
            self.changed.notify()
        if self.worker.ident is not None:
            self.worker.join(timeout=0.2)

    def owns_topic(self, chat_id, thread):
        return message_id(thread) and self.threads.get(chat_id) == thread

    def local_display(self):
        # The durable binding governs group display even while verification is unavailable.
        return self.current_binding is None or self.current_binding() is None

    def finish_restore(self):
        with self.changed:
            self.restored = True
            for chat in self.groups:
                self.mark(chat)
            self.project_channel()

    @staticmethod
    def queue_source(progress):
        thread, post = progress.thread_id, progress.message_id
        if not message_id(thread):
            return None
        if (
            not message_id(post)
            or post <= thread
            or post == progress.display_missing_id
        ):
            post = None
        return QueueSource(progress.chat_id, thread, post, progress.job_id)

    def project_channel(self):
        if self.channel is None or not self.restored or self.channel_sources is None:
            return
        entries = []
        live_jobs = set()
        ahead = 0
        for key in self.channel_order:
            chat, job_id = key
            card = self.cards.get(chat, {}).get(job_id)
            if card is not None:
                live_jobs.add(key)
            if key not in self.render_queue or (
                card is not None
                and card.awaits_evidence
                and card.original_state is None
            ):
                continue
            if (
                chat in self.channel_sources
                and card is not None
                and self.eligible(self.groups[chat])
                and (source := self.queue_source(card.progress))
            ):
                waiting = (
                    card.original_state == "pending"
                    if card.awaits_evidence
                    else card.waiting
                )
                entries.append((source, ahead if waiting else None))
            ahead += 1
        self.channel.update(entries, live_jobs=live_jobs)

    def observe_original(self, progress, queue_state):
        """Project only the existing recovery observer's exact-ID evidence."""
        if self.channel is None:
            return
        key = progress.chat_id, progress.job_id
        with self.changed:
            card = self.cards.get(progress.chat_id, {}).get(progress.job_id)
            if (
                card is None
                or card.progress is not progress
                or key not in self.render_queue
            ):
                return
            card.awaits_evidence = True
            card.original_state = queue_state
            self.project_channel()

    def finish_observation(self, progress):
        if self.channel is None:
            return
        key = progress.chat_id, progress.job_id
        with self.changed:
            card = self.cards.get(progress.chat_id, {}).get(progress.job_id)
            if (
                card is None
                or card.progress is not progress
                or not card.awaits_evidence
            ):
                return
            self.render_queue.pop(key, None)
            card.original_state = None
            self.project_channel()

    def set_channel_sources(self, chats):
        """Replace the group IDs verified by owner setup and membership handling."""
        with self.changed:
            self.channel_sources = frozenset(chats)
            self.project_channel()

    def set_channel_invitation(self, url, groups=(), *, retain_intents=()):
        """Publish the confirmed application URL for the verified groups, or clear it."""
        verified = {
            group.chat_id: group
            for group in groups
            if url is not None and self.eligible(group)
        }
        desired = url, frozenset(verified), frozenset(retain_intents)
        with self.changed:
            self.groups.update(verified)
            if self.channel_invitation != desired:
                self.channel_invitation = desired
                self.invitation_repairs.clear()
                for chat in self.groups:
                    self.mark(chat)
            else:
                for chat in verified:
                    self.mark(chat)

    def invitation_for(self, group):
        with self.changed:
            if self.channel_invitation is None:
                return None
            url, chats, _ = self.channel_invitation
            return url if group.chat_id in chats and self.eligible(group) else None

    def repair_invitations(self, url, chats):
        with self.changed:
            if self.channel_invitation is None or self.channel_invitation[0] != url:
                return
            for chat in self.channel_invitation[1].intersection(chats):
                self.invitation_repairs.add((chat, url))
                self.mark(chat)

    def channel_button(self, progress):
        if self.channel is None or progress.channel_reference is None:
            return
        source = self.queue_source(progress)
        if source is not None and (url := self.channel.backlink(source)):
            return {
                "text": progress.tr(
                    "jobs_channel_backlink", reference=progress.channel_reference
                ),
                "url": url,
            }

    def channel_progress(self, source):
        with self.changed:
            group = self.groups.get(source.chat_id)
            entry = group.running.get(source.message_id) if group else None
            card = self.cards.get(source.chat_id, {}).get(source.job_id)
            current = entry[1] if entry else None
            progress = card.progress if card is not None else current
            if current is not None and current is not progress:
                return None
            if progress is not None and self.queue_source(progress) == source:
                return progress

    def sync_channel_button(self, source):
        progress = self.channel_progress(source)
        return progress is None or progress.sync_channel_button(source)

    def mark(self, chat):
        # Keep one pending reconciliation per group, including a rate-limit delay.
        scheduled, _ = self.dirty.get(chat, (0, 0))
        self.dirty[chat] = scheduled, 0
        self.changed.notify()

    def admit(self, group, progress, future, *, waiting, restored, prompt, stopping):
        if not self.eligible(group) or progress.chat_id != group.chat_id:
            return
        chat, job_id = group.chat_id, progress.job_id
        if not JOB_ID.fullmatch(job_id):
            return
        # Serialize the queue snapshot with cancellation and renderer release.
        with group.delivery.changed, self.changed:
            self.groups[chat] = group
            if self.local_display():
                self.open_requested.add(chat)
            cards = self.cards.setdefault(chat, {})
            if job_id not in cards:
                count = 0
                if waiting:
                    # Reconciliation keeps the original count from a known index entry.
                    if not restored:
                        for (ahead, _), counted in reversed(self.render_queue.items()):
                            if not counted:
                                continue
                            if ahead == chat:
                                break
                            count += 1
                cards[job_id] = Card(progress, prompt, waiting, count)
                self.render_queue[chat, job_id] = waiting
            else:
                cards[job_id].progress = progress
                # A recovered job can reacquire the renderer after releasing it.
                # Preserve the local Jobs notice semantics for later admissions.
                self.render_queue.setdefault((chat, job_id), False)
            progress.jobs_topic = self
            if self.channel is not None:
                # Reconnect retries keep their first admission position.
                self.channel_order[chat, job_id] = None
                cards[job_id].awaits_evidence = restored and not waiting
                cards[job_id].original_state = None
                progress.channel_reference = queue_reference(job_id)
            self.mark(chat)
            self.project_channel()

        def finished(_):
            saved = progress.saved
            terminal = (
                progress.cancelled
                or progress.cancel_wanted
                or (
                    not progress.needs_recovery
                    and (saved is None or saved.done or saved.persisted_stage is None)
                )
            )
            self.leave(group, progress, terminal=terminal, retain=stopping())

        future.add_done_callback(finished)

    def started(self, progress):
        chat = progress.chat_id
        with self.changed:
            card = self.cards.get(chat, {}).get(progress.job_id)
            if card is not None and card.progress is progress and card.waiting:
                card.waiting = False
                self.mark(chat)
                self.project_channel()

    def leave(self, group, progress, *, terminal=False, retain=False, observing=False):
        chat, job_id = progress.chat_id, progress.job_id
        with group.delivery.changed, self.changed:
            cards = self.cards.get(chat, {})
            card = cards.get(job_id)
            if card is not None and card.progress is not progress:
                return
            if observing and self.channel is not None and card is not None:
                # Keep admission order for the observer, without reserving a renderer slot
                # or counting it in local Jobs notices.
                self.render_queue[chat, job_id] = False
            elif not retain and group.delivery.render_progress is not progress:
                self.render_queue.pop((chat, job_id), None)
            # A durable recovery can be absent from the renderer while its
            # Channel intent and original admission position are still live.
            key = chat, job_id
            if key in self.channel_order and key not in self.render_queue:
                saved = progress.saved
                recovering = (
                    progress.needs_recovery
                    and saved is not None
                    and saved.persisted_stage is not None
                    and not saved.done
                )
                if terminal or card is None or not recovering:
                    self.channel_order.pop(key, None)
            # A canceled renderer holder still counts until its renderer release.
            if card is None:
                self.project_channel()
                return
            if terminal:
                del cards[job_id]
                self.mark(chat)
            elif card.waiting and not retain:
                card.waiting = False
                self.mark(chat)
            self.project_channel()

    def link_changed(self, progress):
        with self.changed:
            card = self.cards.get(progress.chat_id, {}).get(progress.job_id)
            if card is not None and card.progress is progress:
                self.mark(progress.chat_id)
                self.project_channel()

    def source_name_changed(self, chat, thread):
        with self.changed:
            if any(
                card.progress.thread_id == thread
                for card in self.cards.get(chat, {}).values()
            ):
                self.mark(chat)

    def refresh(self):
        with self.changed:
            for chat in self.groups:
                if self.cards.get(chat) or chat in self.threads:
                    self.mark(chat)
            if self.channel is not None:
                self.project_channel()
                self.channel.refresh()

    def path(self, chat):
        return self.data / f"jobs-topic.{chat}.local.json"

    def load(self, chat):
        try:
            index = read_index(self.path(chat), chat)
        except OSError:
            return False
        except (ValueError, KeyError, TypeError, RecursionError):
            index = None  # An invalid index cannot authorize a create or cleanup.
        self.indexes[chat] = index
        if index and index["thread"]:
            self.threads[chat] = index["thread"]
        return True

    def work(self):
        try:
            for chat in tuple(self.groups):
                if self.stopped:
                    return
                self.load(chat)
        finally:
            self.ready.set()
        while True:
            with self.changed:
                while not self.stopped:
                    if self.restored and self.dirty:
                        chat = min(self.dirty, key=self.dirty.get)
                        when, attempt = self.dirty[chat]
                        delay = when - time.monotonic()
                        if delay <= 0:
                            del self.dirty[chat]
                            group = self.groups[chat]
                            break
                        self.changed.wait(delay)
                    else:
                        self.changed.wait()
                if self.stopped:
                    return
            delay = 0
            try:
                if chat not in self.indexes and not self.load(chat):
                    raise RetryDisplay
                if self.indexes[chat] is not None:
                    self.reconcile(group, self.indexes[chat])
            except StopDisplay:
                return
            except RetryDisplay as error:
                delay = error.delay
            except ERRORS:
                pass
            else:
                continue
            with self.changed:
                next_attempt = attempt + 1
                if next_attempt < len(RETRY_DELAYS) or chat in self.dirty:
                    self.dirty[chat] = (
                        time.monotonic()
                        + max(
                            delay,
                            RETRY_DELAYS[min(next_attempt, len(RETRY_DELAYS) - 1)],
                        ),
                        next_attempt if chat not in self.dirty else 0,
                    )

    def persist(self, index):
        if self.stopped:
            raise StopDisplay
        write_json(self.path(index["chat_id"]), index)

    def call(self, chat, method, fields):
        if self.stopped:
            raise StopDisplay
        return self.request(
            self.api,
            method,
            {"chat_id": chat, **fields},
            timeout=4,
            background=True,
        )["result"]

    def create(self, index, entry, key, method, fields):
        previous = entry.get(key)
        entry[key] = EXHAUSTED if key == INVITATION and previous == INTENT else INTENT
        try:
            self.persist(index)
        except OSError:
            entry[key] = previous
            raise
        try:
            # Job sends start neutral. A binding committed during the send also
            # prevents the caller from populating the returned message.
            if key in POSTS and not self.local_display():
                entry[key] = previous
                self.persist(index)
                return
            response = self.call(index["chat_id"], method, fields)
        except RequestNotSent:
            entry[key] = previous
            self.persist(index)
            raise
        except HTTPError as error:
            with error:
                description, delay = telegram_error(error)
            if 400 <= error.code < 500 and error.code != 408:
                entry[key] = previous
                self.persist(index)
                if method == "sendMessage" and deleted_topic(description):
                    raise TopicDeleted from None
            raise RetryDisplay(delay if error.code == 429 else 0) from None

        if not isinstance(response, dict):
            return
        number = response.get(
            "message_thread_id" if method == "createForumTopic" else "message_id"
        )
        if not message_id(number):
            return
        if method == "createForumTopic":
            if number <= 1:
                return
            self.threads[index["chat_id"]] = number
        else:
            chat = response.get("chat")
            if (
                not message_id(response.get("message_thread_id"))
                or response["message_thread_id"] != index["thread"]
                or not isinstance(chat, dict)
                or type(chat.get("id")) is not int
                or chat.get("id") != index["chat_id"]
                or number <= index["thread"]
                or number == index.get(INVITATION)
                or any(
                    number == item[field]
                    for item in index["jobs"].values()
                    for field in POSTS
                )
            ):
                return
        entry[key] = number
        self.persist(index)

    def edit(self, chat, post, fields):
        try:
            self.call(chat, "editMessageText", {**fields, "message_id": post})
        except HTTPError as error:
            with error:
                description, delay = telegram_error(error)
            if error.code in (400, 404):
                if deleted_topic(description):
                    raise TopicDeleted from None
                if "message is not modified" in description:
                    return True
                if "message to edit not found" in description:
                    return False
            raise RetryDisplay(delay if error.code == 429 else 0) from None
        return True

    def clean(self, group, entry, key):
        post = entry[key]
        if not post:
            return
        try:
            self.call(group.chat_id, "deleteMessage", {"message_id": post})
        except HTTPError as error:
            with error:
                description, delay = telegram_error(error)
            if deleted_topic(description):
                raise TopicDeleted from None
            if error.code == 403 or (
                error.code == 400 and "message can't be deleted" in description
            ):
                self.edit(
                    group.chat_id, post, self.payload(group.tr("jobs_topic_name"))
                )
            elif (
                error.code not in (400, 404)
                or "message to delete not found" not in description
            ):
                raise RetryDisplay(delay if error.code == 429 else 0) from None
        entry[key] = None

    def clean_inactive(self, group, index, cards):
        jobs = index["jobs"]
        failure = None
        for job_id, entry in tuple(jobs.items()):
            keys = () if entry["waiting"] and entry["wait"] else ("notice",)
            if job_id not in cards:
                keys = POSTS
            for key in keys:
                try:
                    self.clean(group, entry, key)
                except RetryDisplay as error:
                    if error.delay:
                        raise
                    failure = error
                except ERRORS as error:
                    failure = error
            if job_id not in cards and not any(entry[key] for key in POSTS):
                del jobs[job_id]
        self.persist(index)
        return failure

    @staticmethod
    def payload(text, keyboard=()):
        return {
            "text": text,
            "link_preview_options": {"is_disabled": True},
            "reply_markup": {"inline_keyboard": list(keyboard)},
        }

    def card_payload(self, group, card):
        progress = card.progress
        source = display_text(group.topic_names.get(progress.thread_id), 128) or (
            group.tr("jobs_topic_general")
            if progress.thread_id == 1
            else f'{group.tr("output_topic")} #{progress.thread_id}'
        )
        text = group.tr("jobs_topic_source", source=source)
        if card.prompt:
            text += "\n\n" + card.prompt
        link = None
        if (
            progress.display_missing_id != progress.message_id
            and message_id(progress.message_id)
            and message_id(progress.thread_id)
            and progress.message_id > progress.thread_id
        ):
            link = forum_message_link(
                group.chat_id, progress.thread_id, progress.message_id
            )
        if link:
            return self.payload(
                text, [[{"text": group.tr("jobs_topic_progress"), "url": link}]]
            )
        return self.payload(text + "\n\n" + group.tr("jobs_topic_no_progress"))

    def reconcile_invitation(self, group, index):
        if self.channel_invitation is None or not message_id(index["thread"]):
            return
        url = self.invitation_for(group)
        with self.changed:
            repair = (group.chat_id, url) in self.invitation_repairs
        try:
            self.update_invitation(group, index, url, repair)
        finally:
            if repair:
                with self.changed:
                    self.invitation_repairs.discard((group.chat_id, url))

    def update_invitation(self, group, index, url, repair):
        post = index.get(INVITATION)
        if url is None:
            with self.changed:
                retain = group.chat_id in self.channel_invitation[2]
            if retain and post in NEUTRAL_INTENTS:
                return
            if post is not None:
                if message_id(post):
                    self.clean(group, index, INVITATION)
                del index[INVITATION]
                self.persist(index)
            return
        if post == EXHAUSTED:
            if not repair:
                return
            index[INVITATION] = post = INTENT
        if post is None or post == INTENT:
            self.create(
                index,
                index,
                INVITATION,
                "sendMessage",
                {
                    **self.payload(group.tr("jobs_topic_name")),
                    "message_thread_id": index["thread"],
                    "disable_notification": True,
                },
            )
            post = index[INVITATION]
            if post == INTENT:
                raise RetryDisplay
        else:
            # A previous send may have confirmed the ID before a local write failed.
            self.persist(index)
        # The binding may have changed while Telegram was creating the placeholder.
        if message_id(post) and self.invitation_for(group) == url:
            fields = self.payload(
                group.tr("jobs_topic_invite"),
                [[{"text": group.tr("jobs_topic_apply"), "url": url}]],
            )
            if not self.edit(group.chat_id, post, fields):
                del index[INVITATION]
                self.persist(index)
                raise RetryDisplay

    def reconcile(self, group, index):
        chat = group.chat_id
        with self.changed:
            cards = dict(self.cards.get(chat, {}))
            if not self.local_display():
                self.open_requested.discard(chat)
            requested = chat in self.open_requested
        jobs = index["jobs"]
        try:
            for job_id, card in cards.items():
                if job_id not in jobs:
                    if not self.local_display():
                        continue
                    jobs[job_id] = {
                        "notice": None,
                        "card": None,
                        "wait": card.wait,
                        "waiting": card.waiting,
                    }
                    self.persist(index)
                elif not card.waiting and jobs[job_id]["waiting"]:
                    jobs[job_id]["waiting"] = False
                    self.persist(index)
            cleanup_failure = (
                self.clean_inactive(group, index, cards) if jobs or requested else None
            )
            if index["thread"] is None and (
                (self.local_display() and (cards or requested))
                or self.invitation_for(group) is not None
            ):
                self.create(
                    index,
                    index,
                    "thread",
                    "createForumTopic",
                    {"name": group.tr("jobs_topic_name")},
                )
            if index["thread"] is not None:
                with self.changed:
                    self.open_requested.discard(chat)
            if message_id(index["thread"]):
                if cards and self.local_display():
                    self.reconcile_cards(group, index, cards)
                self.reconcile_invitation(group, index)
            if cleanup_failure:
                raise cleanup_failure
        except TopicDeleted:
            index["thread"] = None
            index.pop(INVITATION, None)
            self.threads.pop(chat, None)
            for entry in jobs.values():
                for key in POSTS:
                    entry[key] = None
            self.persist(index)
            raise RetryDisplay from None

    def reconcile_cards(self, group, index, cards):
        chat, jobs = group.chat_id, index["jobs"]
        desired = []
        for job_id in cards:
            entry = jobs[job_id]
            if entry["waiting"] and entry["wait"]:
                desired.append((job_id, "notice"))
            desired.append((job_id, "card"))
        for position, (job_id, key) in enumerate(desired):
            if not self.local_display():
                break
            entry, card = jobs[job_id], cards[job_id]
            post = entry[key]
            if post == INTENT or not self.current(chat, job_id, key):
                continue  # A neutral intent has no recoverable message ID.
            fields = (
                self.payload(group.tr("jobs_topic_wait", count=entry["wait"]))
                if key == "notice"
                else self.card_payload(group, card)
            )
            suffix = desired[position + 1 :]
            later_posts = [jobs[later][field] for later, field in suffix]
            # Message IDs give the display order even when the index keys differ.
            out_of_order = post and any(later and later < post for later in later_posts)
            if (
                post
                and not out_of_order
                and self.local_display()
                and self.edit(chat, post, fields)
            ):
                continue
            if not self.local_display():
                break
            if out_of_order:
                self.clean(group, entry, key)
            else:
                entry[key] = None
            if post or any(later_posts):
                # The gap can only be appended. Remove confirmed posts after it first.
                for later, field in reversed(suffix):
                    if not self.local_display():
                        break
                    self.clean(group, jobs[later], field)
                self.persist(index)
            if not self.current(chat, job_id, key):
                continue
            self.create(
                index,
                entry,
                key,
                "sendMessage",
                {
                    "message_thread_id": index["thread"],
                    "text": group.tr("jobs_topic_name"),
                    "disable_notification": True,
                },
            )
            if (
                entry[key]
                and self.current(chat, job_id, key)
                and not self.edit(chat, entry[key], fields)
            ):
                raise RetryDisplay
        self.persist(index)

    def current(self, chat, job_id, key):
        with self.changed:
            card = self.cards.get(chat, {}).get(job_id)
            return (
                self.local_display()
                and card is not None
                and (key == "card" or card.waiting)
            )


def deleted_topic(description):
    return any(
        reason in description
        for reason in ("message thread not found", "topic not found", "topic_deleted")
    )
