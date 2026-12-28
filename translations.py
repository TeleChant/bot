import json
from pathlib import Path

DEFAULT_LANGUAGE = "en"
LOCALES_DIR = Path(__file__).with_name("locales")
CATALOGS = {
    code: json.loads((LOCALES_DIR / f"{code}.json").read_text(encoding="utf-8"))
    for code in ("en", "zh-Hant", "zh-Hans", "ja")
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
