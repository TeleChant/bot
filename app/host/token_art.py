"""BotFather's narrow phone and QR mount on the token page."""

from app.host import setup_layout as layout
from app.host.host_screen import halves

LIGHT, DARK = (255, 255, 255), (0, 0, 0)
OAK = (214, 160, 100)
OAK_LIGHT = (255, 199, 132)
BROWN = (109, 65, 65)
SKY = (86, 200, 229)
SEA = (57, 131, 169)
PINE = (31, 47, 81)


def qr_mount(x, y, side):
    pixels = {}
    layout.fill(pixels, x - 1, y - 1, side + 2, side + 2, OAK)
    layout.fill(pixels, x - 2, y + side + 1, side + 4, 1, BROWN)
    layout.fill(pixels, x - 2, y + side, side + 4, 1, OAK_LIGHT)
    return pixels


def qr_grid(link, quiet, version=None):
    import segno  # Only here, so that the Bot starts without it.

    made = segno.make(link, error="l", micro=False, version=version)
    side = len(made.matrix) + 2 * quiet
    empty, edge = [LIGHT] * side, [LIGHT] * quiet
    return [
        *([empty] * quiet),
        *(edge + [DARK if bit else LIGHT for bit in row] + edge for row in made.matrix),
        *([empty] * quiet),
    ]


