"""Telegram stand-ins that the tests share."""

from concurrent.futures import Future
from urllib.parse import parse_qs
from urllib.error import HTTPError

import httpx

from app.messaging.telegram_ptb import PtbTransport


def response(result):
    return httpx.Response(200, json={"ok": True, "result": result})


def form(request):
    return parse_qs(request.content.decode(), keep_blank_values=True)


def transport(api_handler, poll_handler=None):
    """Return the real transport with handlers in place of the network."""
    if poll_handler is None:

        def poll_handler(request):
            raise AssertionError("Unexpected request to the polling pool")

    return PtbTransport(
        api_options={"transport": httpx.MockTransport(api_handler)},
        poll_options={"transport": httpx.MockTransport(poll_handler)},
    )


class FakeTransport:
    """Pass every request to a function as (url, fields, timeout=...)."""

    def __init__(self, handler):
        self.handler = handler

    def request(self, api, method, fields, timeout, **options):
        return self.handler(f"{api}/{method}", fields, timeout=timeout, **options)

    def upload(self, api, method, fields, kind, filename, data, **options):
        return self.handler(
            f"{api}/{method}", fields, file=(kind, filename, data), **options
        )

    def submit_request(self, api, method, fields, timeout):
        future = Future()
        try:
            future.set_result(self.request(api, method, fields, timeout))
        except Exception as error:
            future.set_exception(error)
        return future


class ForumMessages:
    """Keep the messages that a Telegram client would see after each request."""

    def __init__(self, fallback):
        self.fallback = fallback
        self.messages = {}
        self.next_id = 1000
        self.deleted = set()
        self.refuse = set()
        self.refuse_markup = set()
        self.fail_send = False

    def add(self, chat_id, thread, *, sender=9, **fields):
        self.next_id += 1
        message = {
            "chat": {"id": chat_id, "type": "supergroup", "is_forum": True},
            "message_id": self.next_id,
            "from": {"id": sender, "is_bot": sender == 9},
            **fields,
        }
        if thread is not None:
            message["message_thread_id"] = thread
        self.messages[(chat_id, self.next_id)] = message
        return message

    def ids(self, chat_id, thread):
        return {
            message_id
            for (chat, message_id), message in self.messages.items()
            if chat == chat_id and message.get("message_thread_id") == thread
        }

    def __call__(self, url, fields=None, **kwargs):
        method = url.rsplit("/", 1)[-1]
        chat = (fields or {}).get("chat_id")
        if method == "sendMessage":
            if self.fail_send:
                raise TimeoutError()
            message = self.add(
                chat,
                fields.get("message_thread_id"),
                **{
                    key: value
                    for key, value in fields.items()
                    if key not in ("chat_id", "message_thread_id")
                },
            )
            return {"result": message.copy()}
        if method in ("deleteMessage", "deleteMessages"):
            ids = (
                fields["message_ids"]
                if method == "deleteMessages"
                else [fields["message_id"]]
            )
            if any((chat, message_id) in self.refuse for message_id in ids):
                raise HTTPError(url, 403, "Forbidden", {}, None)
            for message_id in ids:
                self.messages.pop((chat, message_id), None)
                self.deleted.add((chat, message_id))
            return {"result": True}
        if method in ("editMessageText", "editMessageReplyMarkup"):
            key = (chat, fields["message_id"])
            if key not in self.messages or (
                method == "editMessageReplyMarkup" and key in self.refuse_markup
            ):
                raise HTTPError(url, 403, "Forbidden", {}, None)
            self.messages[key].update(
                {
                    name: fields[name]
                    for name in ("text", "reply_markup")
                    if name in fields
                }
            )
            return {"result": self.messages[key].copy()}
        return self.fallback(url, fields, **kwargs)
