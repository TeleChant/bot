"""The characters on the host's screen, as pictures of 52 by 56 pixels.

characters.json has the pictures of every kind once, as numbers of colors, and only
the colors of each character. A new line of colors is a new character.
"""

import base64
import io
import json
import random
import zlib
from functools import cache

from app.paths import ASSETS

WIDTH, HEIGHT = 52, 56
STATE_OFFSETS = {"scan": 0, "ok": 3, "smile": 4}
STEPS = 4  # Pictures of every state.
FILE = ASSETS / "host" / "characters.json"
CLEAR = "......"
PREVIEW_COLUMNS = 5


class Character:
    def __init__(self, kind, number, pixels, colors):
        self.kind = kind
        self.id = f"{kind}-{number}"
        self.pixels = pixels
        self.colors = [
            None if code == CLEAR else tuple(bytes.fromhex(code))
            for code in (colors[i : i + 6] for i in range(0, len(colors), 6))
        ]

    def picture(self, state, step):
        """Return rows of colors. None is transparent."""
        size = WIDTH * HEIGHT
        start = (STATE_OFFSETS[state] * STEPS + step % STEPS) * size
        if state == "smile" and start >= len(self.pixels):
            start -= STEPS * size  # Characters without a separate smile use OK.
        cells = [self.colors[index] for index in self.pixels[start : start + size]]
        return [cells[i : i + WIDTH] for i in range(0, size, WIDTH)]


@cache
def characters():
    kinds = json.loads(FILE.read_text(encoding="utf-8"))
    found = []
    for kind, entry in kinds.items():
        pixels = zlib.decompress(base64.b64decode(entry["pixels"]))
        found.extend(
            Character(kind, number, pixels, colors)
            for number, colors in enumerate(entry["colors"], 1)
        )
    return tuple(found)


def choose(number=None):
    """Return a character, by chance or by its number."""
    found = characters()
    return random.choice(found) if number is None else found[number]


def character_by_id(choice):
    return next(
        (character for character in characters() if character.id == choice), None
    )


def preview():
    """Render the numbered character catalog as PNG bytes for the private picker."""
    from PIL import Image, ImageDraw, ImageFont

    found = characters()
    columns = PREVIEW_COLUMNS
    rows = (len(found) + columns - 1) // columns
    scale, gap = 4, 12
    art_width, art_height = WIDTH * scale, HEIGHT * scale
    tile_width, tile_height = art_width + 8, art_height + 58
    image = Image.new(
        "RGB",
        (columns * (tile_width + gap) + gap, rows * (tile_height + gap) + gap),
        "#15141c",
    )
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default(size=38)
    except TypeError:  # Pillow 10.0 only has a bitmap default font.
        font = None
    for index, character in enumerate(found):
        row, column = divmod(index, columns)
        left = gap + column * (tile_width + gap)
        top = gap + row * (tile_height + gap)
        center = left + tile_width // 2
        background = (37, 34, 50)
        draw.rounded_rectangle(
            (left, top, left + tile_width - 1, top + tile_height - 1),
            radius=12,
            fill=background,
        )
        sprite = Image.new("RGB", (WIDTH, HEIGHT))
        sprite.putdata(
            [
                cell or background
                for line in character.picture("smile", 0)
                for cell in line
            ]
        )
        image.paste(
            sprite.resize((art_width, art_height), Image.Resampling.NEAREST),
            (center - art_width // 2, top + 8),
        )
        number = str(index + 1)
        baseline = top + art_height + 32
        if font is not None:
            draw.text(
                (center, baseline), number, font=font, anchor="mm", fill="#fff1cc"
            )
        else:
            label = Image.new("L", (len(number) * 6, 12))
            ImageDraw.Draw(label).text((0, 0), number, fill=255)
            label = label.resize(
                (label.width * 3, label.height * 3), Image.Resampling.NEAREST
            )
            left = center - label.width // 2
            upper = baseline - label.height // 2
            image.paste(
                "#fff1cc",
                (left, upper, left + label.width, upper + label.height),
                label,
            )
    with io.BytesIO() as png:
        image.save(png, format="PNG")
        return png.getvalue()
