"""Run PTB's HTTP transport behind TeleChant's synchronous Telegram API."""

import asyncio
import io
import json
import logging
from concurrent.futures import CancelledError, wait
from contextvars import ContextVar
from dataclasses import dataclass, field
from queue import Empty, SimpleQueue
from threading import RLock, Thread
from urllib.error import HTTPError

import httpx
from telegram.error import NetworkError
from telegram.request import HTTPXRequest

from app.messaging.errors import PollInterrupted, RequestNotSent
from app.network_wait import interrupt

CONNECT_TIMEOUT = 30
# More than the threads that send messages and files at the same time.
API_CONNECTIONS = 16
FILTERED_LOGGERS = ("httpx", "httpcore.socks")
# HTTPX raises these before it writes any part of the HTTP request. This holds for
# HTTP/1.1 without redirects. Recheck it before enabling HTTP/2 or following redirects.
NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class Attempt:
    """Follow one request through httpcore's trace events.

    Until the headers of the Telegram request itself start, nothing of it was sent.
    That includes the tunnel through an HTTP or SOCKS proxy. A SOCKS handshake also
    gets a time limit here, because httpcore runs it without one.
    """

    def __init__(self, limit, connect_limit=None):
        self.limit = limit
        self.connecting = self.handshake = self.expired = False
        self.timer = self.stream = self.status = None
        self.connect_timer = None
        if connect_limit is not None:
            self.connect_timer = asyncio.get_running_loop().call_later(
                connect_limit, self.expire, asyncio.current_task()
            )

    def expire(self, task):
        self.expired = True
        task.cancel()

    def end_connect(self):
        if self.connect_timer is not None:
            self.connect_timer.cancel()
            self.connect_timer = None

    async def trace(self, event, info):
        if event.endswith("connect_tcp.started"):
            self.connecting = True
        elif event.endswith("connect_tcp.complete"):
            self.stream = info["return_value"]
        elif event.endswith("setup_socks5_connection.started"):
            self.handshake = True
            self.timer = asyncio.get_running_loop().call_later(
                self.limit, self.expire, asyncio.current_task()
            )
        elif event.endswith("setup_socks5_connection.complete"):
            self.handshake = False
            self.timer.cancel()
        elif event.endswith("send_request_headers.started"):
            if info["request"].method != b"CONNECT":
                self.connecting = False
                self.end_connect()
        elif event.endswith("receive_response_headers.complete"):
            if not self.connecting:
                self.status = info["return_value"][1]

    async def close(self):
        self.end_connect()
        if self.timer is not None:
            self.timer.cancel()
        if self.handshake and self.stream is not None:
            # httpcore forgets this connection without closing it.
            try:
                await self.stream.aclose()
            except Exception as error:
                logging.warning(
                    "Could not close a connection (%s)", type(error).__name__
                )


attempt = ContextVar("attempt")


async def follow_request(request):
    request.extensions["trace"] = attempt.get().trace


class TransportError(OSError):
    delivery_uncertain = True


class ResponseError(HTTPError):
    @property
    def delivery_uncertain(self):
        return self.code == 408 or not 400 <= self.code < 500


@dataclass
class BotAPIData:
    """Provide the payload attributes used by PTB 22.8's HTTPXRequest."""

    fields: dict
    multipart_data: dict = field(default_factory=dict)

    @property
    def json_parameters(self):
        # Telegram form parameters use JSON for structured values and literal
        # values for strings. Preserve the distinction between null and absent.
        return {
            key: value if isinstance(value, str) else json.dumps(value)
            for key, value in self.fields.items()
        }


def hide_telegram_url(record):
    # HTTPX logs full URLs at INFO. Telegram embeds the bot token in the path.
    # The SOCKS records of httpcore contain the proxy password.
    return (
        record.name != "httpcore.socks"
        and "api.telegram.org/" not in record.getMessage()
    )


