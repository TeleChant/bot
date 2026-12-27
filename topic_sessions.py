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
    command: int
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

    def valid(self):
        return (
            all(
                positive_id(value)
                for value in (self.source, self.workspace, self.owner, self.command)
            )
            and self.source != self.workspace
            and self.state in STATES
            and all(
                value is None or positive_id(value)
                for value in (self.panel, self.entry)
            )
            and self.panel != self.command
            and (self.entry is None or self.entry not in (self.panel, self.command))
            and type(self.command_pending) is bool
            and type(self.workspace_deleted) is bool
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

    def has_permissions(self, bot_id):
        try:
            member = self.call("getChatMember", user_id=bot_id)
            return member["status"] == "creator" or (
                member["status"] == "administrator"
                and member.get("can_manage_topics") is True
                and member.get("can_delete_messages") is True
            )
        except SEND_ERRORS as error:
            logging.warning(
                "Could not verify temporary Topic permissions (%s)",
                type(error).__name__,
            )
            return False

    def open(self, source, owner, command, bot_id, panel_fields):
        """Return False to preserve the previous in-place settings entry as a fallback."""
        if (
            not self.available
            or not forum_link(self.chat_id, source)
            or not positive_id(owner)
        ):
            return False
        if any(session.command == command for session in self.sessions.values()):
            return True
        if not positive_id(bot_id) or not self.has_permissions(bot_id):
            return False
        session = None
        try:
            workspace = self.call(
                "createForumTopic", name=self.tr("topic_session_name")
            )["message_thread_id"]
            if (
                not positive_id(workspace)
                or workspace == source
                or workspace in self.sessions
            ):
                raise ValueError("Invalid temporary Topic ID")
            session = TopicSession(source, workspace, owner, command)
            self.sessions[workspace] = session
            if not self.save():
                raise OSError("Could not persist temporary Topic")
            panel = self.call(
                "sendMessage", message_thread_id=workspace, **panel_fields(workspace)
            )["message_id"]
            if not positive_id(panel):
                raise ValueError("Invalid settings panel ID")
            session.panel = panel
            if not self.save():
                raise OSError("Could not persist settings panel")
            entry = self.call(
                "sendMessage",
                message_thread_id=source,
                reply_parameters={"message_id": command},
                text=self.tr("topic_session_entry"),
                reply_markup={
                    "inline_keyboard": [
                        [
                            {
                                "text": self.tr("topic_session_enter"),
                                "url": forum_link(self.chat_id, workspace),
                            }
                        ]
                    ]
                },
            )["message_id"]
            if not positive_id(entry) or entry in (command, panel):
                raise ValueError("Invalid settings entry ID")
            session.entry = entry
            session.state = "waiting"
            session.deadline = time.time() + START_WINDOW
            session.command_pending = True
            if not self.save():
                raise OSError("Could not persist settings entry")
        except SEND_ERRORS as error:
            logging.warning(
                "Could not open temporary settings Topic (%s)", type(error).__name__
            )
            if session is not None:
                session.command_pending = False
                session.state = "deleting"
                self.save()
                self.tick_session(session, time.time())
            return False

        self.tick_session(session, time.time())
        for previous in tuple(self.sessions.values()):
            if (
                previous is not session
                and previous.source == source
                and previous.owner == owner
                and previous.state in ("waiting", "active")
            ):
                self.close(previous)
        return True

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

    def close(self, session):
        if not self.usable(session):
            return False
        previous = session.state
        session.state = "returning"
        if not self.save():
            session.state = previous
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
        fields = {
            "text": self.tr("topic_session_closed"),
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
