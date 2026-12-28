import asyncio
import json
import logging
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from email import policy
from email.parser import BytesParser
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image

import bot
import telegram_api
from tests.fake_telegram import form, response, transport
from telegram_ptb import PtbTransport, ResponseError, TransportError
from topic_sessions import TopicSession, TopicSessions

API = "https://api.telegram.org/botTEST"
# For tests with real connections, which must never reach Telegram.
LOCAL_API = "https://telegram.test/botTEST"


class PtbTransportTest(unittest.TestCase):
    def test_poll_and_worker_requests_use_separate_pools_on_one_loop(self):
        seen = []
        entered = threading.Event()

        async def poll(request):
            nonlocal release
            release = asyncio.Event()
            seen.append(("poll", asyncio.get_running_loop(), request.url.path))
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=5)
            return response([])

        async def send(request):
            seen.append(("api", asyncio.get_running_loop(), request.url.path))
            release.set()
            return response({"message_id": 4})

        release = None
        with transport(send, poll) as client, ThreadPoolExecutor(1) as worker:
            pending = worker.submit(
                client.request, API, "getUpdates", {"offset": 2}, 35
            )
            self.assertTrue(entered.wait(5))
            result = client.request(API, "sendMessage", {"text": "test"}, 3)
            self.assertEqual(result["result"]["message_id"], 4)
            self.assertEqual(pending.result(5)["result"], [])
            loop = client.loop
            self.assertEqual(
                seen,
                [
                    ("poll", loop, "/botTEST/getUpdates"),
                    ("api", loop, "/botTEST/sendMessage"),
                ],
            )
        self.assertTrue(loop.is_closed())

    def test_form_markup_scopes_multipart_and_download(self):
        trace = []

        def receive(request):
            method = request.url.path.rsplit("/", 1)[-1]
            if method == "photo.png":
                self.assertEqual(request.url.path, "/file/botTEST/photos/photo.png")
                self.assertEqual(request.method, "GET")
                return httpx.Response(200, content=b"image")
            if method == "getFile":
                self.assertEqual(form(request), {"file_id": ["opaque"]})
                return response({"file_path": "photos/photo.png"})
            if method == "sendDocument":
                data = BytesParser(policy=policy.default).parsebytes(
                    b"Content-Type: "
                    + request.headers["Content-Type"].encode()
                    + b"\r\nMIME-Version: 1.0\r\n\r\n"
                    + request.content
                )
                parts = {
                    part.get_param("name", header="content-disposition"): part
                    for part in data.iter_parts()
                }
                self.assertEqual(parts["document"].get_filename(), "測試.png")
                self.assertEqual(parts["document"].get_payload(decode=True), b"PNG")
                self.assertEqual(
                    parts["document"].get_content_type(), "application/octet-stream"
                )
                self.assertEqual(
                    json.loads(parts["reply_parameters"].get_payload()),
                    {"message_id": 9},
                )
                self.assertEqual(parts["message_thread_id"].get_payload(), "40")
            else:
                trace.append(form(request))
            return response({"message_id": 4})

        with patch("telegram_ptb.PtbTransport", return_value=transport(receive)):
            with telegram_api.telegram_transport():
                for fields in (
                    {},
                    {"message_thread_id": None},
                    {"message_thread_id": 1},
                    {"message_thread_id": 40},
                ):
                    telegram_api.request(
                        API,
                        "sendMessage",
                        {
                            "chat_id": -42,
                            "text": "輸入 CFG",
                            "reply_markup": telegram_api.force_reply(selective=True),
                            "reply_parameters": {"message_id": 9},
                            **fields,
                        },
                    )
                telegram_api.request(
                    API,
                    "sendMessage",
                    {
                        "reply_markup": {
                            "inline_keyboard": [
                                [telegram_api.copy_button("複製", "123")]
                            ]
                        }
                    },
                )
                telegram_api.upload(
                    API,
                    "sendDocument",
                    {
                        "chat_id": -42,
                        "message_thread_id": 40,
                        "reply_parameters": {"message_id": 9},
                    },
                    "document",
                    "測試.png",
                    b"PNG",
                )
                self.assertEqual(telegram_api.download(API, "opaque"), b"image")
        self.assertEqual(
            [item.get("message_thread_id") for item in trace[:4]],
            [None, ["null"], ["1"], ["40"]],
        )
        self.assertEqual(trace[0]["text"], ["輸入 CFG"])
        self.assertEqual(trace[0]["chat_id"], ["-42"])
        self.assertEqual(json.loads(trace[0]["reply_parameters"][0]), {"message_id": 9})
        self.assertEqual(
            json.loads(trace[0]["reply_markup"][0]),
            {
                "force_reply": True,
                "selective": True,
            },
        )
        self.assertEqual(
            json.loads(trace[-1]["reply_markup"][0]),
            {
                "inline_keyboard": [[{"text": "複製", "copy_text": {"text": "123"}}]],
            },
        )

    def test_upload_retries_confirmed_rate_limit_and_never_replays_unknown_delivery(
        self,
    ):
        for failure in ("429", "502", "disconnect", "broken response", "redirect"):
            with self.subTest(failure=failure):
                requests = []

                def receive(request):
                    requests.append(request.url.path)
                    if len(requests) > 1:
                        return response(True)
                    if failure == "429":
                        return httpx.Response(
                            429, json={"parameters": {"retry_after": 9}}
                        )
                    if failure == "502":
                        return httpx.Response(502, text="gateway")
                    if failure == "disconnect":
                        raise httpx.ReadError(f"failed after send: {request.url}")
                    if failure == "redirect":
                        return httpx.Response(
                            307, headers={"Location": str(request.url)}
                        )
                    return httpx.Response(200, content=b"{")

                with (
                    patch("telegram_ptb.PtbTransport", return_value=transport(receive)),
                    telegram_api.telegram_transport(),
                    patch.object(telegram_api.time, "sleep") as sleep,
                ):
                    args = (
                        API,
                        "sendPhoto",
                        {"chat_id": -42},
                        "photo",
                        "image.jpg",
                        b"JPEG",
                    )
                    if failure == "429":
                        self.assertTrue(telegram_api.upload(*args)["result"])
                        sleep.assert_called_once_with(9)
                        self.assertEqual(len(requests), 2)
                    else:
                        with self.assertRaises(OSError) as raised:
                            telegram_api.upload(*args)
                        self.assertNotIn("botTEST", str(raised.exception))
                        sleep.assert_not_called()
                        self.assertEqual(len(requests), 1)
                        self.assertTrue(
                            telegram_api.delivery_uncertain(raised.exception)
                        )

    def attempt_upload(self, outcomes, method="sendPhoto", kind="photo"):
        """Play one outcome per request and return bodies, delays, and the result."""
        bodies, outcomes = [], iter(outcomes)

        def receive(request):
            bodies.append(request.content.split(b"\r\n", 1)[1])
            self.assertLessEqual(request.extensions["timeout"]["connect"], 30)
            self.assertEqual(request.extensions["timeout"]["read"], 300)
            outcome = next(outcomes)
            if isinstance(outcome, type):
                raise outcome(f"failed: {request.url}")
            return outcome

        with (
            patch("telegram_ptb.PtbTransport", return_value=transport(receive)),
            telegram_api.telegram_transport(),
            patch.object(telegram_api.time, "sleep") as sleep,
        ):
            try:
                result = telegram_api.upload(
                    API, method, {"chat_id": -42}, kind, "image", b"IMAGE"
                )
            except OSError as error:
                result = error
        self.assertEqual([body.count(b"IMAGE") for body in bodies], [1] * len(bodies))
        return len(bodies), [call.args[0] for call in sleep.call_args_list], result

    def test_upload_retries_only_requests_that_were_not_sent(self):
        for method, kind in (("sendPhoto", "photo"), ("sendDocument", "document")):
            for error in (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                with (
                    self.subTest(method=method, error=error.__name__),
                    self.assertLogs(level="WARNING") as logs,
                ):
                    count, delays, result = self.attempt_upload(
                        [error, error, response(True)], method, kind
                    )
                    self.assertTrue(result["result"])
                    self.assertEqual((count, delays), (3, [5, 15]))
                    self.assertIn(error.__name__, logs.output[0])
                    self.assertNotIn("botTEST", "".join(logs.output))
            for error in (
                httpx.ReadError,
                httpx.ReadTimeout,
                httpx.WriteError,
                httpx.WriteTimeout,
                httpx.RemoteProtocolError,
                httpx.ProxyError,
            ):
                with self.subTest(method=method, error=error.__name__):
                    count, delays, result = self.attempt_upload([error], method, kind)
                    self.assertIsInstance(result, OSError)
                    self.assertEqual((count, delays), (1, []))
                    self.assertNotIn("botTEST", str(result))

    def test_upload_stops_when_a_retry_may_have_been_sent(self):
        count, delays, result = self.attempt_upload(
            [httpx.ConnectError, httpx.ReadError]
        )
        self.assertIsInstance(result, OSError)
        self.assertEqual((count, delays), (2, [5]))

    def test_upload_connection_and_rate_limit_retries_share_one_limit(self):
        limited = httpx.Response(429, json={"parameters": {"retry_after": 9}})
        count, delays, result = self.attempt_upload(
            [httpx.ConnectError, limited, httpx.ConnectError, response(True)]
        )
        self.assertTrue(result["result"])
        self.assertEqual((count, delays), (4, [5, 9, 30]))
        count, delays, result = self.attempt_upload([httpx.ConnectError] * 5)
        self.assertIsInstance(result, OSError)
        self.assertEqual((count, delays), (5, [5, 15, 30, 60]))

    def test_close_failure_never_replaces_the_upload_result(self):
        class FailingClose(httpx.MockTransport):
            async def aclose(self):
                raise close_error(f"close failed: {API}")

        limited = httpx.Response(429, json={"parameters": {"retry_after": 9}})
        # Each case lists the outcomes, the expected requests and delays, and success.
        for name, outcomes, count, delays, delivered in (
            ("sent", [response(True)], 1, [], True),
            ("retried", [httpx.ConnectError, response(True)], 2, [5], True),
            ("limited", [limited, response(True)], 2, [9], True),
            ("uncertain", [httpx.ReadError], 1, [], False),
            ("rejected", [httpx.Response(400, json={"ok": False})], 1, [], False),
        ):
            for close_error in (
                httpx.ConnectError,
                telegram_api.RequestNotSent,
                OSError,
                RuntimeError,
            ):
                with self.subTest(name=name, close_error=close_error.__name__):
                    remaining, requests = iter(outcomes), []

                    def receive(request):
                        requests.append(request)
                        outcome = next(remaining)
                        if isinstance(outcome, type):
                            raise outcome("offline")
                        return outcome

                    client = PtbTransport(poll_options={"trust_env": False})
                    with (
                        patch("telegram_ptb.PtbTransport", return_value=client),
                        telegram_api.telegram_transport(),
                        patch.object(telegram_api.time, "sleep") as sleep,
                        self.assertLogs(level="WARNING") as logs,
                    ):
                        client.api_options = {"transport": FailingClose(receive)}
                        args = (API, "sendPhoto", {}, "photo", "a.jpg", b"JPEG")
                        if delivered:
                            self.assertTrue(telegram_api.upload(*args)["result"])
                        else:
                            with self.assertRaises(OSError) as raised:
                                telegram_api.upload(*args)
                            expected = (
                                ResponseError if name == "rejected" else TransportError
                            )
                            self.assertIs(type(raised.exception), expected)
                    self.assertEqual(len(requests), count)
                    self.assertEqual(
                        [call.args[0] for call in sleep.call_args_list], delays
                    )
                    self.assertIn(close_error.__name__, "".join(logs.output))
                    self.assertNotIn("botTEST", "".join(logs.output))

    def test_messages_are_not_resent_after_connection_failure(self):
        requests = []

        def receive(request):
            requests.append(request)
            raise httpx.ConnectError("offline")

        with transport(receive) as client, self.assertRaises(OSError):
            client.request(API, "sendMessage", {"text": "test"}, 3)
        self.assertEqual(len(requests), 1)

    def enter(self, context):
        stack = ExitStack()
        self.addCleanup(stack.close)
        return stack.enter_context(context)

    @contextmanager
    def tcp_server(self, handle):
        """Serve connections until the test ends, without waiting on a missing client."""
        with socket.create_server(("127.0.0.1", 0)) as server:
            server.settimeout(0.05)
            stopped = threading.Event()

            def answer(connection):
                with connection:
                    connection.settimeout(5)
                    handle(connection)

            def serve():
                while not stopped.is_set():
                    try:
                        connection, _ = server.accept()
                    except TimeoutError:
                        continue
                    answers.append(worker.submit(answer, connection))

            answers = []
            with ThreadPoolExecutor(16) as worker:
                served = worker.submit(serve)
                try:
                    yield server.getsockname()[1]
                finally:
                    stopped.set()
            for future in (served, *answers):
                future.result()

    def test_real_connection_failures_are_recognized_as_not_sent(self):
        direct = {"trust_env": False}
        with PtbTransport(api_options=direct, poll_options=direct) as client:
            with self.tcp_server(lambda connection: connection.recv(1)) as port:
                url = f"https://127.0.0.1:{port}/botTEST"
                with self.assertRaises(telegram_api.RequestNotSent):
                    client.upload(url, "sendPhoto", {}, "photo", "a.jpg", b"JPEG")
            with self.assertRaises(telegram_api.RequestNotSent):
                client.upload(url, "sendPhoto", {}, "photo", "a.jpg", b"JPEG")

    def test_failed_proxy_tunnels_do_not_use_up_connections_for_messages(self):
        seen = []

        def proxy(connection):
            with connection.makefile("rb") as stream:
                method = stream.readline().split()[0]
                seen.append(method)
                length = 0
                while (line := stream.readline().strip()) != b"":
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1])
                if method == b"CONNECT":
                    connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                    stream.read(1)
                    return
                stream.read(length)
            connection.sendall(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                b'Content-Length: 26\r\n\r\n{"ok": true, "result": 11}'
            )

        with self.tcp_server(proxy) as port:
            client = PtbTransport(
                api_options={"trust_env": False, "proxy": f"http://127.0.0.1:{port}"},
                poll_options={"trust_env": False},
            )
            with (
                patch("telegram_ptb.PtbTransport", return_value=client),
                telegram_api.telegram_transport(),
                patch.object(telegram_api.time, "sleep"),
                self.assertLogs(level="WARNING"),
            ):
                with self.assertRaises(telegram_api.RequestNotSent):
                    telegram_api.upload(
                        LOCAL_API, "sendPhoto", {}, "photo", "a.jpg", b"JPEG"
                    )
                self.assertEqual(seen, [b"CONNECT"] * 5)
                for _ in range(5):
                    result = telegram_api.request(
                        "http://telegram.test/botTEST", "sendMessage", {"text": "x"}, 3
                    )
                    self.assertEqual(result["result"], 11)
        self.assertEqual(seen[5:], [b"POST"] * 5)

    def test_polling_and_messages_recover_after_failed_proxy_tunnels(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def proxy(connection):
            with connection.makefile("rb") as stream:
                line, length = stream.readline(), 0
                while (header := stream.readline().strip()) != b"":
                    if header.lower().startswith(b"content-length:"):
                        length = int(header.split(b":")[1])
                if line.startswith(b"CONNECT"):
                    connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                    stream.read(1)
                    return
                stream.read(length)
                if b"/sendPhoto" in line:
                    entered.set()
                    release.wait(5)
            connection.sendall(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                b'Content-Length: 26\r\n\r\n{"ok": true, "result": 11}'
            )

        plain = "http://telegram.test/botTEST"
        with self.tcp_server(proxy) as port, ThreadPoolExecutor(1) as worker:
            options = {"trust_env": False, "proxy": f"http://127.0.0.1:{port}"}
            transport = PtbTransport(api_options=options, poll_options=options)
            pools, new_client = [], transport.new_client

            def record(size, options):
                pools.append(new_client(size, options))
                return pools[-1]

            transport.new_client = record
            with transport as client:
                slow = worker.submit(client.request, plain, "sendPhoto", {}, 5)
                self.assertTrue(entered.wait(5))
                for method in ("getUpdates", "sendMessage"):
                    for _ in range(6):  # More than either pool has.
                        with self.assertRaisesRegex(
                            telegram_api.RequestNotSent, "ConnectError"
                        ):
                            client.request(LOCAL_API, method, {}, 3)
                    result = client.request(plain, method, {}, 3)
                    self.assertEqual(result["result"], 11)
                # A request that already runs keeps its connection, even at shutdown.
                self.assertFalse(slow.done())
                threading.Timer(0.1, release.set).start()
            self.assertEqual(slow.result(5)["result"], 11)
        self.assertEqual(len(pools), 14)  # Two at the start and one per failure.
        self.assertTrue(all(pool._client.is_closed for pool in pools))
        self.assertEqual(client.busy, {})

    def test_a_request_with_unknown_delivery_is_not_repeated(self):
        for error in (
            httpx.ReadError,
            httpx.ReadTimeout,
            httpx.WriteError,
            ssl.SSLError,
        ):
            with self.subTest(error=error.__name__):
                requests = []

                def receive(request):
                    requests.append(request)
                    raise error("maybe sent")

                with transport(receive) as client:
                    pool = client.api
                    with self.assertRaises(TransportError):
                        client.request(API, "sendMessage", {"text": "x"}, 3)
                    self.assertIs(client.api, pool)
                self.assertEqual(len(requests), 1)

    @contextmanager
    def socks_proxy(self):
        """Offer a SOCKS proxy in the environment. Its mode decides how it behaves."""
        mode, seen = ["works"], []

        def proxy(connection):
            seen.append(connection.recv(100)[:1])
            if mode[0] == "closes":
                return
            if mode[0] == "partial":
                connection.sendall(b"\x05")
                return
            if mode[0] == "silent":
                connection.recv(1)
                return
            connection.sendall(b"\x05\x00")
            connection.recv(300)
            if mode[0] == "refuses":
                connection.sendall(b"\x05\x05\x00\x01" + bytes(6))
                return
            if mode[0] == "silent later":
                connection.recv(1)
                return
            connection.sendall(b"\x05\x00\x00\x01" + bytes(6))
            with connection.makefile("rb") as stream:
                seen.append(stream.readline().split(b"/")[2].split()[0])
                length = 0
                while (line := stream.readline().strip()) != b"":
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1])
                stream.read(length)
            if mode[0] == "loses the answer":
                return
            if mode[0] == "slow":
                time.sleep(0.6)
            connection.sendall(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                b'Content-Length: 26\r\n\r\n{"ok": true, "result": 11}'
            )

        clean = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        with self.tcp_server(proxy) as port:
            clean["ALL_PROXY"] = f"socks5://127.0.0.1:{port}"
            with (
                patch.dict(os.environ, clean, clear=True),
                patch("telegram_ptb.CONNECT_TIMEOUT", 0.3),
            ):
                yield mode, seen

    def test_polling_and_messages_recover_after_failed_socks_handshakes(self):
        url = "http://telegram.test/botTEST"
        for failure in ("closes", "partial", "refuses", "silent", "silent later"):
            for method in ("getUpdates", "sendMessage"):
                with (
                    self.subTest(failure=failure, method=method),
                    self.socks_proxy() as (mode, seen),
                    PtbTransport() as client,
                ):
                    mode[0] = failure
                    for _ in range(2):
                        with self.assertRaises(telegram_api.RequestNotSent):
                            client.request(url, method, {}, 5)
                    self.assertEqual(seen, [b"\x05"] * 2)
                    mode[0] = "works"
                    result = client.request(url, method, {}, 5)
                    self.assertEqual(result["result"], 11)
                    self.assertEqual(seen[2:], [b"\x05", method.encode()])

    def test_shutdown_does_not_wait_for_a_silent_socks_proxy(self):
        with self.socks_proxy() as (mode, seen), ThreadPoolExecutor(1) as worker:
            mode[0] = "silent"
            with PtbTransport() as client:
                future = worker.submit(client.request, LOCAL_API, "getUpdates", {}, 35)
                deadline = time.monotonic() + 5
                while not seen and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(seen)
                start = time.monotonic()
            self.assertLess(time.monotonic() - start, 3)
            self.assertIsInstance(future.exception(5), telegram_api.RequestNotSent)

    def test_requests_that_reached_telegram_through_socks_are_not_repeated(self):
        with self.socks_proxy() as (mode, seen), PtbTransport() as client:
            url, pool = "http://telegram.test/botTEST", client.api
            mode[0] = "loses the answer"
            with self.assertRaises(TransportError):
                client.request(url, "sendMessage", {}, 5)
            # The limit is only for the handshake, not for a slow answer.
            mode[0] = "slow"
            result = client.request(url, "sendDocument", {}, 5)
            self.assertEqual(result["result"], 11)
            self.assertIs(client.api, pool)
        self.assertEqual(seen, [b"\x05", b"sendMessage", b"\x05", b"sendDocument"])

    def test_a_failed_renewal_keeps_the_first_error_and_leaves_nothing_open(self):
        def refuse(request):
            raise httpx.ConnectError("no route")

        with transport(refuse) as client:
            pool, new_client, created = client.api, client.new_client, []

            def record(size, options):
                created.append(new_client(size, options))
                return created[-1]

            client.new_client = record
            with (
                patch.object(
                    type(pool), "initialize", AsyncMock(side_effect=RuntimeError)
                ),
                self.assertRaisesRegex(telegram_api.RequestNotSent, "ConnectError"),
                self.assertLogs(level="WARNING"),
            ):
                client.request(API, "sendMessage", {}, 3)
            self.assertIs(client.api, pool)
            self.assertTrue(created[0]._client.is_closed)

    def test_slow_requests_do_not_hold_up_another_message(self):
        entered, release = threading.Semaphore(0), threading.Event()
        self.addCleanup(release.set)

        def server(connection):
            with connection.makefile("rb") as stream:
                line = stream.readline()
                while stream.readline().strip():
                    pass
            if b"/slow" in line:
                entered.release()
                release.wait(5)
            connection.sendall(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                b'Content-Length: 26\r\n\r\n{"ok": true, "result": 11}'
            )

        direct = {"trust_env": False}
        with (
            self.tcp_server(server) as port,
            PtbTransport(api_options=direct, poll_options=direct) as client,
            ThreadPoolExecutor(8) as worker,
        ):
            url = f"http://127.0.0.1:{port}/botTEST"
            slow = [
                worker.submit(client.request, url, "slow", None, 5) for _ in range(8)
            ]
            for _ in slow:
                self.assertTrue(entered.acquire(timeout=5))
            result = client.request(url, "getChat", None, 5)
            self.assertEqual(result["result"], 11)
            release.set()
            self.assertTrue(all(item.result(5) for item in slow))

    @unittest.skipUnless(shutil.which("openssl"), "Needs openssl for a certificate")
    def test_uploads_are_retried_after_a_failed_proxy_tunnel(self):
        folder = Path(self.enter(tempfile.TemporaryDirectory()))
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
            + ["-subj", "/CN=telegram.test"]
            + ["-keyout", folder / "key.pem", "-out", folder / "cert.pem"],
            check=True,
            capture_output=True,
        )
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(folder / "cert.pem", folder / "key.pem")
        mode, tunnels, uploads = [None], [], []

        def proxy(connection):
            with connection.makefile("rb", buffering=0) as stream:
                while stream.readline().strip():
                    pass
            tunnels.append(mode[0])
            failure = mode[0] if len(tunnels) == 1 else None
            if failure in (b"502 Bad Gateway", b"407 Login"):
                connection.sendall(
                    b"HTTP/1.1 " + failure + b"\r\nContent-Length: 0\r\n\r\n"
                )
            if failure == "silent":
                connection.recv(1)
            if failure not in (None, "loses the answer"):
                return
            connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            with tls.wrap_socket(connection, server_side=True) as secure:
                with secure.makefile("rb") as stream:
                    length = 0
                    while (line := stream.readline().strip()) != b"":
                        if line.lower().startswith(b"content-length:"):
                            length = int(line.split(b":")[1])
                    uploads.append(stream.read(length))
                if failure is None:
                    secure.sendall(
                        b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                        b'Content-Length: 26\r\n\r\n{"ok": true, "result": 11}'
                    )

        with self.tcp_server(proxy) as port:
            options = {
                "trust_env": False,
                "proxy": f"http://127.0.0.1:{port}",
                "verify": False,
            }
            for failure in (
                b"502 Bad Gateway",
                b"407 Login",
                "closes",
                "silent",
                "loses the answer",
            ):
                with self.subTest(failure=failure):
                    mode[0] = failure
                    tunnels.clear()
                    uploads.clear()
                    client = PtbTransport(api_options=options, poll_options=options)
                    exchange = client.exchange
                    client.exchange = lambda *args: exchange(*args[:-1], 0.5)
                    lost = failure == "loses the answer"
                    with (
                        patch("telegram_ptb.PtbTransport", return_value=client),
                        telegram_api.telegram_transport(),
                        patch.object(telegram_api.time, "sleep"),
                        self.assertRaises(TransportError) if lost else nullcontext(),
                    ):
                        telegram_api.upload(
                            LOCAL_API, "sendPhoto", {}, "photo", "a", b"JPEG"
                        )
                    self.assertEqual(len(tunnels), 1 if lost else 2)
                    self.assertEqual(len(uploads), 1)

    def test_a_lost_answer_on_a_reused_connection_is_not_repeated(self):
        requests = []

        def server(connection):
            with connection.makefile("rb") as stream:
                for _ in range(2):
                    requests.append(stream.readline())
                    while stream.readline().strip():
                        pass
                    if len(requests) == 1:
                        connection.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Length: 26\r\n\r\n"
                            b'{"ok": true, "result": 11}'
                        )

        direct = {"trust_env": False}
        with (
            self.tcp_server(server) as port,
            PtbTransport(api_options=direct, poll_options=direct) as client,
        ):
            url = f"http://127.0.0.1:{port}/botTEST"
            client.request(url, "getChat", None, 5)
            with self.assertRaises(TransportError):
                client.request(url, "getChat", None, 5)
        self.assertEqual(len(requests), 2)

    def test_a_silent_socks_proxy_respects_a_short_limit(self):
        with self.socks_proxy() as (mode, seen), PtbTransport() as client:
            mode[0] = "silent"
            with patch("telegram_ptb.CONNECT_TIMEOUT", 30):
                start = time.monotonic()
                with self.assertRaises(telegram_api.RequestNotSent):
                    client.request(LOCAL_API, "answerCallbackQuery", {}, 0.3)
                self.assertLess(time.monotonic() - start, 3)
            self.assertEqual(seen, [b"\x05"])

    def test_proxy_passwords_stay_out_of_debug_logs(self):
        with (
            self.socks_proxy() as (mode, seen),
            self.assertLogs(level="DEBUG") as logs,
        ):
            mode[0] = "closes"  # The login is logged as the handshake starts.
            address = os.environ["ALL_PROXY"].replace("//", "//user:secret@")
            os.environ["ALL_PROXY"] = address
            logging.getLogger("telecomfy-test").debug("ready")
            with (
                PtbTransport() as client,
                self.assertRaises(telegram_api.RequestNotSent),
            ):
                client.request(LOCAL_API, "getChat", {}, 5)
        self.assertTrue(seen)
        self.assertNotIn("secret", "".join(logs.output))

    def test_each_transport_hides_secrets_until_it_ends(self):
        loggers = [logging.getLogger(n) for n in ("httpx", "httpcore.socks")]
        before = [list(logger.filters) for logger in loggers]
        records = [
            logging.makeLogRecord({"name": "httpx", "msg": f"POST {API}/getMe"}),
            logging.makeLogRecord({"name": "httpcore.socks", "msg": "secret"}),
        ]
        with transport(lambda _: response(True)):
            with transport(lambda _: response(True)):
                pass
            for logger, record in zip(loggers, records):
                self.assertFalse(logger.filter(record))
        self.assertEqual([logger.filters for logger in loggers], before)

    def test_a_status_counts_as_an_answer_even_if_the_rest_is_lost(self):
        """Each fault happens once. Later requests succeed."""
        fault, requests = [None], []

        def server(connection):
            with connection.makefile("rb") as stream:
                line, length = stream.readline(), 0
                while (header := stream.readline().strip()) != b"":
                    if header.lower().startswith(b"content-length:"):
                        length = int(header.split(b":")[1])
                stream.read(length)
            requests.append(line)
            connection.sendall(
                fault[0]
                if len(requests) == 1
                else b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                b'Content-Length: 26\r\n\r\n{"ok": true, "result": 11}'
            )

        def cut(code):
            return b"HTTP/1.1 %d x\r\nContent-Length: 90\r\n\r\n{" % code

        direct = {"trust_env": False}
        with self.tcp_server(server) as port:
            url = f"http://127.0.0.1:{port}/botTEST"
            for answer, code, uncertain in (
                (cut(401), 401, False),
                (cut(403), 403, False),
                (cut(409), 409, False),
                (cut(429), 429, False),
                (cut(502), 502, True),
                (cut(200), None, True),
                (b"HTTP/1.1 429 x\r\nContent-", None, True),
                (b"", None, True),
            ):
                for upload in (False, True):
                    with self.subTest(answer=answer, upload=upload):
                        fault[0] = answer
                        requests.clear()
                        client = PtbTransport(api_options=direct, poll_options=direct)
                        repeated = upload and code == 429
                        expected = (
                            nullcontext() if repeated else self.assertRaises(OSError)
                        )
                        with (
                            patch("telegram_ptb.PtbTransport", return_value=client),
                            telegram_api.telegram_transport(),
                            patch.object(telegram_api.time, "sleep") as sleep,
                            expected as raised,
                        ):
                            if upload:
                                telegram_api.upload(
                                    url, "sendPhoto", {}, "photo", "a", b"JPEG"
                                )
                            else:
                                telegram_api.request(url, "sendMessage", {}, 5)
                        self.assertEqual(len(requests), 2 if repeated else 1)
                        if repeated:
                            sleep.assert_called_once_with(30)
                            continue
                        sleep.assert_not_called()
                        error = raised.exception
                        self.assertEqual(getattr(error, "code", None), code)
                        self.assertIs(telegram_api.delivery_uncertain(error), uncertain)

    def test_uncertain_topic_return_is_not_sent_again(self):
        for failure in ("502", "disconnect", "tls", "429"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                visits = []

                def receive(request):
                    method = request.url.path.rsplit("/", 1)[-1]
                    visits.append(method)
                    if method == "editMessageText":
                        return httpx.Response(
                            400, json={"description": "message to edit not found"}
                        )
                    if failure == "502":
                        return httpx.Response(502)
                    if failure == "429":
                        return httpx.Response(
                            429, json={"parameters": {"retry_after": 9}}
                        )
                    if failure == "tls":
                        raise ssl.SSLError("bad record")
                    raise httpx.ReadTimeout("maybe sent")

                with (
                    patch("telegram_ptb.PtbTransport", return_value=transport(receive)),
                    telegram_api.telegram_transport(),
                    patch("topic_sessions.time.time", return_value=100),
                ):
                    scope = TopicSessions(
                        API,
                        -1000000000042,
                        Path(tmp) / "sessions.json",
                        telegram_api.request,
                        lambda key: key,
                    )
                    session = TopicSession(40, 41, 5, None, state="returning", panel=8)
                    scope.tick_session(session, 100)
                    scope.tick_session(session, 101)
                self.assertEqual(visits, ["editMessageText", "sendMessage"])
                if failure == "429":
                    self.assertEqual(session.return_retry, 109)
                else:
                    self.assertEqual(session.state, "closing")

    def test_a_topic_return_that_was_not_sent_is_sent_later(self):
        links = []

        def receive(request):
            if request.url.path.endswith("/editMessageText"):
                return httpx.Response(
                    400, json={"description": "message to edit not found"}
                )
            links.append(request)
            if len(links) == 1:
                raise httpx.ConnectError("offline")
            return response({"message_id": 9})

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("telegram_ptb.PtbTransport", return_value=transport(receive)),
            telegram_api.telegram_transport(),
            patch("topic_sessions.time.time", return_value=100),
        ):
            scope = TopicSessions(
                API,
                -1000000000042,
                Path(tmp) / "sessions.json",
                telegram_api.request,
                lambda key: key,
            )
            session = TopicSession(40, 41, 5, None, state="returning", panel=8)
            scope.tick_session(session, 100)
            self.assertEqual((session.state, len(links)), ("returning", 1))
            self.assertGreater(session.return_retry, 100)
            scope.tick_session(session, session.return_retry)
            self.assertEqual((session.state, len(links)), ("closing", 2))

    def test_main_poll_ack_and_shutdown_use_the_same_transport(self):
        trace = []
        stop = None

        def register(_signal, handler):
            nonlocal stop
            stop = handler

        def dispatch(update, *_args):
            trace.append(("dispatch", update["update_id"]))
            stop()

        def api(request):
            if request.url.path.endswith("/getMe"):
                return response({"username": "test_bot", "id": 42})
            if request.url.path.endswith("/getWebhookInfo"):
                return response({"url": ""})
            self.assertTrue(
                request.url.path.endswith(("setMyCommands", "deleteMyCommands"))
            )
            return response(True)

        def poll(request):
            fields = form(request)
            trace.append(("poll", fields))
            if len(trace) == 1:
                return httpx.Response(429, json={"parameters": {"retry_after": 11}})
            if fields["offset"] == ["0"]:
                return response([{"update_id": 78}])
            return response([])

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "TEST"},
            ),
            patch.object(bot, "ROOMS_FILE", Path(tmp) / "rooms.json"),
            patch.object(bot, "DIRECTORY", Path(tmp)),
            patch.object(bot, "comfy_configured", return_value=False),
            patch.object(bot, "handle_update", side_effect=dispatch),
            patch.object(bot.signal, "signal", register),
            patch("telegram_ptb.PtbTransport", return_value=transport(api, poll)),
            patch.object(bot.time, "sleep") as sleep,
            self.assertLogs(level="INFO") as logs,
        ):
            bot.main()
        sleep.assert_called_once_with(11)
        self.assertIsNone(telegram_api._active_transport)
        self.assertFalse(any("botTEST" in msg for msg in logs.output))
        self.assertEqual(
            trace,
            [
                (
                    "poll",
                    {
                        "offset": ["0"],
                        "timeout": ["25"],
                        "allowed_updates": ['["message", "callback_query"]'],
                    },
                ),
                (
                    "poll",
                    {
                        "offset": ["0"],
                        "timeout": ["25"],
                        "allowed_updates": ['["message", "callback_query"]'],
                    },
                ),
                ("dispatch", 78),
                ("poll", {"offset": ["79"], "timeout": ["0"], "limit": ["1"]}),
            ],
        )

    def test_shutdown_drains_both_file_callbacks_before_acknowledging(self):
        for route in ("original", "negative"):
            for gate in ("preparation", "rate limit", "connect", "502", "disconnect"):
                with self.subTest(route=route, gate=gate):
                    self.check_file_shutdown(route, gate)

    def check_file_shutdown(self, route, gate):
        blocked, draining, release, ack = (threading.Event() for _ in range(4))
        original_dispatch = bot.handle_update
        uploads = []
        stop = None
        callback = (
            "original:shown.png"
            if route == "original"
            else f"t:{-42:x}:{40:x}:negative:show"
        )

        class Executor(ThreadPoolExecutor):
            def shutdown(self, wait=True, *, cancel_futures=False):
                if self.is_transfer:
                    draining.set()
                super().shutdown(wait=wait, cancel_futures=cancel_futures)

            def __init__(self, *args, **kwargs):
                self.is_transfer = kwargs.get("thread_name_prefix") == "telegram-file"
                super().__init__(*args, **kwargs)

        def register(_signum, handler):
            nonlocal stop
            stop = handler

        def pause():
            blocked.set()
            if not release.wait(5):
                raise AssertionError("File worker was not released")

        def dispatch(*args):
            result = original_dispatch(*args)
            self.assertTrue(blocked.wait(5), "File callback did not reach the gate")
            stop()
            return result

        handler_name = (
            "reply_original" if route == "original" else "send_topic_negative_file"
        )
        original_send = getattr(bot.Bot, handler_name)

        def prepare(group, *args):
            if gate not in ("rate limit", "connect"):
                pause()
            return original_send(group, *args)

        def backoff(seconds):
            self.assertEqual(seconds, 9 if gate == "rate limit" else 5)
            pause()

        def api(request):
            method = request.url.path.rsplit("/", 1)[-1]
            if method == "getMe":
                return response({"username": "test_bot", "id": 42})
            if method == "getWebhookInfo":
                return response({"url": ""})
            if method == "sendDocument":
                uploads.append(request.content)
                if gate == "rate limit" and len(uploads) == 1:
                    return httpx.Response(429, json={"parameters": {"retry_after": 9}})
                if gate == "connect" and len(uploads) == 1:
                    raise httpx.ConnectError("Connection refused")
                if gate == "502":
                    return httpx.Response(502)
                if gate == "disconnect":
                    raise httpx.ReadError("Connection interrupted after sending")
                return response({"message_id": 11})
            return response(True)

        def poll(request):
            offset = form(request)["offset"]
            if offset == ["0"]:
                return response(
                    [
                        {
                            "update_id": 8,
                            "callback_query": {
                                "id": "call",
                                "from": {"id": 7},
                                "data": callback,
                                "message": {
                                    "chat": {
                                        "id": -42,
                                        "type": "supergroup",
                                        "is_forum": True,
                                    },
                                    "message_id": 9,
                                    "message_thread_id": 40,
                                    "reply_markup": {
                                        "inline_keyboard": [
                                            [{"callback_data": callback}]
                                        ]
                                    },
                                },
                            },
                        }
                    ]
                )
            self.assertEqual(offset, ["9"])
            self.assertEqual(
                len(uploads), 2 if gate in ("rate limit", "connect") else 1
            )
            ack.set()
            return response([])

        client = transport(api, poll)

        def verify_drain():
            try:
                self.assertTrue(draining.wait(5))
                self.assertFalse(ack.is_set())
                self.assertTrue(client.loop.is_running())
            finally:
                release.set()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "rooms.-42.json").write_text(
                json.dumps({"initialized": True, "default_negative": "甲" * 4100}),
                encoding="utf-8",
            )
            Image.new("RGB", (2, 2)).save(root / "shown.png")
            with (
                ThreadPoolExecutor(1) as coordinator,
                patch.dict(
                    os.environ,
                    {"TELEGRAM_BOT_TOKEN": "TEST"},
                ),
                patch.object(bot, "ROOMS_FILE", root / "rooms.json"),
                patch.object(bot, "DIRECTORY", root),
                patch.object(bot, "OUTPUT", root),
                patch.object(bot, "ThreadPoolExecutor", Executor),
                patch.object(bot.Bot, handler_name, prepare),
                patch.object(bot, "comfy_configured", return_value=False),
                patch.object(bot, "handle_update", side_effect=dispatch),
                patch.object(bot.signal, "signal", register),
                patch("telegram_ptb.PtbTransport", return_value=client),
                patch.object(bot.time, "sleep", side_effect=backoff) as sleep,
                self.assertLogs(level="INFO"),
            ):
                checked = coordinator.submit(verify_drain)
                bot.main()
                checked.result(5)
            self.assertTrue(ack.is_set())
            self.assertTrue(client.loop.is_closed())
            self.assertEqual(sleep.call_count, int(gate in ("rate limit", "connect")))

    def test_shutdown_waits_for_a_running_command_update(self):
        started, trace, stop = threading.Event(), [], None

        def register(_signal, handler):
            nonlocal stop
            stop = handler

        def dispatch(*_):
            self.assertTrue(started.wait(5))
            stop()

        async def api(request):
            if request.url.path.endswith("/getMe"):
                return response({"username": "test_bot", "id": 42})
            if request.url.path.endswith("/getWebhookInfo"):
                return response({"url": ""})
            started.set()
            await asyncio.sleep(0.2)
            trace.append("command")
            return response(True)

        def poll(request):
            if form(request)["offset"] == ["0"]:
                return response([{"update_id": 78}])
            trace.append("offset")
            return response([])

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "TEST"}),
            patch.object(bot, "ROOMS_FILE", Path(tmp) / "rooms.json"),
            patch.object(bot, "DIRECTORY", Path(tmp)),
            patch.object(bot, "comfy_configured", return_value=False),
            patch.object(bot, "handle_update", side_effect=dispatch),
            patch.object(bot.signal, "signal", register),
            patch("telegram_ptb.PtbTransport", return_value=transport(api, poll)),
            self.assertLogs(level="INFO"),
        ):
            bot.main()
        self.assertEqual(trace, ["command", "offset"])

    def test_a_restart_preserves_unhandled_updates(self):
        for stop_during_poll in (False, True):
            with self.subTest(stop_during_poll=stop_during_poll):
                self.check_batch_restart(stop_during_poll)

    def test_a_removed_transport_setting_is_ignored_and_reported(self):
        for value in ("urllib", "ptb", "other", ""):
            with self.subTest(value=value):
                logs = self.check_batch_restart(
                    False, {"TELECOMFY_TELEGRAM_TRANSPORT": value}
                )
                [line] = [x for x in logs if "TELECOMFY_TELEGRAM_TRANSPORT" in x]
                self.assertIn("You can delete them", line)

    def check_batch_restart(self, stop_during_poll, old_settings=None):
        pending = [8, 10, 14]
        delivered, polls = [], []
        phase = "before"
        stop = None

        def register(_signal, handler):
            nonlocal stop
            stop = handler

        def dispatch(update, *_args):
            update_id = update["update_id"]
            if (phase == "before" and update_id == 10) or update_id == 14:
                stop()
            delivered.append((phase, update_id))

        def server(path, fields):
            if path.endswith("/getMe"):
                return {"id": 42, "username": "test_bot"}
            if path.endswith("/getWebhookInfo"):
                return {"url": ""}
            if path.endswith("/getUpdates"):
                offset = fields["offset"]
                polls.append((phase, offset, fields["timeout"]))
                pending[:] = [update_id for update_id in pending if update_id >= offset]
                updates = pending[: fields.get("limit")]
                if phase == "before" and stop_during_poll:
                    stop()
                if fields["timeout"] == 0:
                    expected = 11 if phase == "before" else 15
                    self.assertEqual(offset, expected)
                    self.assertEqual(
                        delivered[-1], (phase, 10 if phase == "before" else 14)
                    )
                return [{"update_id": update_id} for update_id in updates]
            return True

        def network(request):
            fields = {
                key: int(value[0])
                for key, value in form(request).items()
                if key in ("offset", "timeout", "limit")
            }
            return response(server(request.url.path, fields))

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(bot, "ROOMS_FILE", Path(tmp) / "rooms.json"),
            patch.object(bot, "DIRECTORY", Path(tmp)),
            patch.object(bot, "comfy_configured", return_value=False),
            patch.object(bot, "handle_update", side_effect=dispatch),
            patch.object(bot.signal, "signal", register),
            self.assertLogs(level="INFO") as logs,
        ):
            for phase in ("before", "after"):
                with (
                    patch.dict(
                        os.environ,
                        {
                            **{
                                key: value
                                for key, value in os.environ.items()
                                if key != "TELECOMFY_TELEGRAM_TRANSPORT"
                            },
                            "TELEGRAM_BOT_TOKEN": "TEST",
                            **(old_settings or {} if phase == "before" else {}),
                        },
                        clear=True,
                    ),
                    patch(
                        "telegram_ptb.PtbTransport",
                        return_value=transport(network, network),
                    ),
                ):
                    bot.main()

        self.assertFalse(pending)
        expected_polls = [("before", 0, 25)]
        if stop_during_poll:
            expected_delivered = [("after", update_id) for update_id in (8, 10, 14)]
        else:
            expected_polls.append(("before", 11, 0))
            expected_delivered = [("before", 8), ("before", 10), ("after", 14)]
        self.assertEqual(polls, [*expected_polls, ("after", 0, 25), ("after", 15, 0)])
        self.assertEqual(delivered, expected_delivered)
        return logs.output

    def test_rate_limit_in_group_a_does_not_block_group_b_command_or_button(self):
        chat_a, chat_b, topic = -42, -43, 40
        panel = None
        stop = None
        calls = []

        def message(chat, message_id):
            return {
                "chat": {"id": chat, "type": "supergroup", "is_forum": True},
                "message_id": message_id,
                "message_thread_id": topic,
                "from": {"id": 7},
            }

        def register(_signal, handler):
            nonlocal stop
            stop = handler

        def bot_api(request):
            nonlocal panel
            method = request.url.path.rsplit("/", 1)[-1]
            fields = form(request)
            if method == "getMe":
                return response({"id": 42, "username": "test_bot"})
            if method == "getWebhookInfo":
                return response({"url": ""})
            if method == "getChatMember":
                return response({"status": "member"})
            if method == "sendMessage":
                chat = int(fields["chat_id"][0])
                self.assertEqual(fields["message_thread_id"], [str(topic)])
                calls.append(("send", chat))
                if chat == chat_a:
                    return httpx.Response(429, json={"parameters": {"retry_after": 60}})
                self.assertEqual(chat, chat_b)
                self.assertEqual(
                    json.loads(fields["reply_parameters"][0]), {"message_id": 21}
                )
                panel = json.loads(fields["reply_markup"][0])
                return response({"message_id": 22})
            if method == "answerCallbackQuery":
                self.assertEqual(fields["callback_query_id"], ["b-menu"])
                calls.append(("answer", chat_b))
            if method == "editMessageText":
                self.assertEqual(fields["chat_id"], [str(chat_b)])
                self.assertEqual(fields["message_id"], ["22"])
                calls.append(("edit", chat_b))
                stop()
            return response(True)

        def poll(request):
            fields = form(request)
            if fields["offset"] == ["0"]:
                return response(
                    [
                        {
                            "update_id": 8,
                            "message": {
                                **message(chat_a, 20),
                                "text": "/topic_settings",
                            },
                        },
                        {
                            "update_id": 9,
                            "message": {
                                **message(chat_b, 21),
                                "text": "/topic_settings",
                            },
                        },
                    ]
                )
            if fields["offset"] == ["10"]:
                callback = next(
                    entry["callback_data"]
                    for row in panel["inline_keyboard"]
                    for entry in row
                    if entry.get("callback_data", "").endswith(":menu:negative")
                )
                return response(
                    [
                        {
                            "update_id": 10,
                            "callback_query": {
                                "id": "b-menu",
                                "from": {"id": 7},
                                "data": callback,
                                "message": {
                                    **message(chat_b, 22),
                                    "reply_markup": panel,
                                },
                            },
                        }
                    ]
                )
            self.assertEqual(fields["offset"], ["11"])
            return response([])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for chat in (chat_a, chat_b):
                (root / f"rooms.{chat}.json").write_text(
                    '{"initialized": true}', encoding="utf-8"
                )
            with (
                patch.dict(
                    os.environ,
                    {"TELEGRAM_BOT_TOKEN": "TEST"},
                ),
                patch.object(bot, "ROOMS_FILE", root / "rooms.json"),
                patch.object(bot, "DIRECTORY", root),
                patch.object(
                    bot,
                    "WORKFLOW",
                    Path(bot.__file__).with_name("examples")
                    / "text-to-image-hires.json",
                ),
                patch.object(bot, "comfy_configured", return_value=False),
                patch.object(bot.signal, "signal", register),
                patch(
                    "telegram_ptb.PtbTransport", return_value=transport(bot_api, poll)
                ),
                self.assertLogs(level="INFO"),
            ):
                bot.main()
        self.assertEqual(
            calls,
            [
                ("send", chat_a),
                ("send", chat_b),
                ("answer", chat_b),
                ("edit", chat_b),
            ],
        )

    def test_command_menu_retry_is_scoped_to_the_rate_limited_chat(self):
        scopes = []

        def receive(request):
            self.assertTrue(request.url.path.endswith("/setMyCommands"))
            fields = form(request)
            scope = json.loads(fields["scope"][0])
            scopes.append(scope["chat_id"])
            if scope["chat_id"] == -42:
                return httpx.Response(429, json={"parameters": {"retry_after": 60}})
            self.assertEqual(
                [item["command"] for item in json.loads(fields["commands"][0])],
                ["start", "topic_settings", "help"],
            )
            return response(True)

        updates = SimpleQueue()
        bot.queue_commands(updates, chat_id=-42)
        bot.queue_commands(updates, chat_id=-43)
        updates.put(None)
        with (
            patch("telegram_ptb.PtbTransport", return_value=transport(receive)),
            telegram_api.telegram_transport(),
            self.assertLogs(level="WARNING"),
        ):
            bot.run_command_updates(API, updates, threading.Event())
        self.assertEqual(scopes, [-42, -43])
