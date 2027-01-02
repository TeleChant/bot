"""Host-local SDXL terms and outstanding Telegram notices."""

import hashlib
import json
import re
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException
from threading import Lock
from urllib.error import HTTPError
from uuid import uuid4

from app.messaging.errors import RequestNotSent
from app.messaging.telegram_api import button, request, telegram_error, upload
from app.messaging.topic_sessions import positive_id
from app.paths import ASSETS
from app.storage.files import write_json
from app.storage.output_folders import topic_number

ACTION = "sdxl"
LICENSE = ASSETS / "licenses" / "sdxl-LICENSE.md"
TERMS_DIGEST = "19b6998b569b53ac1fc2158a8a3202c8699a9a4605b47075715d9c96be7fb6d0"
LICENSE_FILENAME = "LICENSE.md"
LICENSE_SIZE = 14_109
NOTICE_LIFETIME = 24 * 60 * 60
MAX_NOTICES = 512
MAX_DELETE_ATTEMPTS = 3
TELEGRAM_ERRORS = (HTTPException, OSError, KeyError, TypeError, ValueError)


def route(chat, thread):
    return chat, topic_number(thread)


def message_route(message):
    return route(message["chat"]["id"], message.get("message_thread_id"))


def own_notice(group, message):
    return (
        group.tuning.own_message(message)
        and message.get("from", {}).get("is_bot") is True
        and not any(
            key in message
            for key in (
                "forward_origin",
                "forward_date",
                "is_automatic_forward",
                "via_bot",
                "sender_business_bot",
                "business_connection_id",
            )
        )
    )


def license_document_id(message):
    document = message.get("document")
    if (
        isinstance(document, dict)
        and document.get("file_name") == LICENSE_FILENAME
        and document.get("file_size") == LICENSE_SIZE
        and isinstance(identifier := document.get("file_unique_id"), str)
        and identifier
    ):
        return identifier


def telegram_feedback(group, method, fields):
    try:
        request(group.api, method, fields, timeout=5)
    except HTTPError as error:
        error.close()
    except TELEGRAM_ERRORS:
        pass


@dataclass
class Notice:
    token: str
    created: float
    resume: Callable[[], None] | None = None
    message_id: int | None = None
    document_id: str | None = None
    uncertain: bool = False
    retried: bool = False
    delete_attempts: int = 0
    deleting: bool = False

    def matches(self, message, original):
        if self.message_id is not None:
            if self.message_id != message["message_id"]:
                return False
        elif not self.uncertain:
            return False
        if not positive_id(message.get("date")):
            return False
        quoted = message.get("reply_to_message")
        document_id = license_document_id(message)
        return (
            message["message_id"] != original
            and isinstance(quoted, dict)
            and isinstance(quoted.get("chat"), dict)
            and quoted.get("message_id") == original
            and quoted["chat"].get("id") == message["chat"]["id"]
            and (
                "message_thread_id" not in quoted
                or message_route(quoted) == message_route(message)
            )
            and document_id is not None
            and (self.document_id is None or document_id == self.document_id)
        )


