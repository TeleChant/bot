"""Track a temporary forum topic separately from its durable settings target."""

import json
import logging
import tempfile
import time
from dataclasses import asdict, dataclass
from http.client import HTTPException
from math import ceil
from pathlib import Path
from urllib.error import HTTPError

START_WINDOW = 5 * 60
IDLE_WINDOW = 5 * 60
RETURN_WINDOW = 30
RETRY_DELAY = 30
UPDATE_WINDOW = 24 * 60 * 60
STATES = {"opening", "waiting", "active", "returning", "closing", "deleting"}
DEADLINE_STATES = ("waiting", "active", "closing")
SEND_ERRORS = (HTTPException, OSError, KeyError, TypeError, ValueError)


def positive_id(value):
    return type(value) is int and value > 0


def forum_link(chat_id, thread_id):
    group = -chat_id - 10**12
    if group > 0 and positive_id(thread_id):
        return f"https://t.me/c/{group}/{thread_id}"


def forum_message_link(chat_id, thread_id, message_id):
    if positive_id(message_id) and (topic := forum_link(chat_id, thread_id)):
        return f"{topic}/{message_id}?single"


def telegram_error(error):
    try:
        payload = json.load(error)
    except SEND_ERRORS:
        return "", RETRY_DELAY
    if not isinstance(payload, dict):
        return "", RETRY_DELAY
    retry = RETRY_DELAY
    if error.code == 429:
        try:
            retry = max(1, int(payload["parameters"]["retry_after"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    return str(payload.get("description", "")).casefold(), retry


@dataclass
class TopicSession:
    source: int
    workspace: int
    owner: int
    command: int | None
    state: str = "opening"
    panel: int | None = None
    entry: int | None = None
    deadline: float = 0
    command_pending: bool = False
    workspace_deleted: bool = False
    command_retry: float = 0
    entry_retry: float = 0
    workspace_retry: float = 0
    return_retry: float = 0
    purge_after: float = 0
    source_image: int | None = None
    trigger: str | None = None
    submitted: bool = False

    def valid(self):
        return (
            all(
                positive_id(value)
                for value in (self.source, self.workspace, self.owner)
            )
            and (
                (
                    positive_id(self.command)
                    and self.source_image is None
                    and self.trigger is None
                )
                or (
                    self.command is None
                    and positive_id(self.source_image)
                    and isinstance(self.trigger, str)
                    and bool(self.trigger)
                )
            )
            and self.source != self.workspace
            and self.state in STATES
            and all(
                value is None or positive_id(value)
                for value in (self.panel, self.entry)
            )
            and (
                self.panel is None
                or self.panel not in (self.command, self.source_image)
            )
            and (
                self.entry is None
                or self.entry not in (self.panel, self.command, self.source_image)
            )
            and type(self.command_pending) is bool
            and (not self.command_pending or positive_id(self.command))
            and type(self.workspace_deleted) is bool
            and type(self.submitted) is bool
            and all(
                type(value) in (int, float) and 0 <= value < 10**12
                for value in (
                    self.deadline,
                    self.command_retry,
                    self.entry_retry,
                    self.workspace_retry,
                    self.return_retry,
                    self.purge_after,
                )
            )
        )


class TopicSessions:
    def __init__(self, api, chat_id, path, request, translate):
        self.api = api
        self.chat_id = chat_id
        self.path = path
        self.request = request
        self.tr = translate
        self.sessions = {}
        self.available = self.load(missing_ok=True)
        self.load_retry = 0

    def load(self, *, missing_ok=False):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data["chat_id"] != self.chat_id:
                raise ValueError("Incorrect group ledger")
            loaded = [TopicSession(**item) for item in data["sessions"]]
            if not all(session.valid() for session in loaded):
                raise ValueError("Invalid temporary Topic record")
            workspaces = {session.workspace for session in loaded}
            if len(workspaces) != len(loaded) or any(
                session.source in workspaces for session in loaded
            ):
                raise ValueError("Duplicate temporary Topic record")
        except FileNotFoundError:
            return missing_ok
        except SEND_ERRORS as error:
            logging.warning(
                "Could not read temporary Topic ledger (%s)", type(error).__name__
            )
            return False
        for session in loaded:
            if session.state == "opening":
                session.state = "deleting"
                session.command_pending = False
            elif session.source_image is not None and session.state in (
                "waiting",
                "active",
            ):
                # Tune drafts are in memory; a restored workspace can only return.
                session.state = "returning" if self.usable(session) else "deleting"
            self.sessions[session.workspace] = session
        return True

    def ready(self):
        if not self.available and time.time() >= self.load_retry:
            self.available = self.load()
            if not self.available:
                self.load_retry = time.time() + RETRY_DELAY
        return self.available

    def save(self):
        if not self.available:
            return False
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=self.path.name + ".",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temp_path = Path(temporary.name)
                json.dump(
                    {
                        "chat_id": self.chat_id,
                        "sessions": [
                            asdict(session) for session in self.sessions.values()
                        ],
                    },
                    temporary,
                )
            temp_path.replace(self.path)
        except OSError as error:
            logging.warning(
                "Could not save temporary Topic ledger (%s)", type(error).__name__
            )
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return False
        return True

    def call(self, method, **fields):
        return self.request(
            f"{self.api}/{method}", {"chat_id": self.chat_id, **fields}, timeout=5
        )["result"]

    def open(self, source, owner, command, bot_id, panel_fields):
        """Open a settings workspace, preserving the in-place fallback on failure."""
        if any(session.command == command for session in self.sessions.values()):
            return True
        opening = self.opening(
            source,
            owner,
            bot_id,
            lambda session: panel_fields(session.workspace),
            command=command,
        )
        try:
            method, fields = next(opening)
            while True:
                method, fields = opening.send(self.call(method, **fields))
        except StopIteration as result:
            if result.value is None:
                return False
            self.opened(result.value)
            return True
        except SEND_ERRORS as error:
            logging.warning(
                "Could not open temporary settings Topic (%s)", type(error).__name__
            )
            return False
        finally:
            opening.close()

    def opening(
        self,
        source,
        owner,
        bot_id,
        panel_fields,
        *,
        command=None,
        source_image=None,
        trigger=None,
    ):
        """Yield one API operation at a time so callers can retry a rate-limited step."""
        if (
            not self.ready()
            or not forum_link(self.chat_id, source)
            or not positive_id(owner)
            or not positive_id(bot_id)
        ):
            return None
        member = yield "getChatMember", {"user_id": bot_id}
        if member["status"] != "creator" and not (
            member["status"] == "administrator"
            and member.get("can_manage_topics") is True
            and member.get("can_delete_messages") is True
        ):
            return None

        tune = source_image is not None
        topic = yield "createForumTopic", {
            "name": self.tr("tune_session_name" if tune else "topic_session_name")
        }
        workspace = topic["message_thread_id"]
        if (
            not positive_id(workspace)
            or workspace == source
            or workspace in self.sessions
        ):
            raise ValueError("Invalid temporary Topic ID")
        session = TopicSession(
            source,
            workspace,
            owner,
            command,
            source_image=source_image,
            trigger=trigger,
        )
        if not session.valid():
            raise ValueError("Invalid temporary Topic route")
        self.sessions[workspace] = session
        complete = False
        try:
            if not self.save():
                raise OSError("Could not persist temporary Topic")
            sent = yield "sendMessage", {
                "message_thread_id": workspace,
                **panel_fields(session),
            }
            panel = sent["message_id"]
            if not positive_id(panel) or panel in (command, source_image):
                raise ValueError("Invalid panel ID")
            session.panel = panel
            if not self.save():
                raise OSError("Could not persist panel")

            entry_fields = {
                "message_thread_id": source,
                "text": self.tr(
                    "tune_session_entry" if tune else "topic_session_entry"
                ),
                "reply_markup": {
                    "inline_keyboard": [
                        [
                            {
                                "text": self.tr(
                                    "tune_session_enter"
                                    if tune
                                    else "topic_session_enter"
                                ),
                                "url": forum_link(self.chat_id, workspace),
                            }
                        ]
                    ]
                },
            }
            if command is not None:
                entry_fields["reply_parameters"] = {"message_id": command}
            sent = yield "sendMessage", entry_fields
            entry = sent["message_id"]
            if not positive_id(entry) or entry in (command, panel, source_image):
                raise ValueError("Invalid entry ID")
            session.entry = entry
            session.state = "waiting"
            session.deadline = time.time() + START_WINDOW
            session.command_pending = command is not None
            if not self.save():
                raise OSError("Could not persist entry")
            complete = True
            return session
        finally:
            if not complete:
                session.command_pending = False
                session.state = "deleting"
                self.save()
                self.tick_session(session, time.time())

    def opened(self, session):
        self.tick_session(session, time.time())
        for previous in tuple(self.sessions.values()):
            if (
                previous is not session
                and previous.source == session.source
                and previous.owner == session.owner
                and previous.source_image == session.source_image
                and previous.state in ("waiting", "active")
            ):
                self.close(previous)

    def usable(self, session):
        return session.state in ("waiting", "active") and session.deadline > time.time()

    def record_activity(self, session):
        now = time.time()
        if session.state not in ("waiting", "active") or session.deadline <= now:
            return False
        previous_state, previous_deadline = session.state, session.deadline
        session.state = "active"
        session.deadline = now + IDLE_WINDOW
        if not self.save():
            session.state, session.deadline = previous_state, previous_deadline
            return False
        if previous_state == "waiting":
            self.tick_session(session, time.time())
            return self.usable(session)
        return True

    def close(self, session, *, submitted=False):
        if not self.usable(session):
            return False
        previous = session.state
        session.state, session.submitted = "returning", submitted
        if not self.save():
            session.state, session.submitted = previous, False
            return False
        self.tick_session(session, time.time())
        return True

    def try_call(self, method, absent=(), **fields):
        """Return the retry delay on failure; a known missing target is already cleaned."""
        try:
            if self.call(method, **fields):
                return None
        except HTTPError as error:
            with error:
                description, retry = telegram_error(error)
                if error.code == 400 and any(
                    reason in description for reason in absent
                ):
                    return None
                logging.warning(
                    "Temporary Topic %s failed (HTTP %s)", method, error.code
                )
                return retry
        except SEND_ERRORS as error:
            logging.warning(
                "Temporary Topic %s failed (%s)", method, type(error).__name__
            )
        return RETRY_DELAY

    def show_return(self, session):
        note = "topic_session_closed"
        if session.source_image is not None:
            note = "tune_submitted" if session.submitted else "tune_cancelled"
        fields = {
            "text": self.tr(note),
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {
                            "text": self.tr("topic_session_return"),
                            "url": forum_link(self.chat_id, session.source),
                        }
                    ]
                ]
            },
        }
        try:
            if self.call("editMessageText", message_id=session.panel, **fields):
                return None
        except HTTPError as error:
            with error:
                reason, retry = telegram_error(error)
                if error.code == 400 and "message is not modified" in reason:
                    return None
                if error.code == 400 and "message to edit not found" in reason:
                    return self.try_call(
                        "sendMessage",
                        ("thread not found", "topic not found"),
                        message_thread_id=session.workspace,
                        **fields,
                    )
                if error.code == 400 and "thread not found" in reason:
                    return 0
                logging.warning("Temporary Topic return failed (HTTP %s)", error.code)
                return retry
        except SEND_ERRORS as error:
            logging.warning("Temporary Topic return failed (%s)", type(error).__name__)
        return RETRY_DELAY

    def tick_session(self, session, now):
        changed = False
        if session.state in DEADLINE_STATES and now >= session.deadline:
            session.state = "deleting"
            changed = True
        if session.command_pending and now >= session.command_retry:
            delay = self.try_call(
                "deleteMessage",
                ("message to delete not found",),
                message_id=session.command,
            )
            if delay is None:
                session.command_pending = False
            else:
                session.command_retry = now + delay
            changed = True
        if session.state == "returning" and now >= session.return_retry:
            delay = self.show_return(session)
            if delay is None:
                session.state = "closing"
                session.deadline = time.time() + RETURN_WINDOW
            elif delay == 0:
                session.state = "deleting"
            else:
                session.return_retry = now + delay
            changed = True
        if (
            session.entry
            and session.state not in ("waiting", "opening")
            and now >= session.entry_retry
        ):
            delay = self.try_call(
                "deleteMessage",
                ("message to delete not found",),
                message_id=session.entry,
            )
            if delay is None:
                session.entry = None
            else:
                session.entry_retry = now + delay
            changed = True
        if (
            session.state == "deleting"
            and not session.workspace_deleted
            and now >= session.workspace_retry
        ):
            delay = self.try_call(
                "deleteForumTopic",
                ("thread not found", "topic not found", "topic_id_invalid"),
                message_thread_id=session.workspace,
            )
            if delay is None:
                session.workspace_deleted = True
            else:
                session.workspace_retry = now + delay
            changed = True
        if (
            session.workspace_deleted
            and not session.entry
            and not session.command_pending
        ):
            # Ignore Telegram updates queued before this Topic was deleted.
            if not session.purge_after:
                session.purge_after = now + UPDATE_WINDOW
                changed = True
            elif now >= session.purge_after:
                del self.sessions[session.workspace]
                changed = True
        if changed:
            self.save()

    def tick(self):
        if not self.ready():
            return
        now = time.time()
        for session in tuple(self.sessions.values()):
            self.tick_session(session, now)

    def poll_timeout(self):
        if not self.available:
            return max(0, min(25, ceil(self.load_retry - time.time())))
        deadlines = []
        for session in self.sessions.values():
            if session.command_pending:
                deadlines.append(session.command_retry)
            if session.state in DEADLINE_STATES:
                deadlines.append(session.deadline)
            if session.state == "returning":
                deadlines.append(session.return_retry)
            if session.entry and session.state not in ("waiting", "opening"):
                deadlines.append(session.entry_retry)
            if session.state == "deleting" and not session.workspace_deleted:
                deadlines.append(session.workspace_retry)
            if session.purge_after:
                deadlines.append(session.purge_after)
        return max(0, min(25, ceil(min(deadlines) - time.time()))) if deadlines else 25
