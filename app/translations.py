import json
import locale
import os
import re
import subprocess
import sys

from app.paths import ASSETS

DEFAULT_LANGUAGE = "en"
LOCALES_DIR = ASSETS / "locales"
CATALOGS = {
    code: json.loads((LOCALES_DIR / f"{code}.json").read_text(encoding="utf-8"))
    for code in ("en", "ja", "zh-Hant", "zh-Hans")
}
LANGUAGES = {code: catalog["language_name"] for code, catalog in CATALOGS.items()}


def user_language(code):
    """Match a Telegram client language code to an available catalog."""
    code = (code or "").casefold()
    if code.startswith("zh"):
        simplified = ("zh-hans", "zh-cn", "zh-sg")
        return "zh-Hans" if code.startswith(simplified) else "zh-Hant"
    return "ja" if code.startswith("ja") else DEFAULT_LANGUAGE


def translate(language, key, **values):
    english = CATALOGS[DEFAULT_LANGUAGE]
    message = CATALOGS.get(language, english).get(key)
    if message is None:
        message = english[key]
    return message.format(**values)


def mac_language():
    try:
        result = subprocess.run(
            ["/usr/bin/defaults", "read", "-g", "AppleLanguages"],
            capture_output=True,
            encoding="utf-8",
            check=True,
            timeout=0.3,
            env={"PATH": os.defpath},
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ""
    first = re.match(r'\s*\(\s*"?([A-Za-z0-9_-]+)"?\s*[,)]', result.stdout)
    return first[1] if first else ""


def system_language():
    name = os.environ.get("LC_ALL")
    if not name and sys.platform == "darwin":
        name = mac_language()
    name = name or os.environ.get("LC_MESSAGES") or os.environ.get("LANG")
    if not name and os.name == "nt":
        import ctypes

        buffer = ctypes.create_unicode_buffer(85)
        if ctypes.windll.kernel32.GetUserDefaultLocaleName(buffer, len(buffer)):
            name = buffer.value
        else:
            name = locale.getlocale()[0] or ""
    code = (name or "").partition(".")[0].partition("@")[0].replace("_", "-")
    if code.split("-")[0].lower() in ("zh", "ja"):
        return user_language(code)
    return DEFAULT_LANGUAGE