def qr_spans(link):
    grid = qr_grid(link, 2)
    x, y, side = 27, 8, len(grid)
    pixels = qr_mount(x, y, side)
    layout.fill(pixels, x, y, side, side + 1, None)
    spans = layout.pixel_spans(pixels)
    for row, line in enumerate(halves([*grid, [OAK_LIGHT] * side]), y // 2):
        spans[row].append((x + 1, line))
    return spans


def mounted_code(link, x, y, *, quiet, version):
    """Mount the QR in pixel coordinates, including when y is a lower half-cell."""
    grid = qr_grid(link, quiet, version)
    pixels = qr_mount(x, y, len(grid))
    for top, row in enumerate(grid, y):
        for column, shade in enumerate(row, x):
            pixels[column, top] = shade
    return layout.pixel_spans(pixels)


def bot_avatar(
    pixels,
    x,
    y,
    shade,
    *,
    columns=5,
    rows=5,
    face=layout.FOREGROUND,
    shape=layout.circle,
    eye_row=2,
):
    shape(pixels, x, y, columns, rows, shade)
    layout.fill(pixels, x + 1, y + 1, columns - 2, rows - 2, face)
    middle = x + columns // 2
    for eye in (middle - 1, middle + 1):
        pixels[eye, y + eye_row] = PINE


def bot_list(pixels, text, tick=0, *, identity=None):
    wide = identity is not None
    left, right, top = (46, 76, 2) if wide else (59, 77, 5)
    middle = (left + right) // 2
    if wide:
        text(47, top, "×", layout.SECONDARY)
    shape = layout.phone_oval if wide else layout.circle
    bot_avatar(pixels, middle - 2, 2 * top, SEA, rows=4, shape=shape)
    text(middle - 4, top + 2, "BotFather", layout.ACCENT)
    layout.phone_field(text, left + 1, top + 4, right - left - 1, "Search")
    text(left + 1, top + 6, "My bots")

    create = top + 8
    rule = "─" * (right - left - 1)
    if wide:
        text(left, create - 1, "╭" + rule + "╮", layout.RULE)
        text(left, create, "│", layout.RULE)
        text(right, create, "│", layout.RULE)
        text(left + 1, create, "+", layout.SECONDARY)
        text(left + 3, create, "Create a New Bot", layout.SECONDARY)
    else:
        text(left, create - 1, "╭", layout.GOLD)
        for i in range(len(rule)):
            shade = layout.GLINT if i - tick % 16 in (0, 1) else layout.GOLD
            text(left + 1 + i, create - 1, "─", shade)
        text(right, create - 1, "╮", layout.GOLD)
        text(left, create, "│+Create a New Bot│", layout.GOLD)
    text(left, create + 1, "├" + rule + "┤", layout.GOLD)
    for row in range(create + 2, 18 if wide else 17):
        for edge in (left, right):
            text(edge, row, "│", layout.RULE)
    if wide:
        name, username = identity
        text(left, 18, "╰" + rule + "╯", layout.RULE)
        bot_avatar(pixels, 48, 24, SEA, shape=shape)
        text(55, 12, layout.shorten(name, 18), layout.GOLD)
        text(55, 13, layout.shorten(username, 18), layout.GOLD)
        text(74, 13, "›", layout.GOLD)
        text(left + 1, 15, rule, layout.GOLD)
        bot_avatar(
            pixels,
            left + 2,
            32,
            layout.RULE,
            rows=4,
            face=layout.SECONDARY,
            shape=shape,
            eye_row=1,
        )
    else:
        bot_avatar(pixels, left + 2, 31, layout.RULE)
    text(left + 9, 16, "Bot A", layout.SECONDARY)
    text(right - 2, 16, "›", layout.SECONDARY)


def phone_step(step, tick, start):
    pixels, runs = {}, []
    layout.phone_shell(pixels, 58, 7, 21, 31)

    def text(x, row, label, shade=layout.FOREGROUND):
        runs.append((x, row, label, shade))

    def center(row, label, shade=layout.FOREGROUND):
        text(59 + (19 - layout.width(label)) // 2, row, label, shade)

    text(60, 5, "×" if step == 3 else "←", layout.SECONDARY)
    if step in (1, 2):
        center(5, "BotFather", layout.ACCENT)
        layout.fill(pixels, 60, 12, 17, 1, layout.RULE)
    elif step == 5:
        layout.rounded(pixels, 65, 10, 7, 5, SEA)
        layout.fill(pixels, 66, 11, 5, 3, layout.FOREGROUND)
        for x in (67, 69):
            pixels[x, 12] = PINE
        center(8, "My Bot", layout.ACCENT)

    if step == 1:
        plane = (
            "           v",
            "       cvvvv",
            "    ccccwwv",
            "oooocwwwass",
            "  owwaaasss",
            "   aaaassss",
            "    aa sss",
            "    a    s",
        )
        shades = {
            "a": (214, 196, 170),
            "w": (255, 246, 190),
            "s": (255, 246, 222),
            "o": (255, 169, 124),
            "c": (239, 146, 166),
            "v": (157, 131, 202),
        }
        for y, line in enumerate(plane, 14):
            for x, mark in enumerate(line, 63):
                if mark in shades:
                    pixels[x, y] = shades[mark]
        center(11, "Create new bots")
        center(12, "and manage them.")
        layout.phone_button(pixels, runs, 59, 16, 19, start, tick)
    elif step == 2:
        text(70, 8, "/start", layout.SECONDARY)
        text(61, 11, "Manage your")
        text(61, 12, "Telegram bots")
        text(60, 15, "╭", layout.GOLD)
        for i in range(4):
            shade = layout.GLINT if i == tick % 4 else layout.GOLD
            text(61 + i, 15, "─", shade)
        text(65, 15, "╮", layout.GOLD)
        text(60, 16, "│Open│", layout.GOLD)
        text(60, 17, "╰────╯", layout.GOLD)
        layout.phone_field(text, 67, 16, 10, "Message")
    elif step == 3:
        bot_list(pixels, text, tick)
    elif step == 4:
        layout.circle(pixels, 61, 9, 7, 5, SEA)
        layout.fill(pixels, 62, 10, 5, 3, layout.FOREGROUND)
        pixels[64, 11] = PINE
        layout.fill(pixels, 63, 9, 2, 1, layout.FOREGROUND)
        text(69, 5, "New bot", layout.ACCENT)
        text(59, 7, "╭─────────────────╮", layout.RULE)
        text(59, 10, "╰─────────────────╯", layout.RULE)
        text(59, 11, "╭─────────────────╮", layout.RULE)
        text(59, 13, "╰─────────────────╯", layout.RULE)
        for row in (8, 9, 12):
            for edge in (59, 77):
                text(edge, row, "│", layout.RULE)
        text(60, 8, "Bot Name", layout.SECONDARY)
        text(60, 9, "About (Optional)", layout.SECONDARY)
        text(60, 12, "t.me/", layout.SECONDARY)
        text(65, 12, "username_bot")
        layout.phone_button(pixels, runs, 59, 16, 19, "Create Bot", tick)
    else:
        layout.phone_field(text, 60, 11, 17, "1234•••••••••")
        layout.phone_button(pixels, runs, 59, 15, 8, "Copy", tick)
        layout.phone_field(text, 68, 15, 9, "Revoke")
    return pixels, runs
