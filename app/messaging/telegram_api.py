"""Synchronous Telegram Bot API transport and Bot API payload helpers."""

import io
import json
import logging
import time
from contextlib import contextmanager
from http.client import HTTPException
from urllib.error import HTTPError

from PIL import Image

from app.host.live import width as display_width
from app.messaging.errors import RequestNotSent

UPLOAD_RETRY_DELAYS = (5, 15, 30, 60)
DEFAULT_RETRY_AFTER = 30
_active_transport = None


@contextmanager
def telegram_transport():
    from app.messaging.telegram_ptb import PtbTransport

    global _active_transport
    try:
        with PtbTransport() as transport:
            _active_transport = transport
            yield
    finally:
        _active_transport = None


def interrupt_poll():
    interrupt = getattr(_active_transport, "interrupt_poll", None)
    if interrupt is not None:
        interrupt()


def delivery_uncertain(error):
    return getattr(error, "delivery_uncertain", False)


def request(
    api,
    method,
    fields=None,
    timeout=30,
    *,
    connect_limit=None,
    background=False,
):
    if _active_transport is None:
        raise OSError("Telegram transport is closed")
    options = {} if connect_limit is None else {"connect_limit": connect_limit}
    if background:
        options["background"] = True
    return _active_transport.request(api, method, fields, timeout, **options)


def submit_request(api, method, fields, timeout):
    if _active_transport is None:
        raise OSError("Telegram transport is closed")
    return _active_transport.submit_request(api, method, fields, timeout)


def upload(
    api,
    method,
    fields,
    kind,
    filename,
    data,
    *,
    retry=True,
    limit=None,
    connect_limit=None,
    background=False,
):
    """Upload a file. A function for `fields` is read again before every attempt."""
    current = fields if callable(fields) else lambda: fields
    options = {} if limit is None else {"limit": limit}
    if connect_limit is not None:
        options["connect_limit"] = connect_limit
    if background:
        options["background"] = True
    for retry_delay in (*UPLOAD_RETRY_DELAYS, None) if retry else (None,):
        try:
            return _active_transport.upload(
                api, method, current(), kind, filename, data, **options
            )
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


def download(api, file_id):
    path = request(api, "getFile", {"file_id": file_id})["result"]["file_path"]
    url = f"{api.replace('/bot', '/file/bot', 1)}/{path}"
    return _active_transport.download(url)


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


def fit_button_rows(keyboard):
    """Give each button its own row when a shared row has a wide label."""
    fitted = []
    for row in keyboard:
        if len(row) > 1 and any(display_width(button["text"]) > 18 for button in row):
            fitted.extend([button] for button in row)
        else:
            fitted.append(row)
    return fitted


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
