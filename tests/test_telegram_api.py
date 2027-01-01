import io
import json
import os
import signal
import tempfile
import unittest
from contextlib import ExitStack
from copy import deepcopy
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import httpx
from PIL import Image, PngImagePlugin

from tests.bot_files import bot_files
from tests.fake_telegram import form, response, transport
from app import main as bot
from app.chat import photos as chat_photos
from app.comfy import api as comfy_api
from app.comfy import state
from app.messaging import telegram_api

API = "https://telegram.test/botTEST"


class ButtonRowsTest(unittest.TestCase):
    def test_wide_rows_split_at_19_columns_and_preserve_buttons(self):
        short = telegram_api.button("Back", "back")
        fits = telegram_api.button("界" * 9, "fits")
        wide = telegram_api.button("a" * 16, "selected", selected=True)
        link = {"text": "Original", "url": "https://t.me/c/1/2"}
        keyboard = [[fits, short], [link, wide, short], [wide]]
        expected = deepcopy([[fits, short], [link], [wide], [short], [wide]])

        self.assertEqual(telegram_api.fit_button_rows(keyboard), expected)


class TelegramTransportTest(unittest.TestCase):
    def network(self, handler):
        """Connect the real transport to a handler and record its requests."""
        requests = []

        def receive(request):
            requests.append(request)
            return handler(request)

        client = transport(receive)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(client)
        stack.enter_context(patch.object(telegram_api, "_active_transport", client))
        return requests

    def test_original_multipart_retains_reply_scope_and_removes_png_metadata(self):
        message = {"chat": {"id": -101}, "message_id": 72, "message_thread_id": 42}
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("prompt", "private prompt")
        metadata.add_text("workflow", "private graph", zip=True)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "selected.png"
            Image.new("RGBA", (4, 6), (10, 25, 90, 127)).save(path, pnginfo=metadata)
            requests = self.network(lambda _: response({}))
            chat_photos.send_original(API, telegram_api.reply_target(message), path)

        [request] = requests
        self.assertEqual(str(request.url), API + "/sendDocument")
        self.assertEqual(request.extensions["timeout"]["read"], 300)
        mime = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: "
            + request.headers["Content-Type"].encode()
            + b"\r\n\r\n"
            + request.content
        )
        parts = {
            part.get_param("name", header="content-disposition"): part
            for part in mime.iter_parts()
        }
        self.assertEqual(json.loads(parts["chat_id"].get_payload()), -101)
        self.assertEqual(json.loads(parts["message_thread_id"].get_payload()), 42)
        self.assertEqual(
            json.loads(parts["reply_parameters"].get_payload()), {"message_id": 72}
        )
        self.assertEqual(parts["document"].get_filename(), "selected.png")
        self.assertEqual(
            parts["document"].get_content_type(), "application/octet-stream"
        )
        with Image.open(
            io.BytesIO(parts["document"].get_payload(decode=True))
        ) as original:
            self.assertEqual(original.size, (4, 6))
            self.assertEqual(original.getpixel((0, 0)), (10, 25, 90, 127))
            self.assertNotIn("prompt", original.info)
            self.assertNotIn("workflow", original.info)

    def test_a_rejected_upload_is_left_to_the_caller(self):
        requests = self.network(
            lambda _: httpx.Response(400, json={"description": "Bad Request"})
        )
        with (
            patch.object(telegram_api.time, "sleep") as sleep,
            self.assertRaises(HTTPError) as raised,
        ):
            telegram_api.upload(
                API, "sendPhoto", {"chat_id": -101}, "photo", "photo.jpg", b"photo"
            )
        self.assertEqual(raised.exception.code, 400)
        self.assertFalse(telegram_api.delivery_uncertain(raised.exception))
        self.assertEqual(len(requests), 1)
        sleep.assert_not_called()

    def test_polling_acknowledges_offset_after_dispatch_and_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            stop = None
            trace = []
            errors = [StopIteration(), RecursionError(), comfy_api.ComfyError("x")]

            def register(_signum, handler):
                nonlocal stop
                stop = handler

            def api(request):
                method = request.url.path.rsplit("/", 1)[-1]
                if method == "getMe":
                    return response({"id": 42, "username": "test_bot"})
                if method == "getChat":
                    trace.append(("join", -101))
                    return response({"id": -101, "type": "group"})
                if method == "getChatMember":
                    return response({"status": "administrator"})
                if method == "sendMessage":
                    return response({"message_id": 100})
                return response({"url": ""} if method == "getWebhookInfo" else True)

            join = {
                "update_id": 77,
                "my_chat_member": {
                    "date": 1798840800,
                    "chat": {"id": -101, "type": "group"},
                    "from": {"id": 7, "is_bot": False},
                    "old_chat_member": {
                        "status": "left",
                        "user": {"id": 42, "is_bot": True, "first_name": "Test"},
                    },
                    "new_chat_member": {
                        "status": "administrator",
                        "user": {"id": 42, "is_bot": True, "first_name": "Test"},
                    },
                },
            }
            link = {
                "update_id": 78,
                "message": {
                    "date": 1798840800,
                    "chat": join["my_chat_member"]["chat"],
                    "from": join["my_chat_member"]["from"],
                    "message_id": 100,
                    "text": "/start@test_bot setup",
                },
            }

            def poll(request):
                fields = {key: json.loads(v[0]) for key, v in form(request).items()}
                trace.append(("poll", fields, request.extensions["timeout"]["read"]))
                if fields["offset"]:
                    receipt = Path(tmp) / "group-join.42.local.json"
                    self.assertEqual(
                        json.loads(receipt.read_bytes()),
                        {"notices": [77, 78], "pairs": []},
                    )
                return response(
                    []
                    if fields["offset"]
                    else [
                        {"update_id": 75},
                        {"update_id": 76},
                        join,
                        join,
                        link,
                        {"update_id": 79},
                        {"update_id": 80},
                    ]
                )

            def dispatch(update, *_args):
                trace.append(("dispatch", update["update_id"]))
                # A broken workflow must not end the loop or the updates after it.
                if errors:
                    raise errors.pop()
                stop()

            with (
                patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "TEST"}),
                patch.object(state, "ROOMS_FILE", Path(tmp) / "rooms.json"),
                bot_files(Path(tmp)),
                patch.object(bot, "comfy_configured", return_value=False),
                patch.object(bot, "handle_update", side_effect=dispatch),
                patch.object(signal, "signal", register),
                patch(
                    "app.messaging.telegram_ptb.PtbTransport",
                    return_value=transport(api, poll),
                ),
                self.assertLogs(level="INFO"),
            ):
                bot.main()

            self.assertEqual(
                trace,
                [
                    (
                        "poll",
                        {
                            "offset": 0,
                            "timeout": 25,
                            "allowed_updates": [
                                "message",
                                "callback_query",
                                "my_chat_member",
                                "chat_join_request",
                            ],
                        },
                        35,
                    ),
                    ("dispatch", 75),
                    ("dispatch", 76),
                    ("join", -101),
                    ("dispatch", 79),
                    ("dispatch", 80),
                    ("poll", {"offset": 81, "timeout": 0, "limit": 1}, 30),
                ],
            )
            self.assertEqual(
                json.loads((Path(tmp) / "group-join.42.local.json").read_bytes()),
                {"notices": [], "pairs": []},
            )
