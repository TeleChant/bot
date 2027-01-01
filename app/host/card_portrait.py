"""The character on the multi-GPU selection page."""

import math
from functools import lru_cache
from time import monotonic

from app.host.host_screen import many_colors
from app.host.live import Timed
from app.host.playback import Actions, HEIGHT, PICTURE, WIDTH
from app.host.setup_layout import compose
from app.paths import ASSETS

CARDS = ASSETS / "host" / "cards.xz"


class Cards(Actions):
    def __init__(self, header, pixels):
        self.inks = header["inks"]
        self.looks = header["looks"]
        self.makers = header["makers"]
        self.clips = header["clips"]
        self.ms = {
            name: header["ms"][name] / 1000
            for name in ("enter", "hold", "swap", "search", "hug")
        }
        self.hug_loop = header["hug_loop"]
        self.pixels = pixels
        count, remainder = divmod(len(pixels), PICTURE)
        if (
            remainder
            or max(pixels) > len(self.inks)
            or any(not 0 < interval <= 1 for interval in self.ms.values())
            or type(self.hug_loop) is not int
            or self.hug_loop < 0
            or any(
                not frames
                or (name.startswith("hug.") and self.hug_loop >= len(frames))
                or any(
                    type(frame) is not int or not 0 <= frame < count for frame in frames
                )
                for clips in self.clips.values()
                for name, frames in clips.items()
            )
        ):
            raise ValueError("Invalid GPU card sheet")

    def palette(self, look, vendors):
        colors = [None]
        for ink in self.inks:
            if isinstance(ink, str):
                color = ink
            elif ink[0] == "look":
                color = look.get(ink[1])  # Other characters use different keys.
            elif ink[0] == "card":
                _, slot, shade = ink
                color = self.makers.get(vendors[slot], self.makers[""])[shade]
            else:
                raise ValueError("Invalid GPU card ink")
            rgb = tuple(bytes.fromhex(color)) if color is not None else None
            if rgb is not None and len(rgb) != 3:
                raise ValueError("Invalid GPU card color")
            colors.append(rgb)
        return colors


load_cards = lru_cache(maxsize=1)(Cards.load)


class CardPortrait:
    def __init__(self, character, cards, selected):
        self.character = character
        self.vendors = tuple(card.vendor for card in cards)
        self.count = min(4, len(cards))
        self.selection = 0, selected, "card", 0
        self.seen = None
        self.transition_end = -math.inf
        self.sheet = None
        self.hidden = False

    def select(self, choice, *, hug=False):
        revision, hand, _, _ = self.selection
        kind = "hug" if hug else "menu" if choice is None else "card"
        self.selection = (
            revision + 1,
            hand if choice is None else choice,
            kind,
            monotonic(),
        )

    def draw(self, seconds, pixels, runs):
        if not many_colors():
            self.hidden = True
            return None
        if self.sheet is None:
            self.sheet = load_cards(CARDS) or False
        sheet = self.sheet
        if not sheet:
            return None
        try:
            return self.frame(sheet, seconds, pixels, runs)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            self.sheet = False
            return None

    def frame(self, sheet, seconds, pixels, runs):
        revision, hand, kind, pressed = self.selection
        slot = min(3, hand)
        count = self.count
        clip_group = (
            self.character.id if self.character.kind == "cat" else self.character.kind
        )
        clips = sheet.clips[clip_group]
        now = monotonic()
        hold = f"hold.{count}.{slot}"
        if revision != self.seen or self.hidden:
            name = hold
            if not self.hidden:
                if kind == "hug":
                    name = f"hug.{count}.{slot}"
                elif self.seen is None and revision == 0 and slot == 0:
                    name = f"enter.{count}"
                elif (
                    kind == "card"
                    # Inputs received during a transition or in a batch settle in hold.
                    and self.seen == revision - 1
                    and pressed >= self.transition_end
                    and slot != self.slot
                ):
                    move = "swap" if slot < 2 else "search"
                    name = f"{move}.{count}.{self.slot}.{slot}"
            self.name, self.began = name, now
            if self.hidden:
                self.transition_end = now
            elif name != hold:
                self.transition_end = (
                    now + len(clips[name]) * sheet.ms[name.split(".")[0]]
                )
            vendors = list(self.vendors[:4]) + [""] * (4 - count)
            if hand >= 4:
                vendors[3] = self.vendors[hand]
            self.colors = sheet.palette(sheet.looks[self.character.id], vendors)
            self.seen, self.slot, self.hidden = revision, slot, False
        if (
            self.name.startswith(("enter.", "swap.", "search."))
            and now >= self.transition_end
        ):
            self.name, self.began = hold, self.transition_end
        frames = clips[self.name]
        phase = self.name.split(".")[0]
        interval = sheet.ms[phase]
        step = max(0, math.floor((now - self.began) / interval + 1e-9))
        start = sheet.hug_loop if phase == "hug" else 0
        index = (
            step
            if step < len(frames)
            else start + (step - start) % (len(frames) - start)
        )
        offset = frames[index] * PICTURE + 6
        grid = [
            [self.colors[value] for value in sheet.pixels[y : y + 36]]
            for y in range(offset, offset + HEIGHT * WIDTH, WIDTH)
        ]
        art = [None, None, *zip(grid[::2], grid[1::2]), None, None]
        return Timed(
            compose(art, pixels, runs),
            seconds + (self.began + (step + 1) * interval - now),
        )
