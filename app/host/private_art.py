"""The wide BotFather phone shown during private-bot setup."""

from bisect import bisect_right
from functools import lru_cache
from math import inf

from app.host import setup_layout as layout
from app.host import token_art
from app.translations import translate

TIMES = (0, 3.75, 7.5, 11.25, 16, 20)
CONTROLS = {
    "Open": (69, 10),
    "Bot Settings": (47, 17),
    "Restrict bot usage": (47, 13),
    "switch": (68, 13),
    "Allowed users": (47, 16),
    "contacts": (48, 8),
}
# Only schedule changes that are visible in the phone's terminal cells.
SCROLL = (0.58, 0.77, 0.93, 1.07, 1.23, 1.42)
# The eased knob crosses half-column positions at these times.
KNOB = (3.474392, 3.59, 3.705608)
SWITCH_TAP = (3.18, 3.43, 3.68)
CHANGES = (
    (3.33, 3.63),
    (3.25, 3.5),
    (3.25, 3.42, 3.59),
    (*SCROLL, *sorted((*KNOB, *SWITCH_TAP))),
    (0.8, 1, 1.2, 2, 3.3),
)
FG, SUB, ACCENT = layout.FOREGROUND, layout.SECONDARY, layout.ACCENT
GOLD, RULE, OK = layout.GOLD, layout.RULE, layout.SUCCESS
WHITE, SEA, PINE, SKY = token_art.LIGHT, token_art.SEA, token_art.PINE, token_art.SKY
LILAC, WOOD = (157, 131, 202), (176, 120, 70)


class Phone:
    def __init__(self, language, name, username):
        self.language, self.name, self.username = language, name, username
        self.last = None

    def at(self, step, age):
        changes = CHANGES[step]
        index = bisect_right(changes, round(age, 9))
        since = changes[index - 1] if index else 0
        until = changes[index] if index < len(changes) else inf
        if self.last != (step, index):
            self.drawing = self.frame(step, since)
            self.last = step, index
        return self.drawing, until

    def frame(self, step, age):
        page = PhoneDrawing(self)
        layout.phone_shell(page.pixels, 44, 1, 35, 40, bar_width=7)
        if step == 0:
            page.chats(age)
        elif step == 1:
            token_art.bot_list(
                page.pixels, page.text, identity=(self.name, self.username)
            )
            page.tap(50, 26, age, 3.25, 3.5, TIMES[2] - TIMES[1])
        elif step == 2:
            page.details(age)
        elif step == 4 and age >= 1.2:
            page.contacts(age)
        else:
            page.settings(step, age)
        return layout.pixel_spans(page.pixels), page.runs


