"""Send JSON requests to ComfyUI and check whether its tagger is loaded."""

import json
import logging
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from app.comfy import state


def request_json(url, fields=None, timeout=30):
    data = json.dumps(fields).encode() if fields is not None else None
    request = Request(url, data, {"Content-Type": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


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
        urlopen(request, timeout=10).close()
    except (HTTPException, OSError) as error:
        logging.warning("ComfyUI /%s request failed (%s)", path, type(error).__name__)


def comfy_json(path, *, timeout=5):
    return request_json(
        f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/{path}", timeout=timeout
    )


def job_path_id(prompt_id):
    """Encode a single engine job ID for a route component."""
    if not prompt_id or prompt_id in (".", ".."):
        raise ValueError("Invalid engine job ID")
    return quote(prompt_id, safe="")


def cancel_job(prompt_id):
    """Cancel by ID on the Job API. Older engines can only delete queued IDs."""
    if state.desktop_mode():
        from app.comfy.folders import verify_desktop

        try:
            verify_desktop()
        except ComfyError:
            return
    try:
        path = job_path_id(prompt_id)
        request = Request(
            f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/api/jobs/{path}/cancel",
            b"{}",
            {"Content-Type": "application/json"},
        )
        urlopen(request, timeout=5).close()
        return
    except HTTPError as error:
        with error:
            if error.code not in (404, 405, 501):
                return
    except (HTTPException, OSError, ValueError):
        return
    post_comfy("queue", {"delete": [prompt_id]})


def tagger_loaded():
    """Return whether the running ComfyUI has the WDTagger, or None if it cannot tell."""
    if state.desktop_mode():
        from app.comfy.desktop import DesktopError, tagger_available
        from app.comfy.folders import verify_desktop

        try:
            return tagger_available(verify_desktop().catalog())
        except (ComfyError, DesktopError):
            return None
    try:
        info = request_json(
            f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/object_info/WDTagger",
            timeout=5,
        )
    except (HTTPException, OSError, ValueError):
        return None
    return "WDTagger" in info if isinstance(info, dict) else None