class PtbTransport:
    def __init__(self, *, poll_options=None, api_options=None):
        self.poll_options = poll_options or {}
        self.api_options = api_options or {}
        self.pending = set()
        self.background = set()
        self.poll_future = None
        self.poll_interrupted = False
        self.lock = RLock()  # Canceling a request calls forget() at once.
        self.accepting = False
        self.busy = {}  # How many requests use each client.
        # A logger keeps one copy of a function, so each transport adds its own.
        self.log_filter = lambda record: hide_telegram_url(record)

    def __enter__(self):
        self.loop = asyncio.new_event_loop()
        self.worker = Thread(
            target=self.loop.run_forever, name="telegram-ptb", daemon=True
        )
        for name in FILTERED_LOGGERS:
            logging.getLogger(name).addFilter(self.log_filter)
        self.worker.start()
        try:
            asyncio.run_coroutine_threadsafe(self.open_clients(), self.loop).result()
        except BaseException:
            self.stop_loop()
            raise
        self.accepting = True
        return self

    @staticmethod
    def new_client(size, options):
        return HTTPXRequest(
            connection_pool_size=size,
            httpx_kwargs={
                **options,
                "follow_redirects": False,
                "event_hooks": {"request": [follow_request]},
            },
        )

    async def open_clients(self):
        self.poll = self.new_client(1, self.poll_options)
        try:
            self.api = self.new_client(API_CONNECTIONS, self.api_options)
            try:
                await self.poll.initialize()
                await self.api.initialize()
            except BaseException:
                await self.api.shutdown()
                raise
        except BaseException:
            await self.poll.shutdown()
            raise

    async def exchange_shared(self, name, *args):
        """Use a shared client, and replace it if it could not connect.

        A failed TLS handshake through a proxy permanently occupies a pool slot in
        httpcore, so an old client could end up with no slots at all.
        """
        client = getattr(self, name)
        self.busy[client] = self.busy.get(client, 0) + 1
        try:
            return await self.exchange(client, *args)
        except RequestNotSent:
            if getattr(self, name) is client:
                await self.replace_client(name)
            raise
        finally:
            self.busy[client] -= 1
            if not self.busy[client]:
                del self.busy[client]
                if getattr(self, name) is not client:
                    await self.close_client(client)

    async def replace_client(self, name):
        fresh = (
            self.new_client(1, self.poll_options)
            if name == "poll"
            else self.new_client(API_CONNECTIONS, self.api_options)
        )
        try:
            await fresh.initialize()
        except Exception as error:
            logging.warning("Could not renew connections (%s)", type(error).__name__)
            await self.close_client(fresh)
        else:
            setattr(self, name, fresh)

    @staticmethod
    async def close_client(client):
        try:
            await client.shutdown()
        except Exception as error:
            # Telegram may already have the request, so keep its result.
            logging.warning("Could not close a connection (%s)", type(error).__name__)

    async def close_clients(self):
        # An interrupted synchronous caller can cancel its future before the
        # loop has finished unwinding the request and closing its connection.
        await asyncio.gather(
            *(asyncio.all_tasks() - {asyncio.current_task()}), return_exceptions=True
        )
        try:
            await self.poll.shutdown()
        finally:
            await self.api.shutdown()

    def stop_loop(self):
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.worker.join()
            self.loop.close()
        finally:
            for name in FILTERED_LOGGERS:
                logging.getLogger(name).removeFilter(self.log_filter)

    def __exit__(self, *_):
        with self.lock:
            self.accepting = False
            pending = tuple(self.pending - self.background)
            for future in tuple(self.background):
                future.cancel()
        wait(pending)
        try:
            asyncio.run_coroutine_threadsafe(self.close_clients(), self.loop).result()
        finally:
            self.stop_loop()

    def interrupt_poll(self):
        with self.lock:
            if self.poll_future is None or not self.poll_future.cancel():
                # The poll may be between selecting its timeout and submitting.
                self.poll_interrupted = True

    def submit(self, function, *args, polling=False, background=False):
        with self.lock:
            if not self.accepting:
                raise OSError("Telegram transport is closed")
            if polling and self.poll_interrupted:
                self.poll_interrupted = False
                raise PollInterrupted
            future = asyncio.run_coroutine_threadsafe(function(*args), self.loop)
            self.pending.add(future)
            if background:
                self.background.add(future)
            if polling:
                self.poll_future = future
        future.add_done_callback(self.forget)
        return future

    def forget(self, future):
        with self.lock:
            self.pending.discard(future)
            self.background.discard(future)
            if self.poll_future is future:
                self.poll_future = None

    def run(self, function, *args, polling=False, background=False):
        future = self.submit(function, *args, polling=polling, background=background)
        try:
            if wait_for_network := interrupt.get():
                completed = SimpleQueue()
                future.add_done_callback(lambda _: completed.put(None))
                while True:
                    try:
                        # Wait on the queue so signals cannot unwind a Future lock.
                        # The timeout lets Windows dispatch signals during long waits.
                        wait_for_network(completed.get, timeout=0.5)
                        break
                    except Empty:
                        pass
            return future.result()
        except CancelledError:
            if polling:
                raise PollInterrupted from None
            raise
        except (KeyboardInterrupt, SystemExit):
            future.cancel()
            raise

    @staticmethod
    async def exchange(client, url, method, data, timeout, connect_limit=None):
        connect_timeout = min(timeout, CONNECT_TIMEOUT)
        current = Attempt(connect_timeout, connect_limit)
        attempt.set(current)
        try:
            code, body = await client.do_request(
                url=url,
                method=method,
                request_data=data,
                read_timeout=timeout,
                write_timeout=timeout,
                connect_timeout=connect_timeout,
            )
        except asyncio.CancelledError:
            if not current.expired:
                raise
            raise RequestNotSent("Telegram connection timed out") from None
        except Exception as error:
            cause = error.__cause__ if isinstance(error, NetworkError) else error
            # A broken SOCKS answer raises errors that HTTPX does not map.
            if current.connecting or isinstance(cause, NOT_SENT_ERRORS):
                raise RequestNotSent(type(cause).__name__) from None
            if current.status is not None and not 200 <= current.status < 300:
                # The status is an answer, even if the rest of it was lost.
                code, body = current.status, b""
            elif not isinstance(error, (NetworkError, OSError)):
                raise
            else:  # HTTPX does not map every error, such as ssl.SSLError.
                raise TransportError("Telegram network request failed") from None
        finally:
            await current.close()
        if not 200 <= code < 300:
            raise ResponseError(
                "Telegram", code, "Telegram request failed", {}, io.BytesIO(body)
            )
        return body

    async def exchange_upload(self, url, data, timeout, connect_limit=None):
        # A failed TLS handshake through a proxy permanently occupies a pool slot in
        # httpcore. A separate client keeps upload retries from blocking messages.
        client = self.new_client(1, self.api_options)
        try:
            await client.initialize()
            return await self.exchange(
                client, url, "POST", data, timeout, connect_limit
            )
        finally:
            await self.close_client(client)

    def request(
        self, api, method, fields, timeout, *, connect_limit=None, background=False
    ):
        return self.run(
            self.request_result,
            api,
            method,
            fields,
            timeout,
            connect_limit,
            polling=method == "getUpdates" and (fields or {}).get("limit") != 1,
            background=background,
        )

    def submit_request(self, api, method, fields, timeout):
        return self.submit(self.request_result, api, method, fields, timeout)

    async def request_result(self, api, method, fields, timeout, connect_limit=None):
        data = BotAPIData(fields) if fields is not None else None
        body = await self.exchange_shared(
            "poll" if method == "getUpdates" else "api",
            f"{api}/{method}",
            "POST" if data is not None else "GET",
            data,
            timeout,
            connect_limit,
        )
        return self.read_result(body)

    @staticmethod
    def read_result(body):
        try:
            payload = json.loads(body)
        except ValueError:
            raise TransportError("Telegram returned an invalid response") from None
        if not isinstance(payload, dict):
            raise TransportError("Telegram returned an invalid response")
        if payload.get("ok") is False:
            code = payload.get("error_code")
            if type(code) is not int or not 400 <= code < 600:
                raise TransportError("Telegram returned an invalid error response")
            raise ResponseError(
                "Telegram", code, "Telegram request failed", {}, io.BytesIO(body)
            )
        if "result" not in payload:
            raise TransportError("Telegram returned no result")
        return payload

    def upload(
        self,
        api,
        method,
        fields,
        kind,
        filename,
        data,
        *,
        limit=None,
        connect_limit=None,
        background=False,
    ):
        files = {kind: (filename, data, "application/octet-stream")}
        data = BotAPIData(fields, files)
        url = f"{api}/{method}"
        if limit is None:
            return self.read_result(
                self.run(
                    self.exchange_upload,
                    url,
                    data,
                    300,
                    connect_limit,
                    background=background,
                )
            )

        async def limited_upload():
            try:
                return await asyncio.wait_for(
                    self.exchange_upload(url, data, 300, connect_limit), limit
                )
            except asyncio.TimeoutError:
                raise TransportError("Telegram upload took too long") from None

        return self.read_result(self.run(limited_upload, background=background))

    def download(self, url):
        return self.run(self.exchange_shared, "api", url, "GET", None, 60)
