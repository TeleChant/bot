"""Synchronous Telegram Bot API transport and Bot API payload helpers."""

import io
import json
import logging
import time
from contextlib import contextmanager
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from PIL import Image

UPLOAD_RETRY_DELAYS = (5, 15, 30, 60)
DEFAULT_RETRY_AFTER = 30
_active_transport = None


@contextmanager
def telegram_transport(mode):
    if mode == "urllib":
        yield
        return
    if mode != "ptb":
        raise SystemExit("Set TELECOMFY_TELEGRAM_TRANSPORT to urllib or ptb.")

    from telegram_ptb import PtbTransport

    global _active_transport
    try:
        with PtbTransport() as transport:
            _active_transport = transport
            yield
    finally:
        _active_transport = None


class RequestNotSent(OSError):
    """The connection failed before any part of the HTTP request was sent."""

    # Only uploads retry this failure. Other callers keep their existing handling.
    delivery_uncertain = True


def delivery_uncertain(error):
    return getattr(error, "delivery_uncertain", False)


def _request_json(url, fields=None, timeout=30):
    data = json.dumps(fields).encode() if fields is not None else None
    request = Request(url, data, {"Content-Type": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def request(api, method, fields=None, timeout=30):
    if (transport := _active_transport) is not None:
        return transport.request(api, method, fields, timeout)
    return _request_json(f"{api}/{method}", fields, timeout=timeout)


def multipart_request(api, method, fields, kind, filename, data):
    boundary = uuid4().hex
    parts = []
    for key, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{json.dumps(value)}\r\n".encode()
        )
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{kind}"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n".encode()
    )
    parts.extend((data, f"\r\n--{boundary}--\r\n".encode()))
    return Request(
        f"{api}/{method}",
        b"".join(parts),
        {"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )


def upload(api, method, fields, kind, filename, data):
    """Upload a file. A function for `fields` is read again before every attempt."""
    current = fields if callable(fields) else lambda: fields
    if (transport := _active_transport) is not None:
        for retry_delay in (*UPLOAD_RETRY_DELAYS, None):
            try:
                return transport.upload(api, method, current(), kind, filename, data)
            except RequestNotSent as error:
                if retry_delay is None:
                    raise
                logging.warning(
                    "Could not connect for an image upload (%s). Retrying in %s seconds.",
                    error,
                    retry_delay,
                )
                time.sleep(retry_delay)
            except HTTPError as error:
                if error.code != 429 or retry_delay is None:
                    raise
                with error:
                    _, delay = telegram_error(error)
                logging.warning(
                    "Telegram limited an image upload. Retrying in %s seconds.", delay
                )
                time.sleep(delay)

    for delay in (*UPLOAD_RETRY_DELAYS, None):
        try:
            request = multipart_request(api, method, current(), kind, filename, data)
            with urlopen(request, timeout=300) as response:
                return json.load(response)
        except OSError as error:
            code = getattr(error, "code", None)  # 只有 HTTPError 有 code，斷線沒有
            if delay is None or (code and code != 429 and code < 500):
                raise
            logging.warning(
                "Image upload failed (%s). Retrying in %s seconds.",
                code or type(error).__name__,
                delay,
            )
            time.sleep(delay)


def download(api, file_id):
    path = request(api, "getFile", {"file_id": file_id})["result"]["file_path"]
    url = f"{api.replace('/bot', '/file/bot', 1)}/{path}"
    if (transport := _active_transport) is not None:
        return transport.download(url)
    with urlopen(url, timeout=60) as response:
        return response.read()


def telegram_error(error):
    """Read the description and retry delay from a Telegram HTTP error."""
    try:
        payload = json.load(error)
    except (HTTPException, OSError, KeyError, TypeError, ValueError):
        return "", DEFAULT_RETRY_AFTER
    if not isinstance(payload, dict):
        return "", DEFAULT_RETRY_AFTER
    retry = DEFAULT_RETRY_AFTER
    if error.code == 429:
        try:
            retry = max(1, int(payload["parameters"]["retry_after"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    return str(payload.get("description", "")).casefold(), retry


def target(message):
    """回到訊息所在的房間（話題）。"""
    place = {"chat_id": message["chat"]["id"]}
    if "message_thread_id" in message:
        place["message_thread_id"] = message["message_thread_id"]
    return place


def reply_target(message):
    return {
        **target(message),
        "reply_parameters": {"message_id": message["message_id"]},
    }


def force_reply(*, selective=False, placeholder=None):
    markup = {"force_reply": True}
    if selective:
        markup["selective"] = True
    if placeholder is not None:
        markup["input_field_placeholder"] = placeholder
    return markup


def copy_button(label, text):
    return {"text": label, "copy_text": {"text": text}}


def button(text, data, selected=False):
    return {"text": f"✅ {text}" if selected else text, "callback_data": data}


def rows(buttons, width):
    return [buttons[i : i + width] for i in range(0, len(buttons), width)]


def photo_jpeg(path):
    """Prepare a photo within Telegram's 2560-pixel limit."""
    with Image.open(path) as image:
        image.thumbnail((2560, 2560), Image.Resampling.LANCZOS)
        jpeg = io.BytesIO()
        image.convert("RGB").save(jpeg, format="JPEG", quality=95, subsampling=0)
    return jpeg.getvalue()


def strip_metadata(png):
    """只留下顯示圖片需要的區塊，去掉提示詞與工作流；像素資料原封不動。"""
    keep = {
        b"IHDR",
        b"PLTE",
        b"tRNS",
        b"IDAT",
        b"IEND",
        b"sRGB",
        b"gAMA",
        b"cHRM",
        b"iCCP",
        b"pHYs",
    }
    parts, position = [png[:8]], 8
    while position < len(png):
        end = position + 12 + int.from_bytes(png[position : position + 4], "big")
        if png[position + 4 : position + 8] in keep:
            parts.append(png[position:end])
        position = end
    return b"".join(parts)
