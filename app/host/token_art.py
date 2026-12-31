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


def bot_avatar(pixels, x, y, shade):
    layout.circle(pixels, x, y, 5, 5, shade)
    layout.fill(pixels, x + 1, y + 1, 3, 3, layout.FOREGROUND)
    for eye in (x + 1, x + 3):
        pixels[eye, y + 2] = PINE


def bot_list(pixels, text, tick):
    layout.circle(pixels, 66, 10, 5, 4, SEA)
    layout.fill(pixels, 67, 11, 3, 2, layout.FOREGROUND)
    for x in (67, 69):
        pixels[x, 12] = PINE
    text(64, 7, "BotFather", layout.ACCENT)
    for row, border in ((8, "╭───────────────╮"), (10, "╰───────────────╯")):
        text(60, row, border, layout.RULE)
    for edge in (60, 76):
        text(edge, 9, "│", layout.RULE)
    text(65, 9, "Search", layout.SECONDARY)
    text(60, 11, "My bots")
    text(59, 12, "╭", layout.GOLD)
    for i in range(17):
        shade = layout.GLINT if i - tick % 16 in (0, 1) else layout.GOLD
        text(60 + i, 12, "─", shade)
    text(77, 12, "╮", layout.GOLD)
    text(59, 13, "│⊕Create a New Bot│", layout.GOLD)
    text(59, 14, "├─────────────────┤", layout.GOLD)
    for row in (15, 16):
        for edge in (59, 77):
            text(edge, row, "│", layout.RULE)
    bot_avatar(pixels, 61, 31, layout.RULE)
    text(68, 16, "Bot A", layout.SECONDARY)
    text(75, 16, "›", layout.SECONDARY)


def phone_step(step, tick, start):
    pixels, runs = {}, []
    layout.phone_shell(pixels, 58, 7, 21, 31)

    def text(x, row, label, shade=layout.FOREGROUND):
        runs.append((x, row, label, shade))

    def center(row, label, shade=layout.FOREGROUND):
        text(59 + (19 - layout.width(label)) // 2, row, label, shade)

    def fields(x, row, columns, label):
        line = "─" * (columns - 2)
        text(x, row - 1, "╭" + line + "╮", layout.RULE)
        text(x, row, "│", layout.RULE)
        text(x + columns - 1, row, "│", layout.RULE)
        text(x + (columns - layout.width(label)) // 2, row, label, layout.SECONDARY)
        text(x, row + 1, "╰" + line + "╯", layout.RULE)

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
            "           s",
            "       sssss",
            "    sssswws",
            "ssssswwwass",
            "  swwaaasss",
            "   aaaassss",
            "    aa sss",
            "    a    s",
        )
        shades = {"s": SKY, "a": SEA, "w": LIGHT}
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
        fields(67, 16, 10, "Message")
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
        fields(60, 11, 17, "1234•••••••••")
        layout.phone_button(pixels, runs, 59, 15, 8, "Copy", tick)
        fields(68, 15, 9, "Revoke")
    return pixels, runs
