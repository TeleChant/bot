import io
import json
import os
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from PIL import Image, PngImagePlugin

import bot
import telegram_api

API = "https://telegram.test/botTEST"


def response(value):
    return io.BytesIO(json.dumps(value).encode())


class TelegramTransportTest(unittest.TestCase):
    def test_json_and_file_download_keep_endpoints_and_timeouts(self):
        with (
            patch.object(
                telegram_api,
                "urlopen",
                side_effect=[
                    response({"ok": True}),
                    response({"result": {"file_path": "photos/photo.jpg"}}),
                    io.BytesIO(b"file bytes"),
                ],
            ) as telegram,
            patch.object(
                bot,
                "urlopen",
                return_value=response({"queue_running": [], "queue_pending": []}),
            ) as comfy,
        ):
            self.assertEqual(telegram_api.request(API, "getMe"), {"ok": True})
            self.assertEqual(telegram_api.download(API, "file-5"), b"file bytes")
            self.assertFalse(bot.comfy_queue())

        get_me, get_file, download = telegram.call_args_list
        self.assertEqual(get_me.args[0].full_url, API + "/getMe")
        self.assertEqual(get_me.args[0].get_method(), "GET")
        self.assertEqual(get_me.kwargs["timeout"], 30)
        self.assertEqual(get_file.args[0].full_url, API + "/getFile")
        self.assertEqual(get_file.args[0].get_method(), "POST")
        self.assertEqual(
            get_file.args[0].get_header("Content-type"), "application/json"
        )
        self.assertEqual(json.loads(get_file.args[0].data), {"file_id": "file-5"})
        self.assertEqual(
            download.args[0], "https://telegram.test/file/botTEST/photos/photo.jpg"
        )
        self.assertEqual(download.kwargs["timeout"], 60)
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
            with patch.object(
                telegram_api, "urlopen", return_value=response({"ok": True})
            ) as network:
                bot.send_original(API, telegram_api.reply_target(message), path)

        request = network.call_args.args[0]
        self.assertEqual(request.full_url, API + "/sendDocument")
        self.assertEqual(network.call_args.kwargs["timeout"], 300)
        mime = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: "
            + request.get_header("Content-type").encode()
            + b"\r\n\r\n"
            + request.data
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

    def test_upload_retries_the_same_request_and_leaves_other_http_errors_to_caller(
        self,
    ):
        def error(code):
            body = {"description": "Rate limited", "parameters": {"retry_after": 97}}
            return HTTPError(API + "/sendPhoto", code, "error", {}, response(body))

        with (
            patch.object(
                telegram_api,
                "urlopen",
                side_effect=[
                    error(429),
                    error(502),
                    response({"ok": True}),
                ],
            ) as network,
            patch.object(telegram_api.time, "sleep") as sleep,
            self.assertLogs(level="WARNING"),
        ):
            self.assertEqual(
                telegram_api.upload(
                    API, "sendPhoto", {"chat_id": -101}, "photo", "photo.jpg", b"photo"
                ),
                {"ok": True},
            )
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 15])
        for call in network.call_args_list:
            request = call.args[0]
            self.assertEqual(request.full_url, API + "/sendPhoto")
            self.assertIn(b"-101", request.data)
            self.assertIn(b"\r\n\r\nphoto\r\n", request.data)

        rejected = error(400)
        with (
            patch.object(telegram_api, "urlopen", side_effect=rejected) as network,
            patch.object(telegram_api.time, "sleep") as sleep,
            self.assertRaises(HTTPError) as raised,
        ):
            telegram_api.upload(
                API, "sendPhoto", {"chat_id": -101}, "photo", "photo.jpg", b"photo"
            )
        self.assertIs(raised.exception, rejected)
        network.assert_called_once()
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

            def network(request, timeout):
                method = request.full_url.rsplit("/", 1)[-1]
                if method == "getMe":
                    return response({"result": {"id": 42, "username": "test_bot"}})
                if method == "getWebhookInfo":
                    return response({"result": {"url": ""}})
                self.assertEqual(method, "getUpdates")
                fields = json.loads(request.data)
                trace.append(("poll", fields, timeout))
                return response(
                    {"result": [{"update_id": number} for number in range(75, 79)]}
                    if not fields["offset"]
                    else {"result": []}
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
                patch.object(bot, "DIRECTORY", Path(tmp)),
                patch.object(bot, "comfy_configured", return_value=False),
                patch.object(bot, "handle_update", side_effect=dispatch),
                patch.object(bot.signal, "signal", register),
                patch.object(bot.threading, "Thread"),
                patch.object(telegram_api, "urlopen", side_effect=network),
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
