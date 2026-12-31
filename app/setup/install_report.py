"""Store and display an installation summary made only from fixed fields."""

import getpass
import json
import locale
import math
import os
import platform
import re
import stat
import sys
import unicodedata
from datetime import date
from pathlib import Path
from time import time

from app.setup.install_progress import STAGES
from app.setup.releases import is_link
from app.storage.files import write_json
from app.translations import translate, user_language

FILE = "install-report.local.json"
LIMIT = 256 * 1024
RESULTS = ("running", "finished", "failed", "interrupted")
BACKENDS = {
    "cpu": "CPU",
    "mac": "Mac",
    "nvidia": "NVIDIA",
    "amd": "AMD",
    "unknown": None,
}
SYSTEMS = ("Windows", "Windows 10", "Windows 11", "Linux", "macOS", "Other")
GPU_REASONS = ("timeout", "failed", "driver", "amd_windows", "intel")
TEST_VERSION = r"test-[0-9a-f]{7,40}"
VERSION = r"[0-9]{1,4}\.[0-9]{1,4}(?:\.[0-9]{1,4})?(?:(?:a|b|rc)[0-9]{1,4})?"
IDENTIFIER = r"GPU-[0-9a-f]{16}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
TOKEN = r"[0-9]{5,}:[-A-Za-z0-9_]{15,}"


def private_words():
    words = [os.environ.get(key, "") for key in ("USER", "USERNAME", "LOGNAME")]
    try:
        words.append(getpass.getuser())
    except (ImportError, OSError, KeyError, RuntimeError):
        pass
    try:
        words.append(Path.home().name)
    except (OSError, KeyError, RuntimeError):
        pass
    return tuple(word for word in words if word)


def safe_name(value, words, secrets):
    if not isinstance(value, str):
        raise ValueError
    name = unicodedata.normalize(
        "NFKC", "".join(c for c in value if unicodedata.category(c)[0] != "C")
    ).strip()
    if (
        not name
        or len(name) > 120
        or re.search(r"[/\\~]|" + IDENTIFIER + "|" + TOKEN, name, re.IGNORECASE)
        or any(secret and secret.casefold() in name.casefold() for secret in secrets)
        or any(
            (len(word) >= 3 and word.casefold() in name.casefold())
            or re.search(
                r"(?<![\w])" + re.escape(word) + r"(?![\w])", name, re.IGNORECASE
            )
            for word in words
        )
        or not re.fullmatch(r"[\w .,:()+&@'\-…]+", name)
    ):
        return "…"
    return name


