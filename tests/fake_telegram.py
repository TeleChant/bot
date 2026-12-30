"""Telegram stand-ins that the tests share."""

from concurrent.futures import Future
from urllib.parse import parse_qs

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

    def request(self, api, method, fields, timeout):
        return self.handler(f"{api}/{method}", fields, timeout=timeout)

    def submit_request(self, api, method, fields, timeout):
        future = Future()
        try:
            future.set_result(self.request(api, method, fields, timeout))
        except Exception as error:
            future.set_exception(error)
        return future
