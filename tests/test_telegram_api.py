import io
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import httpx
from PIL import Image, PngImagePlugin

import bot
from tests.bot_files import bot_files
import telegram_api
from tests.fake_telegram import form, response, transport

API = "https://telegram.test/botTEST"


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

    def test_json_and_file_download_keep_endpoints_and_timeouts(self):
        answers = iter(
            (
                response({"id": 1}),
                response({"file_path": "photos/photo.jpg"}),
                httpx.Response(200, content=b"file bytes"),
            )
        )
        requests = self.network(lambda _: next(answers))
        with (
            patch.object(bot, "use_comfy_folders"),
            patch.object(
                bot,
                "urlopen",
                return_value=io.BytesIO(b'{"queue_running": [], "queue_pending": []}'),
            ) as comfy,
        ):
            self.assertEqual(telegram_api.request(API, "getMe")["result"], {"id": 1})
            self.assertEqual(telegram_api.download(API, "file-5"), b"file bytes")
            self.assertFalse(bot.comfy_queue())

        self.assertEqual(
            [
                (item.method, str(item.url), item.extensions["timeout"]["read"])
                for item in requests
            ],
            [
                ("GET", API + "/getMe", 30),
                ("POST", API + "/getFile", 30),
                ("GET", "https://telegram.test/file/botTEST/photos/photo.jpg", 60),
            ],
        )
        self.assertEqual(form(requests[1]), {"file_id": ["file-5"]})
        comfy.assert_called_once()
        self.assertTrue(comfy.call_args.args[0].full_url.endswith("/queue"))

    def test_original_multipart_retains_reply_scope_and_removes_png_metadata(self):
        message = {"chat": {"id": -101}, "message_id": 72, "message_thread_id": 42}
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("prompt", "private prompt")
        metadata.add_text("workflow", "private graph", zip=True)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "selected.png"
            Image.new("RGBA", (4, 6), (10, 25, 90, 127)).save(path, pnginfo=metadata)
            requests = self.network(lambda _: response({}))
            bot.send_original(API, telegram_api.reply_target(message), path)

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

    def test_reply_scope_preserves_omitted_and_explicit_general_thread(self):
        general = {"chat": {"id": -102}, "message_id": 73}
        expected = {"chat_id": -102, "reply_parameters": {"message_id": 73}}
        self.assertEqual(telegram_api.reply_target(general), expected)
        for thread in (1, None):
            with self.subTest(thread=thread):
                self.assertEqual(
                    telegram_api.reply_target({**general, "message_thread_id": thread}),
                    {**expected, "message_thread_id": thread},
                )

    def test_polling_acknowledges_offset_after_dispatch_and_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            stop = None
            trace = []
            errors = [StopIteration(), RecursionError(), bot.ComfyError("x")]

            def register(_signum, handler):
                nonlocal stop
                stop = handler

            def api(request):
                method = request.url.path.rsplit("/", 1)[-1]
                if method == "getMe":
                    return response({"id": 42, "username": "test_bot"})
                return response({"url": ""} if method == "getWebhookInfo" else True)

            def poll(request):
                fields = {key: json.loads(v[0]) for key, v in form(request).items()}
                trace.append(("poll", fields, request.extensions["timeout"]["read"]))
                return response(
                    []
                    if fields["offset"]
                    else [{"update_id": number} for number in range(75, 79)]
                )

            def dispatch(update, *_args):
                trace.append(("dispatch", update["update_id"]))
                # A broken workflow must not end the loop or the updates after it.
                if errors:
                    raise errors.pop()
                stop()

            with (
                patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "TEST"}),
                patch.object(bot, "ROOMS_FILE", Path(tmp) / "rooms.json"),
                bot_files(Path(tmp)),
                patch.object(bot, "comfy_configured", return_value=False),
                patch.object(bot, "handle_update", side_effect=dispatch),
                patch.object(bot.signal, "signal", register),
                patch("telegram_ptb.PtbTransport", return_value=transport(api, poll)),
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
                            "allowed_updates": ["message", "callback_query"],
                        },
                        35,
                    ),
                    *(("dispatch", number) for number in range(75, 79)),
                    ("poll", {"offset": 79, "timeout": 0, "limit": 1}, 30),
                ],
            )
