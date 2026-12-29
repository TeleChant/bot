"""Show a link on the host's screen, also as a QR code if the terminal can do it."""

import atexit
import logging
import os
import sys

QUIET_ZONE = 4  # Light cells around the code, which a camera needs.
GAP = 3
# Fixed colors, so that the code looks the same on a dark and a light background.
COLORS, RESET = (231, 16), "\033[0m"
UPPER_HALF = "▀"


def paint(upper, lower):
    """Draw two cells. The background color also fills the space between lines."""
    mark = " " if upper == lower else UPPER_HALF
    return f"\033[38;5;{COLORS[upper]}m\033[48;5;{COLORS[lower]}m{mark}"


def understands_colors(stream):
    """Return whether a terminal reads control sequences. Windows must turn them on."""
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    if os.name != "nt":
        return bool(os.environ.get("TERM"))
    import ctypes
    import msvcrt

    handle = msvcrt.get_osfhandle(stream.fileno())
    mode = ctypes.c_uint32()
    console = ctypes.windll.kernel32
    if not console.GetConsoleMode(handle, ctypes.byref(mode)):
        return False
    return bool(console.SetConsoleMode(handle, mode.value | 0x0004))


def draw(link):
    """Return a QR code as lines of half blocks, two cells of the code in each."""
    import segno  # Only here, so that the Bot starts without it.

    code = segno.make(link, error="l", micro=False)
    cells = [[int(bool(cell)) for cell in row] for row in code.matrix]
    side = len(cells) + 2 * QUIET_ZONE
    empty, edge = [0] * side, [0] * QUIET_ZONE
    grid = [empty] * QUIET_ZONE + [edge + row + edge for row in cells]
    grid += [empty] * (QUIET_ZONE + side % 2)
    return [
        "".join(paint(*pair) for pair in zip(*pairs)) + RESET
        for pairs in zip(grid[::2], grid[1::2])
    ], side


def beside_code(words, link, stream):
    """Return a QR code with words beside it, or nothing if it cannot be shown.

    The link is alone in the last line. All of it fits in a window of 80 by 24.
    """
    try:
        if not stream.isatty() or not understands_colors(stream):
            return ""
        size = os.get_terminal_size(stream.fileno())  # Not what COLUMNS claims.
        lines, side = draw(link)
        columns = max(side + GAP + max(map(len, words)), len(link))
        # The next message needs a row, and nothing may scroll away.
        if columns > size.columns or len(lines) + 2 > size.lines:
            return ""
        top = (len(lines) - len(words)) // 2
        for number, word in enumerate(words, top):
            lines[number] += " " * GAP + word
        text = "\n".join([*lines, link]) + "\n"
        text.encode(stream.encoding or "ascii")
        return text
    except UnicodeEncodeError:
        return ""
    except Exception as error:
        # The error can contain the link, and with it the code.
        logging.info("Could not draw the QR code (%s)", type(error).__name__)
        return ""


def show(text, words, link):
    """Print a link as a QR code with some words, or only the text."""
    stream = sys.stdout
    if stream is not None:  # There is none without a console.
        text = beside_code(words, link, stream) or text
    say(text)


def say(text):
    """Print a text. The Bot also works if nobody can read it."""
    try:
        print(text, end="", flush=True)
    except (OSError, ValueError) as error:
        logging.info("Could not write to the screen (%s)", type(error).__name__)


@atexit.register
def finish():
    """Drop what still cannot be written, or Python would end with an error."""
    try:
        if sys.stdout is not None:
            sys.stdout.flush()
    except (OSError, ValueError):
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError):
            pass
