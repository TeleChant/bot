"""Telegram panel constants, input records, and sampler choices."""

from concurrent.futures import Future
from dataclasses import dataclass

from app.comfy import state
from app.comfy.api import request_json
from app.comfy.models import desktop_options
from app.messaging.limits import TELEGRAM_TEXT_LIMIT

SETTINGS, STATUS, NEGATIVE, TAGGER = "settings", "bot status", "negative", "wd tagger"

TOPIC_FIELDS = {
    "ckpt_name": "model",
    "sampler_name": "sampler",
    "cfg": "CFG",
    "steps": "Steps",
    "resolution": "size",
    "scale": "scale",
    "batch_size": "batch_size",
    "direct": "direct",
    "negative": "topic_negative",
    "upscale_model": "upscale_model",
    "spoiler": "spoiler",
}
TOPIC_CONTROLS = {
    "model": "ckpt_name",
    "sampler": "sampler_name",
    "size": "resolution",
    "scale": "scale",
    "direct": "direct",
    "clear": "negative",
    "chat_mode": "chat_mode",
    "um": "upscale_model",
    "spoiler": "spoiler",
}
SAMPLERS = [
    "euler",
    "euler_ancestral",
    "dpmpp_2m",
    "dpmpp_2m_sde",
    "dpmpp_sde",
    "dpmpp_3m_sde",
    "dpmpp_2s_ancestral",
    "dpm_2_ancestral",
    "heun",
    "ddim",
    "uni_pc",
    "lcm",
]
PAGE_SIZE = 12
SIZES = {
    "portrait": ["832x1216", "768x1152", "768x1344", "1024x1536"],
    "square": ["1024x1024"],
    "landscape": ["1216x832", "1152x768", "1344x768", "1536x1024"],
}
THRESHOLDS = ["0.15", "0.25", "0.35", "0.45", "0.55", "0.7"]
SCALES = ["1", "1.5", "2", "3", "4"]


TOPIC_PANEL_DELETE_WINDOW = 48 * 60 * 60
# Leave room for the heading and card number.
FILTER_CARD_LIMIT = TELEGRAM_TEXT_LIMIT - 96


def all_samplers():
    """常用的排前面，其餘照 ComfyUI 的順序；ComfyUI 沒開時只有常用的。"""
    if state.desktop_mode():
        names = desktop_options("KSampler", "sampler_name")
        if not names:
            return SAMPLERS, False
    else:
        try:
            info = request_json(
                f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/object_info/KSampler",
                timeout=5,
            )
            names = info["KSampler"]["input"]["required"]["sampler_name"][0]
        except (OSError, KeyError, ValueError):
            return SAMPLERS, False
    return [n for n in SAMPLERS if n in names] + [
        n for n in names if n not in SAMPLERS
    ], True


@dataclass(frozen=True)
class FilterInput:
    owner: int
    destination: int | None
    panel: int
    revision: int


@dataclass(frozen=True)
class FilterProbe:
    owner: int
    panel: int
    destination: int | None
    revision: int
    future: Future[None]


@dataclass
class TopicInput:
    source: int
    owner: int
    field: str
    version: str
    panel: int
    destination: int
    saved: bool = False
    updating: bool = False
