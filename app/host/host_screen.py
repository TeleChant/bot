"""Shared colors, characters and text borders for the host screens."""

import functools
import json
import os
import stat
import threading

from app.host import mascot
from app.host.live import RESET, extent, shorten, width
from app.storage.data_files import DATA
from app.storage.files import write_json

CHARACTER_FILE = "character.local.json"
NEEDED = "▀▄─│╭╮╰╯━┏┓┗┛┃•█繁简日本語"  # A drawing needs all of these characters.
# Fixed colors, so that the code looks the same on a dark and a light background.
VIOLET, RED, GREEN, YELLOW = (
    (150, 110, 215),
    (225, 80, 80),
    (40, 160, 110),
    (200, 145, 20),
)
GRAY = (125, 125, 135)


def many_colors():
    """Return whether the terminal shows any color, and not only 256."""
    return (
        os.environ.get("COLORTERM") in ("truecolor", "24bit")
        or bool(os.environ.get("WT_SESSION"))
        or os.name == "nt"
    )


def nearest(rgb):
    """Return the closest of the 256 colors that every terminal shows alike."""
    steps = (0, 95, 135, 175, 215, 255)
    cube = [min(range(6), key=lambda i: abs(steps[i] - part)) for part in rgb]
    return 16 + 36 * cube[0] + 6 * cube[1] + cube[2]


def code(rgb):
    return "2;{};{};{}".format(*rgb) if many_colors() else f"5;{nearest(rgb)}"


def color(text, rgb):
    return f"\033[38;{code(rgb)}m{text}{RESET}" if text else ""


@functools.lru_cache(maxsize=512)
def half_cell(top, bottom, truecolor):
    def rgb_code(rgb):
        return "2;{};{};{}".format(*rgb) if truecolor else f"5;{nearest(rgb)}"

    if top is None and bottom is None:
        return RESET, " "
    if bottom is None:
        return f"{RESET}\033[38;{rgb_code(top)}m", "▀"
    if top is None:
        return f"{RESET}\033[38;{rgb_code(bottom)}m", "▄"
    return (
        f"\033[38;{rgb_code(top)}m\033[48;{rgb_code(bottom)}m",
        " " if top == bottom else "▀",
    )


def halves(grid):
    """Draw two rows of colors in each line. None is the terminal's own background.

    The lower color is the background, which also fills the space between lines.
    """
    lines, truecolor = [], many_colors()
    for upper, lower in zip(grid[::2], grid[1::2]):
        line, last = "", None
        for top, bottom in zip(upper, lower):
            style, mark = half_cell(top, bottom, truecolor)
            line += (style if style != last else "") + mark
            last = style
        lines.append(line + RESET)
    return lines


class Actor:
    """The character shared by the terminal screens."""

    def __init__(self, choice=None):
        self.character = (
            choice if isinstance(choice, mascot.Character) else mascot.choose(choice)
        )


def read_selection(data=DATA):
    """Return the saved character, or None for random selection."""
    path = data / CHARACTER_FILE
    try:
        if stat.S_ISREG(path.lstat().st_mode):
            record = json.loads(path.read_bytes())
            if (
                isinstance(record, dict)
                and record.keys() == {"character"}
                and isinstance(record["character"], str)
            ):
                return mascot.character_by_id(record["character"])
    except (OSError, ValueError, RecursionError):
        pass
    return None


_actor_lock = threading.Lock()


@functools.cache
def _current_actor(data):
    return Actor(read_selection(data))


def current_actor(data=DATA):
    """Return the actor shared by the terminal screens in this run."""
    with _actor_lock:
        return _current_actor(data)


def change_character(choice, data=DATA):
    """Save a character choice before changing the shared actor."""
    actor = current_actor(data)
    path = data / CHARACTER_FILE
    if choice is None:
        path.unlink(missing_ok=True)
        return
    character = mascot.character_by_id(choice)
    if character is None:
        raise ValueError("Unknown terminal character")
    write_json(path, {"character": character.id})
    actor.character = character


@functools.cache
def shared_actor(data=DATA):
    """Return this start's character, or None without enough colors for it."""
    colors = many_colors() or "256color" in os.environ.get("TERM", "")
    return current_actor(data) if colors else None


def fits(lines, columns, rows):
    """The last column stays free, because terminals differ in when they wrap."""
    return len(lines) <= rows and max(map(extent, lines)) < columns


def dialogue_box(
    columns,
    shade,
    speech,
    keys,
    short_keys,
    *,
    voice=None,
):
    """Draw the top and bottom of the dialogue box."""
    inner = columns - 2
    label = f" {speech} " if speech and inner >= 5 else ""
    if label and width(label) > inner - 2:
        label = shorten(label, inner - 3) + " "
    keys = next(
        (f" {line} " for line in (keys, short_keys) if width(line) + 2 <= inner - 1),
        "",
    )
    top = color("╭─", shade) + color(label, voice or shade)
    top += color("─" * (inner - 1 - width(label)) + "╮", shade)
    return top, color("╰─" + keys + "─" * (inner - 1 - width(keys)) + "╯", shade)