def mapping(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(
        required
    ) | set(optional):
        raise ValueError
    return value


def enum(value, allowed):
    if not isinstance(value, str) or value not in allowed:
        raise ValueError
    return value


def integer(value, maximum):
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError
    return value


def version(value, pattern=VERSION):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError
    return value


def checked(value, secret=""):
    """Validate all fields again and return the only data allowed to leave this module."""
    words = private_words()
    secrets = (secret, os.environ.get("TELEGRAM_BOT_TOKEN", ""))
    value = mapping(
        value,
        (
            "telechant",
            "comfyui",
            "system",
            "python",
            "backend",
            "result",
            "gpus",
            "steps",
            "updated_at",
        ),
        ("device",),
    )
    cards = value["gpus"]
    steps = value["steps"]
    updated_at = value["updated_at"]
    if type(updated_at) not in (int, float) or not 0 <= updated_at <= 253402214400:
        raise ValueError
    if (
        not isinstance(cards, list)
        or len(cards) > 256
        or not isinstance(steps, list)
        or len(steps) > 256
    ):
        raise ValueError
    result = {
        "telechant": version(value["telechant"], f"{VERSION}|{TEST_VERSION}|unknown"),
        "comfyui": version(value["comfyui"]),
        "system": enum(value["system"], SYSTEMS),
        "python": version(value["python"]),
        "backend": enum(value["backend"], BACKENDS),
        "result": enum(value["result"], RESULTS),
        "gpus": [],
        "steps": [],
        "updated_at": updated_at,
    }
    for card in cards:
        card = mapping(card, ("name", "selected"), ("memory", "reason"))
        if type(card["selected"]) is not bool:
            raise ValueError
        row = {
            "name": safe_name(card["name"], words, secrets),
            "selected": card["selected"],
        }
        if "memory" in card:
            row["memory"] = integer(card["memory"], 2**64 - 1)
        if "reason" in card:
            row["reason"] = enum(card["reason"], GPU_REASONS)
        result["gpus"].append(row)
    for step in steps:
        step = mapping(step, ("step", "seconds", "result"), ("downloaded",))
        seconds = step["seconds"]
        if (
            type(seconds) not in (int, float)
            or not 0 <= seconds <= 365 * 86400
            or not math.isfinite(seconds)
        ):
            raise ValueError
        row = {
            "step": enum(step["step"], STAGES),
            "seconds": seconds,
            "result": enum(step["result"], RESULTS),
        }
        if downloaded := integer(step.get("downloaded", 0), 2**64 - 1):
            row["downloaded"] = downloaded
        result["steps"].append(row)
    if "device" in value:
        result["device"] = safe_name(value["device"], words, secrets)
    return result


def host_system():
    system = platform.system()
    if system == "Windows" and hasattr(sys, "getwindowsversion"):
        build = sys.getwindowsversion().build
        if build >= 10240:
            return "Windows 11" if build >= 22000 else "Windows 10"
    return {"Darwin": "macOS", "Linux": "Linux", "Windows": "Windows"}.get(
        system, "Other"
    )


def device_from_output(output):
    from app.host.live import CONTROL

    for line in output.splitlines():
        line = CONTROL.sub("", line).strip()
        if match := re.fullmatch(r"(?:\[INFO\]\s*|INFO:root:\s*)?Device:\s*(.+)", line):
            device = re.sub(r"^(?:cuda|xpu|mps|hip|rocm):\d+\s+", "", match[1])
            return re.split(r"\s+:\s+", device, maxsplit=1)[0]
    return None


class Report:
    def __init__(self, data, telechant, comfyui, *, secret=""):
        self.path = data / FILE
        self.secret = secret
        self.device = None
        self.cards = ()
        self.selected = None
        self.steps = []
        self.header = {
            "telechant": (
                telechant
                if isinstance(telechant, str)
                and re.fullmatch(f"{VERSION}|{TEST_VERSION}", telechant)
                else "unknown"
            ),
            "comfyui": comfyui,
            "system": host_system(),
            "python": platform.python_version(),
            "backend": "unknown",
        }

    def save(self, result, active=None):
        try:
            value = {
                **self.header,
                "result": result,
                "updated_at": time(),
                "gpus": [
                    {
                        "name": card.display_name,
                        "selected": card == self.selected,
                        **({"memory": card.memory} if card.memory is not None else {}),
                        **({"reason": card.reason} if card.reason else {}),
                    }
                    for card in self.cards
                ],
                "steps": [*self.steps, *([active] if active else [])],
                **({"device": self.device} if self.device else {}),
            }
            write_json(self.path, checked(value, self.secret))
        except Exception:
            # Report failures must never interrupt or change the install.
            pass


def read(data):
    path = data / FILE
    try:
        if is_link(path) or not stat.S_ISREG(path.lstat().st_mode):
            return None
        with path.open("rb") as file:
            raw = file.read(LIMIT + 1)
        if len(raw) <= LIMIT:
            return checked(json.loads(raw))
    except (OSError, ValueError, RecursionError):
        pass
    return None


def summary(value, language):
    from app.cli import version_text

    def tr(key, **values):
        return translate(language, key, **values)

    if value is None:
        return tr("report_missing")
    number = value["telechant"]
    lines = [
        tr("report_title"),
        tr(
            "report_header",
            version=(
                tr("host_comfy_unknown")
                if number == "unknown"
                else version_text(number, language)
            ),
            system=(
                tr("report_system_other")
                if value["system"] == "Other"
                else value["system"]
            ),
            python=value["python"],
        ),
    ]
    for card in value["gpus"]:
        name = card["name"]
        gib = 1024**3
        if card.get("memory", 0) >= gib:
            name = tr("gpu_memory", name=name, gb=(card["memory"] + gib // 2) // gib)
        if card["selected"]:
            name = tr("gpu_selected", name=name)
        if "reason" in card:
            name += " — " + tr("gpu_" + card["reason"])
        lines.append(tr("gpu_line", name=name))
    backend = BACKENDS[value["backend"]] or tr("host_comfy_unknown")
    result = value["result"]
    age = max(0, time() - value["updated_at"]) if result == "running" else 0
    stale = age > 90
    if stale:
        result = "interrupted"
    lines.append(f"ComfyUI {value['comfyui']} · {backend} · {tr('report_' + result)}")
    for step in value["steps"]:
        key = (
            "report_model"
            if step["step"] == "model"
            else "host_status_install_" + step["step"]
        )
        seconds, step_result = step["seconds"], step["result"]
        if value["result"] == "running" and step_result == "running":
            if stale:
                step_result = "interrupted"
            else:
                seconds += age
        fields = [tr(key), tr("report_seconds", seconds=f"{seconds:.1f}")]
        if step.get("downloaded"):
            fields.append(
                tr("report_download", amount=f"{step['downloaded'] / 1024**2:.1f} MiB")
            )
        fields.append(tr("report_" + step_result))
        lines.append("  " + " · ".join(fields))
    if "device" in value:
        lines.append(tr("report_device", name=value["device"]))
    if stale:
        when = tr("report_minutes_ago", minutes=int(age // 60))
        if age > 86400:
            try:
                when = date.fromtimestamp(value["updated_at"]).isoformat()
            except (OSError, OverflowError, ValueError):
                pass
        lines.append(tr("report_last_updated", when=when))
    return "\n".join(lines)


def main(data):
    code = (
        os.environ.get("LC_ALL")
        or os.environ.get("LC_MESSAGES")
        or os.environ.get("LANG")
        or locale.getlocale()[0]
        or ""
    )
    print(summary(read(data), user_language(code.partition(".")[0].replace("_", "-"))))
