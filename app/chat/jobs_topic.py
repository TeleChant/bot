"""Project the Bot's shared render queue into private per-group display indexes."""

import json
import re
import stat
import time
import unicodedata
from concurrent.futures import CancelledError
from dataclasses import dataclass
from http.client import HTTPException
from threading import Condition, Event, Thread
from urllib.error import HTTPError

from app.messaging.errors import RequestNotSent
from app.messaging.telegram_api import telegram_error
from app.messaging.topic_sessions import forum_link, forum_message_link
from app.storage.files import write_json

# Treat ambiguous path-like text conservatively. Quoted paths can include spaces.
PATH_START = r"(?:file:/{1,3}|[a-z]:[/\\]|\\\\|//|~[/\\]|\.{1,2}[/\\]|/|\\)"
SINGLE_QUOTES = ("'", "‘", "＇")
QUOTE_PAIRS = (
    ("'", "'"),
    ('"', '"'),
    ("“", "”"),
    ("‘", "’"),
    ("「", "」"),
    ("『", "』"),
    ("«", "»"),
    ("＂", "＂"),
    ("＇", "＇"),
)
QUOTE_ENDS = dict(QUOTE_PAIRS)
QUOTE_MARKS = "".join(dict.fromkeys(char for pair in QUOTE_PAIRS for char in pair))
QUOTE_MARK = re.compile(rf"[{QUOTE_MARKS}]")
WORD = re.compile(r"\w")
WORD_APOSTROPHE = r"(?<=\w)['’＇](?=\w)"
APOSTROPHE = re.compile(WORD_APOSTROPHE)
LEADING_APOSTROPHE = re.compile(r"(?:[0-9]{2}s|tis|twas|twere|em)\b", re.IGNORECASE)
APOSTROPHE_SUFFIX = re.compile(r"(?:s|t|d|m|re|ve|ll)\b", re.IGNORECASE)
FILENAME_END = re.compile(r"\.[^\W_]+$")
ATTACHED_PATH = re.compile(
    rf"""(?:{PATH_START}|[^\s{QUOTE_MARKS},;<>/\\]+[/\\])(?=\S)""",
    re.IGNORECASE,
)


def compile_quoted_path_start():
    # A relative path must reach its first separator outside any nested quotes.
    component = [rf"[^{QUOTE_MARKS}/\\]", WORD_APOSTROPHE]
    for opening, closing in QUOTE_PAIRS:
        boundary = r"(?<!\w)" if opening in SINGLE_QUOTES else ""
        component.append(rf"{boundary}{opening}[^{closing}/\\]*{closing}")
    relative = rf"(?:{'|'.join(component)})+(?<!\s)[/\\](?=[^{QUOTE_MARKS}\s])"
    return re.compile(rf"(?P<root>{PATH_START})(?=\S)|{relative}", re.IGNORECASE)


QUOTED_PATH_START = compile_quoted_path_start()
PATH_BODY = rf"(?:[^,;\n{QUOTE_MARKS}<>]|{WORD_APOSTROPHE})"
PATH_COMPONENT = rf"(?:[^\s,;:{QUOTE_MARKS}<>]|{WORD_APOSTROPHE})"
PATH = re.compile(
    r"""(</(?:b|i|u|s|a|code|pre|span|strong|em|blockquote)>)"""
    rf"""|(?<!\w)(?![/\\](?:\s|$)){PATH_START}{PATH_BODY}*"""
    rf"""|(?<![^\s,;:{QUOTE_MARKS}<>])(?P<relative>{PATH_COMPONENT}+[/\\]{PATH_BODY}+)""",
    re.IGNORECASE,
)
JOB_ID = re.compile(r"[0-9a-f]{32}")
POSTS = ("notice", "card")
INTENT = 0
MESSAGE_LIMIT = 2**31
RETRY_DELAYS = (0, 2, 10)
ERRORS = (HTTPException, OSError, ValueError, KeyError, TypeError, CancelledError)


def attached_closer(line, start, end):
    before, after = line[end - 1], line[end + 1]
    return (
        FILENAME_END.search(line, start + 1, end)
        and not APOSTROPHE_SUFFIX.match(line, end + 1)
    ) or (
        unicodedata.name(before, "").startswith("LATIN ")
        and unicodedata.name(after, "").startswith(
            ("CJK ", "HIRAGANA ", "KATAKANA ", "HANGUL ")
        )
    )


