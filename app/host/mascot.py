"""The characters on the host's screen, as pictures of 52 by 56 pixels.

characters.json has the pictures of every kind once, as numbers of colors, and only
the colors of each character. A new line of colors is a new character.
"""

import base64
import json
import random
import zlib

from app.paths import ASSETS

WIDTH, HEIGHT = 52, 56
STATES = ("scan", "wait", "bad", "ok", "smile")
STEPS = 4  # Pictures of every state.
FILE = ASSETS / "host" / "characters.json"
CLEAR = "......"


class Character:
    def __init__(self, kind, pixels, colors):
        self.kind = kind
        self.pixels = pixels
        self.colors = [
            None if code == CLEAR else tuple(bytes.fromhex(code))
            for code in (colors[i : i + 6] for i in range(0, len(colors), 6))
        ]

    def picture(self, state, step):
        """Return rows of colors. None is transparent."""
        size = WIDTH * HEIGHT
        start = (STATES.index(state) * STEPS + step % STEPS) * size
        if state == "smile" and start >= len(self.pixels):
            start -= STEPS * size  # Characters without a separate smile use OK.
        cells = [self.colors[index] for index in self.pixels[start : start + size]]
        return [cells[i : i + WIDTH] for i in range(0, size, WIDTH)]


def characters():
    kinds = json.loads(FILE.read_text(encoding="utf-8"))
    return [
        Character(kind, zlib.decompress(base64.b64decode(entry["pixels"])), colors)
        for kind, entry in kinds.items()
        for colors in entry["colors"]
    ]


def choose(number=None):
    """Return a character, by chance or by its number."""
    found = characters()
    return random.choice(found) if number is None else found[number]
