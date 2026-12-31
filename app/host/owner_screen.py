"""The local owner registration page and its handoff to Bot status."""

import logging
import math
import sys

from app.host import live, setup_layout as layout, still_screen, token_art
from app.host.enter_key import EnterKey
from app.host.host_screen import NEEDED, color, current_actor
from app.host.live import Live, Timed, can_draw, say, text_page, width, wrapped
from app.translations import DEFAULT_LANGUAGE, translate

SUCCESS_SECONDS = 5
QR_X, QR_Y, QR_SIDE = 37, 3, 41
WOOD = (176, 120, 70)
PAPER = (255, 246, 222)
# Near-hand colors in the order of the six available cat coats.
CAT_HANDS = (
    ((206, 112, 44), (255, 240, 220)),
    ((180, 158, 155), (255, 254, 251)),
    ((102, 94, 119), (78, 72, 94)),
    ((98, 104, 122), (236, 238, 244)),
    ((89, 83, 105), (255, 254, 251)),
    ((172, 111, 65), (255, 242, 220)),
)


def desk(character):
    pixels = {}
    layout.fill(pixels, 2, 23, 31, 1, token_art.OAK_LIGHT)
    layout.fill(pixels, 2, 24, 31, 1, WOOD)
    if character.kind == "cat":
        seam, hand = CAT_HANDS[int(character.id.rsplit("-", 1)[1]) - 1]
    elif character.kind == "butler":
        seam, hand = (150, 160, 180), token_art.LIGHT
    else:
        seam, hand = (233, 157, 136), (255, 224, 205)
    layout.rounded(pixels, 4, 21, 5, 4, seam)
    layout.rounded(pixels, 4, 21, 5, 3, hand)
    if character.kind == "cat":
        for x in (5, 7):
            pixels[x, 23] = (240, 150, 160)
    return pixels


def covered_code(action):
    """Clip opaque paper and an empty hourglass over the whole QR print."""
    pixels = token_art.qr_mount(QR_X, QR_Y, QR_SIDE)
    fill = layout.fill
    fill(pixels, QR_X, QR_Y, QR_SIDE, QR_SIDE, PAPER)
    fill(pixels, 37, 3, 41, 2, token_art.OAK_LIGHT)
    fill(pixels, 37, 3, 41, 1, WOOD)
    layout.rounded(pixels, 52, 1, 11, 5, token_art.BROWN)
    layout.rounded(pixels, 53, 1, 9, 4, WOOD)
    fill(pixels, 54, 1, 7, 1, token_art.OAK)
    pixels[57, 3] = layout.GLINT
    for j in range(15):
        radius = max(1, abs(7 - j))
        fill(pixels, 57 - radius, 10 + j, 2 * radius + 1, 1, token_art.PINE)
        fill(pixels, 58 - radius, 10 + j, 2 * radius - 1, 1, layout.ACCENT)
    for j in range(7):
        fill(pixels, 57 - j, 18 + j, 2 * j + 1, 1, layout.GOLD)
    for x, y in ((54, 22), (55, 21), (56, 20), (57, 19)):
        pixels[x, y] = layout.GLINT
    for x in range(54, 61):
        pixels[x, 23] = token_art.OAK_LIGHT
    for j in range(3):
        pixels[54 + j, 12 + j] = token_art.LIGHT
    for y in (8, 24):
        layout.rounded(pixels, 47, y, 21, 4, token_art.BROWN)
        fill(pixels, 48, y, 19, 2, token_art.OAK)
        fill(pixels, 49, y, 17, 1, token_art.OAK_LIGHT)
        for x in (49, 65):
            pixels[x, y + 1] = layout.GLINT
    for j in range(7):
        fill(pixels, 71, 37 + j, 7 - j, 1, layout.GLINT)
        fill(pixels, 78 - j, 37 + j, j, 1, token_art.OAK_LIGHT)

    layout.rounded(pixels, 41, 31, 33, 9, token_art.BROWN)
    layout.rounded(pixels, 41, 30, 33, 9, None)
    x = 57 - (12 + width(action)) // 2
    for y in (32, 37):
        fill(pixels, x + 1, y, 7, 1, layout.GOLD)
    for edge in (x, x + 8):
        fill(pixels, edge, 33, 1, 4, layout.GOLD)
    spans = layout.pixel_spans(pixels)
    spans[17].extend(
        [
            (x + 3, color("Enter", layout.GOLD)),
            (x + 13, color(action, layout.FOREGROUND)),
        ]
    )
    return spans