def quote_end(line, start, opening, closing):
    attached = None
    for mark in QUOTE_MARK.finditer(line, start + 1):
        end = mark.start()
        if opening not in SINGLE_QUOTES:
            if mark[0] == closing:
                return end
            continue
        if mark[0] == closing:
            before_word = WORD.fullmatch(line[end - 1])
            after_word = WORD.match(line, end + 1)
            if APOSTROPHE.match(line, end):
                # This may be a word apostrophe. Look for an explicit closer.
                attached = end
                continue
            if mark[0] != opening or not (
                ATTACHED_PATH.match(line, end + 1)
                or (
                    attached is not None
                    and not before_word
                    and after_word
                    and attached_closer(line, start, attached)
                )
            ):
                return end
        if mark[0] == opening:
            break
    if attached is not None and attached_closer(line, start, attached):
        return attached
    return None


def redact_unquoted(text):
    parts = []
    offset = 0
    for match in PATH.finditer(text):
        start, end = match.span()
        filename_end = FILENAME_END.search(match[0].rstrip())
        if match["relative"] and filename_end:
            prefix = text[offset:start].rstrip()
            if prefix and prefix[-1] not in ",;:<>":
                # The preceding text may be part of the first path component.
                return None
        if (
            end < len(text)
            and text[end] in ",;"
            and APOSTROPHE.search(text, start, end)
            and not filename_end
        ):
            # The punctuation may be part of an unquoted filename.
            return None
        parts.extend((text[offset:start], match[1] or "…"))
        offset = end
    parts.append(text[offset:])
    return "".join(parts)


def redact_paths(line):
    parts = []
    offset = 0
    for mark in QUOTE_MARK.finditer(line):
        start = mark.start()
        opening = mark[0]
        closing = QUOTE_ENDS.get(opening)
        if start < offset or closing is None:
            continue
        single = opening in SINGLE_QUOTES
        immediate_path = single and ATTACHED_PATH.match(line, start + 1)
        attached = (
            single and opening == closing and start and WORD.fullmatch(line[start - 1])
        )
        if (
            single
            and not immediate_path
            and (
                LEADING_APOSTROPHE.match(line, start + 1)
                or (attached and APOSTROPHE_SUFFIX.match(line, start + 1))
            )
        ):
            continue
        end = quote_end(line, start, opening, closing)
        body = line[start + 1 : end]
        path_start = QUOTED_PATH_START.match(body.lstrip())
        if attached:
            if not path_start:
                continue
            if APOSTROPHE.match(line, start) and any(
                match.end() == start and not match[1]
                for match in PATH.finditer(line, offset, start)
            ):
                # The apostrophe continues a path that started before this word.
                continue
        if end is None:
            if path_start and (not attached or immediate_path and path_start["root"]):
                return None
            continue
        # Keep fallback matches on either side of the complete quoted range.
        before = redact_unquoted(line[offset:start])
        if before is None:
            return None
        parts.append(before)
        if path_start or redact_unquoted(body) != body:
            parts.append("…")
        else:
            parts.append(line[start : end + 1])
        offset = end + 1
    tail = redact_unquoted(line[offset:])
    if tail is None:
        return None
    parts.append(tail)
    return "".join(parts)


def display_text(value, limit=1400):
    if not isinstance(value, str):
        return None
    plain = "".join(
        char
        for char in value[:8192].replace("\r\n", "\n").replace("\r", "\n")
        if char in "\n\t" or (unicodedata.category(char) not in ("Cc", "Cf", "Cs"))
    )
    lines = []
    for line in plain.split("\n"):
        redacted = redact_paths(line)
        if redacted is None:
            # Omit the entire preview when a path cannot be safely bounded.
            return None
        lines.append(redacted)
    plain = "\n".join(lines).strip()
    # Telegram measures entities in UTF-16. Leave room for labels and links.
    return plain.encode("utf-16-le")[: 2 * limit].decode("utf-16-le", "ignore") or None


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