class PhoneDrawing:
    def __init__(self, phone):
        self.phone, self.pixels, self.runs = phone, {}, []

    def tr(self, key):
        return translate(self.phone.language, "host_private_" + key)

    def text(self, x, row, label, shade=FG):
        self.runs.append((x, row, label, shade))

    def center(self, row, label, shade=FG):
        self.text(61 - layout.width(label) // 2, row, label, shade)

    def box(self, x, y, columns, rows, shade):
        layout.fill(self.pixels, x, y, columns, rows, shade)

    def person(self, x, y, shade, large=False):
        if large:
            layout.phone_oval(self.pixels, x, y, 7, 7, shade)
            self.box(x + 2, y + 1, 3, 2, WHITE)
            self.pixels[x + 3, y + 3] = WHITE
            self.box(x + 1, y + 4, 5, 1, WHITE)
            self.box(x + 2, y + 5, 3, 1, WHITE)
        else:
            layout.phone_oval(self.pixels, x, y, 5, 5, shade)
            self.box(x + 2, y + 1, 1, 2, FG)
            self.box(x + 1, y + 3, 3, 1, FG)

    def ring(self, x, y, second):
        radius = 2 if second else 1
        for dx, dy in ((radius, 0), (-radius, 0), (0, radius), (0, -1)):
            self.pixels[x + dx, y + dy] = GOLD

    def tap(self, x, y, age, start, spread, end):
        if start <= age < end:
            self.ring(x, y, age >= spread)

    def chats(self, age):
        self.center(2, self.tr("chats"), ACCENT)
        self.box(47, 7, 29, 1, RULE)
        for index, (name, preview) in enumerate(
            (
                ("Friend A", self.tr("tomorrow")),
                ("BotFather", "/start"),
                ("Friend B", self.tr("thanks")),
            )
        ):
            row = 5 + index * 5
            if index == 1:
                token_art.bot_avatar(
                    self.pixels, 47, 2 * row - 1, SEA, shape=layout.phone_oval
                )
                layout.phone_oval(self.pixels, 63, 2 * row - 1, 5, 5, SEA)
                for x, y in ((64, 21), (65, 22), (66, 21), (66, 20)):
                    self.pixels[x, y] = WHITE
            else:
                self.person(47, 2 * row - 1, RULE)
            self.text(53, row, name, FG if index == 1 else SUB)
            self.text(53, row + 1, preview, SUB)
            if index < 2:
                self.text(53, row + 3, "─" * 23, RULE)
        x, row = CONTROLS["Open"]
        pressed = 3.33 <= age < 3.63
        shade = ACCENT if pressed else GOLD
        label = self.tr("open")
        layout.phone_field(
            self.text, x + pressed, row, 8 - 2 * pressed, label, edge=shade, ink=shade
        )

    def details(self, age):
        token_art.bot_avatar(
            self.pixels, 46, 4, RULE, columns=7, face=SUB, shape=layout.rounded
        )
        self.text(55, 2, layout.shorten(self.phone.name, 22), SUB)
        self.text(55, 3, layout.shorten(self.phone.username, 22), SUB)
        layout.phone_field(self.text, 46, 6, 31, "1234" + "•" * 16)
        self.text(50, 8, "Copy", SUB)
        self.text(65, 8, "Revoke", SUB)
        self.text(47, 10, "Settings", ACCENT)
        x, last = CONTROLS["Bot Settings"]
        for index, (label, icon) in enumerate(
            zip(
                ("Edit Info", "Commands", "Mini Apps", "Bot Settings"),
                ("(i)", ">_", "[]", "(*)"),
            )
        ):
            row = last - (3 - index) * 2
            shade = GOLD if row == last else FG
            self.text(
                x + 1 - layout.width(icon) // 2, row, icon, GOLD if row == last else SUB
            )
            self.text(x + 5, row, label, shade)
            self.text(x + 27, row, "›", shade)
        for row in (last - 1, last + 1):
            self.text(x, row, "─" * 29, GOLD)
        if age >= 3.25:
            self.text(69, last, ("·", "•", "·")[bisect_right((3.42, 3.59), age)], GOLD)

    def settings(self, step, age):
        self.text(47, 2, "←", SUB)
        self.center(2, "Bot Settings", ACCENT)
        self.box(47, 7, 29, 1, RULE)
        scroll = len(SCROLL) - bisect_right(SCROLL, age) if step == 3 else 0
        self.box(77, 10 + (6 - scroll) * 4, 1, 4, RULE)
        for row, columns in ((-1, 12), (2, 16)):
            if row + scroll >= 4:
                self.box(48, 2 * (row + scroll) + 1, columns, 1, RULE)
                self.text(74, row + scroll, "›", RULE)
        for row, label in ((5, "Groups and Channels"), (8, "Privacy Policy")):
            self.text(48, row + scroll, label, SUB)
            self.text(74, row + scroll, "›", SUB)
        self.text(47, 10 + scroll, "Access", ACCENT)

        x, top = CONTROLS["Restrict bot usage"]
        other_x, bottom = CONTROLS["Allowed users"]
        top, bottom = top + scroll, bottom + scroll
        for row, edge in ((top - 2, "╭╮"), (bottom + 2, "╰╯")):
            if row <= 18:
                self.text(46, row, edge[0] + "─" * 29 + edge[1], RULE)
        for row in range(top - 1, min(19, bottom + 2)):
            for edge in (46, 76):
                self.text(edge, row, "│", RULE)
        if top <= 18:
            self.text(x + 1, top, "Restrict bot usage", GOLD if step == 3 else FG)
            sx, sy = CONTROLS["switch"]
            sy = 2 * (sy + scroll)
            knob = 3 if step == 4 else bisect_right(KNOB, age)
            on = knob >= 2
            layout.rounded(
                self.pixels, sx - 1, sy - 2, 9, 6 if top < 18 else 5, OK if on else RULE
            )
            layout.rounded(self.pixels, sx + knob, sy - 1, 4, 4, None if on else WHITE)
            if step == 3:
                self.tap(sx + 3, sy, age, *SWITCH_TAP)
        if top + 2 <= 18:
            self.text(48, top + 2, "─" * 27, RULE)
        if bottom <= 18:
            shade = GOLD if step == 4 else FG
            self.text(other_x + 1, bottom, "Allowed users", shade)
            self.text(other_x + 21, bottom, "You  ›", shade)
            if step == 4:
                self.tap(64, 2 * bottom + 1, age, 0.8, 1, 1.2)

    def contacts(self, age):
        self.text(47, 2, "←", SUB)
        self.center(2, self.tr("contacts"), ACCENT)
        count = int(age >= 2) + int(age >= 3.3)
        self.center(4, f"{count}/10", GOLD)
        self.center(5, self.tr("always"), SUB)
        x, first = CONTROLS["contacts"]
        for index, shade in enumerate((SEA, LILAC, WOOD)):
            row = first + index * 4
            y = 2 * row - 2
            self.person(x, y, shade, large=True)
            self.text(x + 9, row, "Friend " + "ABC"[index])
            check = x + 20
            layout.phone_oval(
                self.pixels, check, y, 7, 7, OK if index < count else RULE
            )
            if index < count:
                for dy, start, columns in (
                    (1, 5, 1),
                    (2, 4, 2),
                    (3, 1, 1),
                    (3, 3, 2),
                    (4, 1, 3),
                    (5, 2, 1),
                ):
                    self.box(check + start, y + dy, columns, 1, None)
            else:
                layout.phone_oval(self.pixels, check + 1, y + 1, 5, 5, None)


# The ten handoff frames share their clock with the actor's handoff clip.
PASS = (
    (61, 1, 35, 40),
    (60, 2, 28, 38),
    (60, 3, 22, 36),
    (56, 4, 12, 32),
    (52, 5, 3, 29),
    (44, 7, 6, 22),
    (37, 9, 8, 14),
)


@lru_cache(maxsize=10)
def pass_phone(tick):
    pixels = {}
    if tick < len(PASS):
        center, y, columns, rows = PASS[tick]
        x = center - columns // 2
        layout.rounded(pixels, x, y, columns, rows, SUB)
        if tick < 4:
            from PIL import Image, ImageDraw

            layout.rounded(pixels, x + 1, y + 1, columns - 2, rows - 3, PINE)
            reach = columns // 4
            stroke = Image.new("1", (2 * reach + 3, 7))
            ImageDraw.Draw(stroke).line(((1, 5), (2 * reach + 1, 1)), 1, width=2)
            for dx in range(stroke.width):
                for dy in range(stroke.height):
                    if stroke.getpixel((dx, dy)):
                        pixels[center - reach - 1 + dx, y + rows // 2 - 5 + dy] = SKY
        elif tick >= 5:
            layout.rounded(pixels, x + 1, y + 1, columns - 2, rows - 2, LILAC)
            layout.rounded(pixels, x + 1, y + 1, 3, 4, RULE)
            pixels[x + 2, y + 3] = WHITE
    return pixels