class OwnerPage:
    def __init__(self, actor, language, username):
        self.actor, self.language = actor, language
        self.bot = "@" + username
        self.scan = None

    def tr(self, key):
        return translate(self.language, "host_" + key)

    def compact(self, items, columns, rows):
        if columns < layout.SMALL_COLUMNS or rows < layout.SMALL_ROWS:
            items = [self.tr("setup_enlarge")]
        return layout.compact_page(items, columns, rows)

    def waiting(self, secret, link, seconds_left, valid, replaced, renew):
        if self.scan is None:
            self.scan = layout.Portrait(self.actor, overlay=desk(self.actor.character))
        try:
            qr = token_art.mounted_code(link, x=QR_X, y=QR_Y, quiet=4, version=4)
        except Exception as error:
            logging.info("Could not draw the QR code (%s)", type(error).__name__)
            qr = None
        cover = covered_code(self.tr("owner_renew"))

        def frame(seconds, columns, rows):
            left = seconds_left()
            last_minute = left <= 60
            countdown = f"{self.tr('owner_time')}  {left // 60:02}:{left % 60:02}"
            note = self.tr("replaced") if replaced else ""
            expired = self.tr("expired")
            quit_hint = self.tr("token_quit")
            if qr is None or columns < layout.COLUMNS or rows < layout.ROWS:
                items = [self.tr("owner")]
                if columns < layout.SMALL_COLUMNS or rows < layout.SMALL_ROWS:
                    return Timed(self.compact(items, columns, rows), math.inf)
                if left:
                    items += [
                        self.tr("owner_open_link"),
                        *wrapped(link, columns, literal=True),
                        self.tr("or_send"),
                        self.bot,
                        secret,
                    ]
                else:
                    items += [expired, self.bot]
                items.append(countdown)
                quit_keys = f"Ctrl+C {quit_hint}"
                if (
                    note
                    and len(text_page([*items, note, quit_keys], columns, rows + 1))
                    <= rows
                ):
                    items.append(note)
                items.append(quit_keys)
                return Timed(self.compact(items, columns, rows), math.inf)

            pixels, runs = {}, []
            layout.header(pixels, runs, 2, 13, 5, self.tr("owner"))
            if left:
                runs += [(2, 15, self.tr("scan"), layout.ACCENT)]
                runs += [(2, 17, self.tr("or_send"), layout.SECONDARY)]
            else:
                runs.append((2, 15, expired, layout.ERROR))
            runs += [
                (2, 16, note, layout.SECONDARY),
                (2, 18, self.bot, layout.FOREGROUND),
                (2, 20, secret if left else "--------", layout.GOLD),
                (18, 20, countdown, layout.ERROR if last_minute else layout.SECONDARY),
            ]
            layout.fill(pixels, 2, 43, 30, 1, layout.RULE)
            layout.fill(pixels, 2, 43, math.ceil(30 * left / valid), 1, layout.ACCENT)
            layout.hints(runs, 2, 23, (("Ctrl+C", quit_hint),))
            return self.scan.draw(
                "scan",
                seconds,
                5,
                35,
                pixels,
                runs,
                row=0,
                height=24,
                spans=qr if left else cover,
                variant=2 if not left else int(last_minute),
            )

        frame.watch = seconds_left
        frame.enter = renew
        return frame

    def linked(self):
        portrait = layout.Portrait(self.actor)
        done, advance = self.tr("done"), self.tr("owner_auto")
        proceed = self.tr("token_continue")

        def frame(seconds, columns, rows):
            if columns < layout.COLUMNS or rows < layout.ROWS:
                return Timed(
                    self.compact(
                        [done, advance, self.bot, f"Enter {proceed}"], columns, rows
                    ),
                    math.inf,
                )
            runs = [
                (3, 1, done, layout.SUCCESS),
                (5 + width(done), 1, advance, layout.SECONDARY),
                (3, 22, self.bot, layout.ACCENT),
            ]
            layout.hints(runs, 46, 22, (("Enter", proceed),))
            return portrait.draw("cheer", seconds, 0, 80, {}, runs, start_loop=True)

        frame.enter = lambda: True
        return frame