def read_index(path, chat_id):
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError
        index = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"chat_id": chat_id, "thread": None, "jobs": {}}
    if (
        not isinstance(index, dict)
        or set(index) != {"chat_id", "thread", "jobs"}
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
    """Only this worker operates on Telegram messages and the display indexes."""

    def __init__(self, api, data, request):
        self.api, self.data, self.request = api, data, request
        self.changed = Condition()
        self.ready = Event()
        self.restored = False
        self.stopped = False
        self.groups = {}
        self.cards = {}
        self.render_queue = {}
        self.open_requested = set()
        self.dirty = {}
        self.threads = {}
        self.indexes = {}
        self.worker = Thread(target=self.work, name="jobs-topic", daemon=True)

    @staticmethod
    def eligible(group):
        return group.initialized and bool(forum_link(group.chat_id, 1))

    def start(self, groups):
        for group in groups:
            if self.eligible(group):
                self.groups[group.chat_id] = group
        self.worker.start()

    def close(self):
        with self.changed:
            self.stopped = True
            self.changed.notify()
        if self.worker.ident is not None:
            self.worker.join(timeout=0.2)

    def owns_topic(self, chat_id, thread):
        return message_id(thread) and self.threads.get(chat_id) == thread

    def finish_restore(self):
        with self.changed:
            self.restored = True
            for chat in self.groups:
                self.mark(chat)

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
            self.open_requested.add(chat)
            cards = self.cards.setdefault(chat, {})
            if job_id not in cards:
                count = 0
                if waiting:
                    # Reconciliation keeps the original count from a known index entry.
                    if not restored:
                        for ahead, _ in reversed(self.render_queue):
                            if ahead == chat:
                                break
                            count += 1
                    self.render_queue[chat, job_id] = None
                cards[job_id] = Card(progress, prompt, waiting, count)
            else:
                cards[job_id].progress = progress
            progress.jobs_topic = self
            self.mark(chat)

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

    def leave(self, group, progress, *, terminal=False, retain=False):
        chat, job_id = progress.chat_id, progress.job_id
        with group.delivery.changed, self.changed:
            if group.delivery.render_progress is not progress:
                self.render_queue.pop((chat, job_id), None)
            cards = self.cards.get(chat, {})
            card = cards.get(job_id)
            if card is None or card.progress is not progress:
                return
            if terminal:
                del cards[job_id]
                self.mark(chat)
            elif card.waiting and not retain:
                card.waiting = False
                self.mark(chat)

    def link_changed(self, progress):
        with self.changed:
            if progress.job_id in self.cards.get(progress.chat_id, {}):
                self.mark(progress.chat_id)

    def refresh(self):
        with self.changed:
            for chat in self.groups:
                if self.cards.get(chat) or chat in self.threads:
                    self.mark(chat)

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
        entry[key] = INTENT
        try:
            self.persist(index)
        except OSError:
            entry[key] = None
            raise
        try:
            response = self.call(index["chat_id"], method, fields)
        except RequestNotSent:
            entry[key] = None
            self.persist(index)
            raise
        except HTTPError as error:
            with error:
                description, delay = telegram_error(error)
            if 400 <= error.code < 500 and error.code != 408:
                entry[key] = None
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
                response.get("message_thread_id") != index["thread"]
                or not isinstance(chat, dict)
                or chat.get("id") != index["chat_id"]
                or number <= index["thread"]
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

    def reconcile(self, group, index):
        chat = group.chat_id
        with self.changed:
            cards = dict(self.cards.get(chat, {}))
            requested = chat in self.open_requested
        jobs = index["jobs"]
        try:
            for job_id, card in cards.items():
                if job_id not in jobs:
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
            if not jobs and not requested:
                return
            cleanup_failure = self.clean_inactive(group, index, cards)
            if not cards and not requested:
                if cleanup_failure:
                    raise cleanup_failure
                return
            if index["thread"] is None:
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
            if not index["thread"]:
                return
            desired = []
            for job_id in cards:
                entry = jobs[job_id]
                if entry["waiting"] and entry["wait"]:
                    desired.append((job_id, "notice"))
                desired.append((job_id, "card"))
            for position, (job_id, key) in enumerate(desired):
                entry, card = jobs[job_id], cards[job_id]
                if not self.current(chat, job_id, key):
                    continue
                fields = (
                    self.payload(group.tr("jobs_topic_wait", count=entry["wait"]))
                    if key == "notice"
                    else self.card_payload(group, card)
                )
                post = entry[key]
                if post == INTENT:
                    continue  # The neutral post may exist, but its ID cannot be recovered.
                suffix = desired[position + 1 :]
                later_posts = [jobs[later][field] for later, field in suffix]
                # Message IDs give the display order even when the index keys differ.
                out_of_order = post and any(
                    later and later < post for later in later_posts
                )
                if post and not out_of_order and self.edit(chat, post, fields):
                    continue
                if out_of_order:
                    self.clean(group, entry, key)
                else:
                    entry[key] = None
                if post or any(later_posts):
                    # The gap can only be appended. Remove confirmed posts after it first.
                    for later, field in reversed(suffix):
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
            if cleanup_failure:
                raise cleanup_failure
        except TopicDeleted:
            index["thread"] = None
            self.threads.pop(chat, None)
            for entry in jobs.values():
                for key in POSTS:
                    entry[key] = None
            self.persist(index)
            raise RetryDisplay from None

    def current(self, chat, job_id, key):
        with self.changed:
            card = self.cards.get(chat, {}).get(job_id)
            return card is not None and (key == "card" or card.waiting)


def deleted_topic(description):
    return any(
        reason in description
        for reason in ("message thread not found", "topic not found", "topic_deleted")
    )
