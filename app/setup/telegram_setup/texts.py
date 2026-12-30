"""Format model names and setup choices for Telegram."""

from pathlib import PureWindowsPath

# The bits of a choice in the buttons, with the keys of the texts.
OPTIONS = ((1, "Upscaler", "upscaler"), (2, "WDTagger", "tagger"))
OFFER_SECONDS = 300
RETRY_SECONDS = 24 * 60 * 60
# What the owner reads if the Bot leaves ComfyUI alone.
STEPS = {
    "external": ("setup_restart",),
    "changed": ("launch_changed", "setup_restart"),
    "address": ("launch_address", "setup_restart_again"),
}


def chosen_names(choice):
    return [name for bit, name, _ in OPTIONS if choice & bit]


def clip(text, limit=200):
    """Keep a message within Telegram's limit, whatever a model is called."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def short(name, limit=60):
    """Shorten a model name in the middle, where names differ the least.

    A workflow can name a model by its path on the host, which nobody may see.
    """
    path = PureWindowsPath(name)  # It knows both kinds of separators.
    if path.anchor or ".." in path.parts or name.startswith("~"):
        name = path.name or "?"
    half = (limit - 1) // 2
    return name if len(name) <= limit else f"{name[:half]}…{name[-half:]}"


def size_text(size):
    return f"{size / 1e9:.2f} GB" if size >= 1e9 else f"{size / 1e6:.1f} MB"