class SdxlConsent:
    def __init__(self, path):
        self.path = path
        self.lock = Lock()
        self.notices = {}

    def read(self):
        try:
            if not stat.S_ISREG(self.path.lstat().st_mode):
                raise ValueError("SDXL agreement data is not a regular file")
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict) or any(
            not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not isinstance(users, list)
            or not all(map(positive_id, users))
            or len(set(users)) != len(users)
            for digest, users in data.items()
        ):
            raise ValueError("Invalid SDXL agreement data")
        return data

    def prune(self):
        now = time.monotonic()
        while self.notices:
            first = next(iter(self.notices))
            if now - self.notices[first].created < NOTICE_LIFETIME:
                break
            del self.notices[first]

    def _has_agreement(self, owner):
        try:
            return positive_id(owner) and owner in self.read().get(TERMS_DIGEST, ())
        except (OSError, ValueError):
            return False

    def require(self, group, reply, owner, *, on_block=None, resume=None):
        """Return true only if the verified requester already accepted the terms."""

        def feedback(key):
            telegram_feedback(group, "sendMessage", {**reply, "text": group.tr(key)})

        if not positive_id(owner):
            if on_block is not None:
                on_block()
            feedback("sdxl_person_required")
            return False
        destination = route(reply["chat_id"], reply.get("message_thread_id"))
        original = reply["reply_parameters"]["message_id"]
        key = (*destination, original, owner)
        with self.lock:
            self.prune()
            if self._has_agreement(owner):
                return True
            previous = self.notices.get(key)
            waiting = previous is not None and (
                not previous.uncertain
                or previous.message_id is not None
                or previous.retried
            )
            notice = None
            if (
                not waiting
                and positive_id(group.bot_id)
                and positive_id(original)
                and (previous is not None or len(self.notices) < MAX_NOTICES)
            ):
                # Only the newest nonce can act when the first upload may have arrived.
                notice = self.notices[key] = Notice(
                    uuid4().hex,
                    previous.created if previous is not None else time.monotonic(),
                    resume=previous.resume if previous is not None else resume,
                    retried=previous is not None,
                )
        if on_block is not None:
            on_block()
        if waiting:
            return False
        if notice is None:
            feedback("sdxl_notice_retry")
            return False

        def discard_unsent(*, attempted):
            with self.lock:
                if self.notices.get(key) is not notice:
                    return
                if previous is None:
                    del self.notices[key]
                else:
                    # A definitely unsent replacement leaves the original nonce usable.
                    previous.retried = attempted
                    self.notices[key] = previous

        try:
            content = LICENSE.read_bytes()
            if (
                len(content) != LICENSE_SIZE
                or hashlib.sha256(content).hexdigest() != TERMS_DIGEST
            ):
                raise ValueError("SDXL license digest differs")
        except (OSError, ValueError):
            discard_unsent(attempted=False)
            feedback("sdxl_notice_retry")
            return False
        data = f"{ACTION}:{notice.token}"
        uncertain = True
        caption = (
            "sdxl_prompt_agreement" if notice.resume is not None else "sdxl_agreement"
        )
        try:
            sent = upload(
                group.api,
                "sendDocument",
                {
                    **reply,
                    "caption": group.tr(caption),
                    "reply_markup": {
                        "inline_keyboard": [[button(group.tr("sdxl_agree"), data)]]
                    },
                },
                "document",
                LICENSE_FILENAME,
                content,
                retry=False,
                limit=10,
            )["result"]
            if (
                message_route(sent) == destination
                and own_notice(group, sent)
                and positive_id(sent["message_id"])
                and sent["message_id"] != original
                and (document_id := license_document_id(sent)) is not None
            ):
                with self.lock:
                    notice.message_id = sent["message_id"]
                    notice.document_id = document_id
                return False
        except RequestNotSent:
            uncertain = False
        except HTTPError as error:
            with error:
                uncertain = not 400 <= error.code < 500
        except TELEGRAM_ERRORS:
            pass
        # A subsequent authentic callback can confirm the Bot message and original reply.
        if uncertain:
            with self.lock:
                notice.uncertain = True
        else:
            discard_unsent(attempted=True)
        feedback("sdxl_notice_retry")
        return False

    def forget(self, key, notice):
        with self.lock:
            if self.notices.get(key) is notice:
                del self.notices[key]

    def save_agreement(self, owner):
        data = self.read()
        users = set(data.get(TERMS_DIGEST, ()))
        if owner not in users:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            data[TERMS_DIGEST] = sorted(users | {owner})
            write_json(self.path, data)

    def delete_notice(self, group, key, notice):
        gone = False
        try:
            gone = (
                request(
                    group.api,
                    "deleteMessage",
                    {"chat_id": key[0], "message_id": notice.message_id},
                    timeout=5,
                )["result"]
                is True
            )
        except HTTPError as error:
            with error:
                description, _ = telegram_error(error)
            gone = (
                error.code in (400, 404)
                and "message to delete not found" in description
            )
        except TELEGRAM_ERRORS:
            pass
        if gone or notice.delete_attempts >= MAX_DELETE_ATTEMPTS:
            self.forget(key, notice)
        else:
            with self.lock:
                notice.deleting = False

    def accept(self, group, query, token, *, present):
        user, message = query["from"], query["message"]
        owner = user.get("id")
        destination = message_route(message)
        text, delete, resume = "sdxl_notice_stale", None, None
        with self.lock:
            self.prune()
            if (
                present
                and message.get("date") != 0
                and positive_id(message.get("message_id"))
                and own_notice(group, message)
                and destination[0] == group.chat_id
            ):
                for key, notice in self.notices.items():
                    if (
                        key[:2] == destination
                        and notice.token == token
                        and notice.matches(message, key[2])
                    ):
                        if (
                            not positive_id(owner)
                            or user.get("is_bot") is not False
                            or owner != key[3]
                        ):
                            text = "sdxl_person_required"
                        else:
                            notice.message_id = message["message_id"]
                            notice.document_id = license_document_id(message)
                            try:
                                # Cleanup retries follow a saved agreement.
                                if not notice.delete_attempts:
                                    self.save_agreement(owner)
                            except (OSError, ValueError):
                                text = "sdxl_agreement_retry"
                            else:
                                resume, notice.resume = notice.resume, None
                                text = (
                                    "sdxl_prompt_agreement_saved"
                                    if resume is not None
                                    else "sdxl_agreement_saved"
                                )
                                if not notice.deleting:
                                    notice.deleting = True
                                    notice.delete_attempts += 1
                                    delete = key, notice
                        break
        telegram_feedback(
            group,
            "answerCallbackQuery",
            {"callback_query_id": query["id"], "text": group.tr(text)},
        )
        try:
            if resume is not None:
                resume()
        finally:
            if delete is not None:
                self.delete_notice(group, *delete)
