"""Send generated photos and original images to Telegram."""

import io
import logging

from PIL import Image

from app.chat.covers import JobState, cover_button
from app.comfy import state
from app.comfy.api import ComfyError
from app.comfy.images import image_button_name
from app.messaging.limits import CALLBACK_LIMIT
from app.messaging.telegram_api import button, photo_jpeg, strip_metadata, upload
from app.storage.output_folders import IMAGE_CODE, split_output
from app.workflow.canvas import HIRES_SWITCH, load_graph
from app.workflow.upscale import is_hires


def send_photo(
    api,
    reply,
    path,
    tr,
    output_ref=None,
    *,
    image_bytes=None,
    progress=None,
    can_upscale=False,
    cover=None,
    owner=None,
    connect_limit=None,
):
    """傳 HD 照片（Telegram 照片最長邊上限 2560），附上取得原圖的按鈕。"""
    source = path if image_bytes is None else io.BytesIO(image_bytes)
    try:
        jpeg = photo_jpeg(source)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        if image_bytes is None:
            raise
        raise ComfyError("image_retrieve_failed") from None
    keyboard = []
    if path is not None:
        name = image_button_name(path)
        files = []
        try:
            graph = load_graph(path if image_bytes is None else io.BytesIO(image_bytes))
        except (KeyError, TypeError, ValueError):
            pass
        else:
            keyboard.append(
                [
                    button(tr("again"), f"again:{name}"),
                    button(tr("again4"), f"again4:{name}"),
                ]
            )
            if (can_upscale or str(HIRES_SWITCH) in graph) and not is_hires(graph):
                files.append(button(tr("hires"), f"hires:{name}"))
        keyboard.append([*files, button(tr("original"), f"original:{name}")])
        fits = len(f"original:{name}".encode()) <= CALLBACK_LIMIT
        if not fits:
            # Telegram would reject the photo. Only a long prefix in a workflow does this.
            logging.warning("An image's name is too long for its buttons")
            keyboard = []
        tune_data = "tune:" + ":".join(map(str, output_ref or ()))
        if len(tune_data.encode()) > CALLBACK_LIMIT:
            tune_data = "tune:"
        thread = reply.get("message_thread_id")
        if fits and thread is not None and thread > 1:
            keyboard.append([button(tr("tune"), tune_data)])
    cover = cover or JobState(False)
    covered = cover.covered

    def fields():
        """Read the choice again for every attempt. A retry can come much later."""
        nonlocal covered
        covered = cover.covered
        # Beside Tune, or beside Send original if there is no Tune button.
        *rows, last = keyboard or [[]]
        last = [*last, cover_button(covered, owner)]
        return {
            **reply,
            "reply_markup": {"inline_keyboard": [*rows, last]},
            **({"has_spoiler": True} if covered else {}),
        }

    if progress is not None:
        progress.begin_send()
        progress.show(tr("uploading"))
        progress.check()
        progress.check_age()
    options = (
        {}
        if connect_limit is None
        else {"retry": False, "connect_limit": connect_limit}
    )
    sent = upload(api, "sendPhoto", fields, "photo", "telechant.jpg", jpeg, **options)
    return sent["result"], covered


def send_original(api, reply, path):
    # sendPhoto 會壓縮，用 sendDocument 傳原尺寸檔案（上限 50 MB）
    inside = path.is_relative_to(state.OUTPUT)
    place = split_output(path.relative_to(state.OUTPUT).as_posix()) if inside else None
    # Topics number their images separately, so tell their downloads apart.
    name = IMAGE_CODE.sub("", path.name)
    if place:
        name = f"{name.removesuffix(path.suffix)} ({place[1]}){path.suffix}"
    upload(
        api,
        "sendDocument",
        reply,
        "document",
        name,
        strip_metadata(path.read_bytes()),
    )
