"""Give the Bot another place for its files in a test."""

from unittest.mock import patch

from app.chat.sdxl_consent import TERMS_DIGEST
from app.comfy import state
from app.storage.files import write_json


def bot_files(folder):
    return patch.multiple(state, DIRECTORY=folder, DATA=folder)


def agree_to_sdxl(folder, *users):
    """Seed the host-local agreement for synthetic users of a legacy fixture."""
    write_json(folder / "sdxl-consent.local.json", {TERMS_DIGEST: list(users)})
