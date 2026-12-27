import json
from pathlib import Path


DEFAULT_LANGUAGE = "en"
LOCALES_DIR = Path(__file__).with_name("locales")
CATALOGS = {
    code: json.loads((LOCALES_DIR / f"{code}.json").read_text(encoding="utf-8"))
    for code in ("en", "zh-Hant", "zh-Hans", "ja")
}
LANGUAGES = {code: catalog["language_name"] for code, catalog in CATALOGS.items()}


def translate(language, key, **values):
    english = CATALOGS[DEFAULT_LANGUAGE]
    message = CATALOGS.get(language, english).get(key)
    if message is None:
        message = english[key]
    return message.format(**values)
