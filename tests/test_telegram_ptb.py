import asyncio
import json
import logging
import os
import signal
import socket
import ssl
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch

import httpx

from tests.bot_files import bot_files
from tests.fake_telegram import form, response, transport
from app import main as bot
from app.chat import access_animation, commands
from app.comfy import state
from app.messaging import telegram_api
from app.messaging.errors import RequestNotSent
from app.messaging.telegram_ptb import PtbTransport, TransportError
from app.network_wait import interrupt
from app.paths import ASSETS

API = "https://api.telegram.org/botTEST"
# For tests with real connections, which must never reach Telegram.
LOCAL_API = "https://telegram.test/botTEST"


class PtbTransportTest(unittest.TestCase):
    def test_background_media_deadline_and_shutdown(self):
        fields = {"media": {"type": "animation", "media": "attach://clip"}}
        for file_id in ("saved-id", None):
            with self.subTest(file_id=file_id):
                fields["media"]["media"] = file_id or "attach://clip"
                entered, cancelled = threading.Event(), threading.Event()

                async def receive(request):
                    if file_id:
                        self.assertEqual(request.extensions["timeout"]["read"], 10)
                        self.assertEqual(
                            json.loads(form(request)["media"][0]), fields["media"]
                        )
                    else:
                        self.assertIn(b'filename="character.gif"', request.content)
                        self.assertIn(b"GIF89a", request.content)
                    entered.set()
                    try:
                        await asyncio.sleep(1)
                        return response({"animation": {"file_id": "late"}})
                    except asyncio.CancelledError:
                        cancelled.set()
                        raise

                with (
                    transport(receive) as client,
                    patch.object(telegram_api, "_active_transport", client),
                    patch.object(access_animation, "gif", return_value=b"GIF89a"),
                ):
                    if file_id is None:
                        with patch.object(access_animation, "LIMIT", 0.05):
                            self.assertEqual(
                                access_animation.edit(
                                    API, fields, ("cat-1", "ask1"), file_id
                                ),
                                (None, None),
                            )
                        self.assertTrue(entered.is_set())
                        self.assertTrue(cancelled.is_set())
                        entered.clear()
                        cancelled.clear()
                    worker = threading.Thread(
                        target=access_animation.edit,
                        args=(API, fields, ("cat-1", "ask1"), file_id),
                        daemon=True,
                    )
                    worker.start()
                    self.assertTrue(entered.wait(2))
                worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertTrue(cancelled.is_set())

    def test_interruptible_wait_receives_completion_without_waiting_for_timeout(self):
        future = Future()
        result = object()
        client = PtbTransport()

        def wait_for_network(receive, *, timeout):
            self.assertEqual(timeout, 0.5)
            future.set_result(result)
            return receive(timeout=0)

        context = interrupt.set(wait_for_network)
        self.addCleanup(interrupt.reset, context)
        with patch.object(client, "submit", return_value=future):
            self.assertIs(client.run(lambda: None), result)

    def test_download_uses_the_file_path_returned_by_telegram(self):
        def receive(request):
            if request.url.path.endswith("/getFile"):
                self.assertEqual(form(request), {"file_id": ["opaque"]})
                return response({"file_path": "photos/photo.png"})
            self.assertEqual(request.url.path, "/file/botTEST/photos/photo.png")
            return httpx.Response(200, content=b"image")

        with (
            transport(receive) as client,
            patch.object(telegram_api, "_active_transport", client),
        ):
            self.assertEqual(telegram_api.download(API, "opaque"), b"image")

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
                    patch(
                        "app.messaging.telegram_ptb.PtbTransport",
                        return_value=transport(receive),
                    ),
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
            patch(
                "app.messaging.telegram_ptb.PtbTransport",
                return_value=transport(receive),
            ),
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
                patch("app.messaging.telegram_ptb.CONNECT_TIMEOUT", 0.3),
            ):
                yield mode, seen

    def test_proxy_passwords_stay_out_of_debug_logs(self):
        with (
            self.socks_proxy() as (mode, seen),
            self.assertLogs(level="DEBUG") as logs,
        ):
            mode[0] = "closes"  # The login is logged as the handshake starts.
            address = os.environ["ALL_PROXY"].replace("//", "//user:secret@")
            os.environ["ALL_PROXY"] = address
            logging.getLogger("telechant-test").debug("ready")
            with (
                PtbTransport() as client,
                self.assertRaises(RequestNotSent),
            ):
                client.request(LOCAL_API, "getChat", {}, 5)
        self.assertTrue(seen)
        self.assertNotIn("secret", "".join(logs.output))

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
            if request.url.path.endswith("/setMySettings"):
                self.assertEqual(form(request), {"can_join_groups": ["false"]})
                return response(True)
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
            patch.object(state, "ROOMS_FILE", Path(tmp) / "rooms.json"),
            bot_files(Path(tmp)),
            patch.object(bot, "comfy_configured", return_value=False),
            patch.object(bot, "handle_update", side_effect=dispatch),
            patch.object(signal, "signal", register),
            patch(
                "app.messaging.telegram_ptb.PtbTransport",
                return_value=transport(api, poll),
            ),
            patch.object(time, "sleep") as sleep,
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
                        "allowed_updates": [
                            '["message", "callback_query", "my_chat_member", "chat_join_request"]'
                        ],
                    },
                ),
                (
                    "poll",
                    {
                        "offset": ["0"],
                        "timeout": ["0"],
                        "allowed_updates": [
                            '["message", "callback_query", "my_chat_member", "chat_join_request"]'
                        ],
                    },
                ),
                ("dispatch", 78),
                ("poll", {"offset": ["79"], "timeout": ["0"], "limit": ["1"]}),
            ],
        )

    def test_a_restart_preserves_unhandled_updates(self):
        for stop_during_poll in (False, True):
            with self.subTest(stop_during_poll=stop_during_poll):
                self.check_batch_restart(stop_during_poll)

    def check_batch_restart(self, stop_during_poll):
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
            patch.object(state, "ROOMS_FILE", Path(tmp) / "rooms.json"),
            bot_files(Path(tmp)),
            patch.object(bot, "comfy_configured", return_value=False),
            patch.object(bot, "handle_update", side_effect=dispatch),
            patch.object(signal, "signal", register),
            self.assertLogs(level="INFO"),
        ):
            for phase in ("before", "after"):
                with (
                    patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "TEST"}),
                    patch(
                        "app.messaging.telegram_ptb.PtbTransport",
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
                patch.object(state, "ROOMS_FILE", root / "rooms.json"),
                bot_files(root),
                patch.object(
                    state,
                    "WORKFLOW",
                    ASSETS / "examples" / "text-to-image-hires.json",
                ),
                patch.object(bot, "comfy_configured", return_value=False),
                patch.object(signal, "signal", register),
                patch(
                    "app.messaging.telegram_ptb.PtbTransport",
                    return_value=transport(bot_api, poll),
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
        commands.queue_commands(updates, chat_id=-42)
        commands.queue_commands(updates, chat_id=-43)
        updates.put(None)
        with (
            patch(
                "app.messaging.telegram_ptb.PtbTransport",
                return_value=transport(receive),
            ),
            telegram_api.telegram_transport(),
            self.assertLogs(level="WARNING"),
        ):
            commands.run_command_updates(API, updates, threading.Event())
        self.assertEqual(scopes, [-42, -43])
