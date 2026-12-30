"""Give the Bot another place for its files in a test."""

from unittest.mock import patch

from app.comfy import state


def bot_files(folder):
    return patch.multiple(state, DIRECTORY=folder, DATA=folder)
