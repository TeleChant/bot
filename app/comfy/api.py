"""Send JSON requests to ComfyUI and check whether its tagger is loaded."""

import json
import logging
from http.client import HTTPException
from urllib.request import Request, urlopen

from app.comfy import state
from app.network_wait import wait_for_network


def request_json(url, fields=None, timeout=30):
    data = json.dumps(fields).encode() if fields is not None else None
    request = Request(url, data, {"Content-Type": "application/json"})
    with wait_for_network(urlopen, request, timeout=timeout) as response:
        return json.loads(wait_for_network(response.read))


class ComfyError(RuntimeError):
    """The exception message is a translation key, with values for its text."""

    def __init__(self, key, **values):
        super().__init__(key)
        self.values = values


def post_comfy(path, fields):
    request = Request(
        f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/{path}",
        json.dumps(fields).encode(),
        {"Content-Type": "application/json"},
    )
    try:
        wait_for_network(urlopen, request, timeout=10).close()
    except OSError as error:
        logging.warning("ComfyUI /%s request failed (%s)", path, type(error).__name__)


def tagger_loaded():
    """Return whether the running ComfyUI has the WDTagger, or None if it cannot tell."""
    try:
        info = request_json(
            f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/object_info/WDTagger",
            timeout=5,
        )
    except (HTTPException, OSError, ValueError):
        return None
    return "WDTagger" in info if isinstance(info, dict) else None