class OwnerScreen:
    """Show how to link the Bot while Telegram polling continues."""

    def __init__(self, actor=None, language=DEFAULT_LANGUAGE, *, data):
        self.live, self.actor, self.language = None, actor, language
        self.data = data
        self.shows_code = False
        self.registration_page = None

    def show(self, frame, text):
        if self.live is not None and not self.live.ended:
            self.live.show(frame, text)
        else:
            self.start(frame, text)

    def start(self, frame, text, *, keyboard=None):
        try:
            if self.live is None and can_draw(sys.stdout, NEEDED):
                if live.WINDOWS and keyboard is None and sys.stdin.isatty():
                    keyboard = EnterKey(sys.stdin)
                self.live = Live(
                    sys.stdout,
                    frame,
                    "" if keyboard and not live.WINDOWS else text,
                    keyboard=keyboard,
                )
                try:
                    result = self.live.start()
                    if live.WINDOWS:
                        self.live = result
                except BaseException:
                    self.live = None
                    raise
                if not live.WINDOWS or self.live is not None:
                    return
        except Exception as error:
            logging.info("Could not draw on the screen (%s)", type(error).__name__)
        say(text)

    def waiting(
        self,
        username,
        secret,
        seconds_left,
        valid,
        text,
        link,
        words,
        *,
        replaced,
        renew,
    ):
        if (
            live.WINDOWS
            and self.live is not None
            and self.live.text_only
            and not self.live.ended
        ):
            self.live.show(lambda *_: None, text)
            return
        if not live.draws():
            still_screen.show(text, words, link)
            return
        if self.live is None and not can_draw(sys.stdout, NEEDED):
            say(text)
            return
        self.shows_code = True
        try:
            self.actor = self.actor or current_actor(self.data)
            if (
                self.registration_page is None
                or self.registration_page.bot != "@" + username
            ):
                self.registration_page = OwnerPage(self.actor, self.language, username)
            frame = self.registration_page.waiting(
                secret, link, seconds_left, valid, replaced, renew
            )
        except Exception as error:
            logging.info("Could not draw the QR code (%s)", type(error).__name__)
            if self.live is None or (live.WINDOWS and self.live.ended):
                say(text)
            elif live.WINDOWS:
                self.live.show(lambda *_: None, text)
            else:
                self.give_up()
            return
        if self.live is None:
            self.start(frame, text, keyboard=EnterKey(sys.stdin))
        elif self.live.ended:
            say(text)
        else:
            self.live.show(frame, text if live.WINDOWS else "")

    def linked(self, username, language, steps, *, following=None):
        self.shows_code = False
        page = OwnerPage(self.actor, language, username)
        ready = translate(language, "host_ready", name=page.bot)
        plain = "\n".join([page.tr("done"), "", ready, "", *steps]) + "\n"
        if self.live is None:
            if following is not None:
                say(plain)
                self.show(*following)
        else:
            self.live.show(
                page.linked(), plain, seconds=SUCCESS_SECONDS, then=following
            )

    def give_up(self):
        if self.shows_code and self.live is not None:
            self.live.show(lambda *_: None, "", seconds=0)
        self.shows_code = False

    def close(self):
        if self.live is not None:
            self.live.close()
            self.live = None
