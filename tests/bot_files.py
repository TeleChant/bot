"""Give the Bot another place for its files in a test."""

from unittest.mock import patch

import bot


def bot_files(folder):
    return patch.multiple(bot, DIRECTORY=folder, DATA=folder)
