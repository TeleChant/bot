"""Telegram command registration and retries."""

import json
import logging
import time
from http.client import HTTPException
from queue import Empty
from urllib.error import HTTPError

from app.messaging.telegram_api import request as telegram_request
from app.translations import DEFAULT_LANGUAGE, translate

COMMAND_RETRY_DELAYS = (1, 3, 10)


def queue_commands(updates, language=DEFAULT_LANGUAGE, chat_id=None):
    scope = {"type": "all_group_chats"}
    if chat_id is not None:
        scope = {"type": "chat", "chat_id": chat_id}
    updates.put(
        (
            "setMyCommands",
            {
                "scope": scope,
                "commands": [
                    {
                        "command": command,
                        "description": translate(language, f"{command}_command"),
                    }
                    for command in (
                        "start",
                        "topic_settings",
                        "jobs",
                        "help",
                    )
                ],
            },
        )
    )


def run_command_updates(api, updates, stopping):
    pending = {}
    while not stopping.is_set():
        next_scope = min(pending, key=lambda scope: pending[scope][0], default=None)
        timeout = None
        if next_scope is not None:
            timeout = max(0, pending[next_scope][0] - time.monotonic())
        try:
            update = updates.get(timeout=timeout)
        except Empty:
            scope = next_scope
            _, attempt, update = pending.pop(scope)
            if update is None:
                continue
        else:
            if update is None:
                return
            target_scope = update[1].get("scope", {})
            scope = target_scope.get("type", "default"), target_scope.get("chat_id")
            if scope in pending:
                deadline, attempt, _ = pending[scope]
                pending[scope] = deadline, attempt, update
                continue
            attempt = 0

        if stopping.is_set():
            return
        method, fields = update
        retry_after = 0
        try:
            telegram_request(api, method, fields, timeout=5)
        except HTTPError as error:
            with error:
                failure = f"HTTP {error.code}"
                retryable = error.code in (408, 429) or 500 <= error.code < 600
                if error.code == 429:
                    try:
                        retry_after = max(
                            1, int(json.load(error)["parameters"]["retry_after"])
                        )
                    except (
                        HTTPException,
                        KeyError,
                        OSError,
                        OverflowError,
                        TypeError,
                        ValueError,
                    ):
                        retry_after = 5
        except (HTTPException, OSError, ValueError) as error:
            failure = type(error).__name__
            retryable = isinstance(
                error, (HTTPException, OSError, json.JSONDecodeError)
            )
        else:
            continue

        if retryable and attempt < len(COMMAND_RETRY_DELAYS):
            delay = max(retry_after, COMMAND_RETRY_DELAYS[attempt])
            pending[scope] = time.monotonic() + delay, attempt + 1, update
            logging.warning(
                "Telegram %s for scope %s failed (%s). Retrying in %s seconds.",
                method,
                scope,
                failure,
                delay,
            )
        else:
            logging.warning(
                "Telegram %s for scope %s failed (%s)", method, scope, failure
            )
            if retry_after:
                # 重試已用完，仍須等 Telegram 的限流期限後才能發送新設定。
                pending[scope] = time.monotonic() + retry_after, 0, None
