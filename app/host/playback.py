"""Read the action sheet and choose a frame using the caller's clock."""

import json
import math
import random
from dataclasses import dataclass

WIDTH, HEIGHT = 80, 40
PICTURE = WIDTH * HEIGHT
IDLE_SECONDS = 30
RESUME_GAP = 1


@dataclass(frozen=True)
class Segment:
    interval: float
    rows: tuple


@dataclass(frozen=True)
class Frame:
    state: str
    segment: str
    index: int
    picture: int
    until: float


class Actions:
    @classmethod
    def load(cls, path):
        try:
            import lzma  # Not every Python has it.

            with lzma.open(path) as file:
                return cls(json.loads(file.readline()), file.read())
        except Exception:
            return None

    def __init__(self, header, pixels):
        self.steps = header["steps"]
        self.colors = (
            None,
            *(tuple(bytes.fromhex(color)) for color in header["colors"]),
        )
        self.pixels = pixels
        self.states = {
            name: {
                phase: Segment(part["ms"] / 1000, part["frames"])
                for phase, part in parts.items()
            }
            for name, parts in header["states"].items()
        }
        self.idles = tuple(
            name for name in self.states if name == "idle" or name.startswith("idle_")
        )
        self.standing = next(iter(self.states.values()))["in"].rows[0][0]


class Changes(Actions):
    def __init__(self, header, pixels):
        self.inks = header["inks"]
        self.looks = header["looks"]
        self.patterns = header["patterns"]
        self.clips = header["clips"]
        self.interval = header["ms"] / 1000
        self.pixels = pixels
        colors = [ink for ink in self.inks if isinstance(ink, str)]
        colors += [color for look in self.looks.values() for color in look.values()]
        count = len(pixels) // PICTURE
        if (
            not 0 < self.interval <= 1
            or len(pixels) % PICTURE
            or max(pixels) > len(self.inks)
            or any(
                color is not None and len(bytes.fromhex(color)) != 3 for color in colors
            )
            or any(
                type(number) is not int or not 0 <= number < count
                for pictures in self.clips.values()
                for number in pictures
            )
            or max(map(len, self.clips.values())) * self.interval > 10
        ):
            raise ValueError("Invalid character change sheet")

    def clip(self, name, **roles):
        pictures = self.clips[name]
        if not pictures:
            raise ValueError("Invalid character change clip")
        looks = {role: self.looks[choice] for role, choice in roles.items()}
        palette = [None]
        for ink in self.inks:
            if isinstance(ink, str):
                color = ink
            else:
                group, key = ink
                color = looks[group][key] if group in looks else None
            palette.append(tuple(bytes.fromhex(color)) if color is not None else None)
        return pictures, palette

    def between(self, old, new):
        if old.kind == new.kind:
            yield self.clip("girl_dye", old=old.id, new=new.id)
            return
        girl = next(
            (actor.id for actor in (old, new) if actor.kind == "girl"), "girl-3"
        )
        for actor, direction in ((old, "off"), (new, "on")):
            if actor.kind != "girl":
                name = f"{actor.kind}_{direction}"
                if actor.kind == "cat":
                    name += "." + self.patterns[actor.id]
                yield self.clip(name, girl=girl, **{actor.kind: actor.id})


class Playback:
    def __init__(self, actions, choose=random.choice):
        self.actions, self.choose = actions, choose
        self.state = self.segment = self.last = None
        self.until = 0

    def enter(self, target, now, share, *, avoid=None, segment="in", variant=None):
        if target == "idle":
            choices = self.actions.idles
            target = (
                self.choose([name for name in choices if name != avoid] or choices)
                if choices
                else None
            )
        self.state = target if target in self.actions.states else None
        self.segment, self.began, self.entered, self.share = segment, now, now, share
        self.variant = variant

    def frame(
        self,
        snapshot,
        now,
        *,
        leave=False,
        start_loop=False,
        variant=None,
        loop_start=None,
        once=False,
    ):
        """Select a frame. Setup can specify a zero-based row instead of a share.

        An explicit loop start can synchronize a clip with other art. A one-shot
        holds its last frame until the caller changes the pose.
        Return None at the standing pose when the caller wants to swap characters.
        """
        target = snapshot.state
        matches = self.state == target or (
            target == "idle" and self.state in self.actions.idles
        )
        resume = self.interrupted(now)
        self.last = now
        if (
            resume
            or self.state is None
            or (not matches and (start_loop or target == "stop"))
        ):
            if leave:
                return None
            self.enter(
                target,
                now if loop_start is None else loop_start,
                snapshot.share,
                segment="loop" if start_loop else "in",
                variant=variant,
            )
            matches = True
        if self.state is None:
            return self.still(target)

        if matches:
            self.share = snapshot.share
            self.variant = variant
        changing = leave or not matches
        parts = self.actions.states[self.state]
        segment = parts[self.segment]
        duration = segment.interval * len(segment.rows[0])
        end = self.began + duration

        if self.segment == "in" and now >= end:
            self.segment, self.began = ("out", now) if changing else ("loop", end)
        elif self.segment == "loop":
            if changing:
                self.segment, self.began = "out", now
            elif self.rotates_idle():
                if now >= self.idle_end(duration):
                    self.segment, self.began = "out", now
        elif self.segment == "out" and now >= end:
            if leave:
                return None
            avoid = self.state if target == "idle" else None
            self.enter(target, now, snapshot.share, avoid=avoid, variant=variant)
            if self.state is None:
                return self.still(target)
            parts = self.actions.states[self.state]

        segment = parts[self.segment]
        rows = segment.rows
        if len(rows) == 1:
            row = rows[0]
        elif self.variant is not None:
            row = rows[self.variant]
        else:
            row = rows[round((self.share or 0) * (self.actions.steps - 1))]
        step = max(0, math.floor((now - self.began) / segment.interval + 1e-9))
        looping = self.segment == "loop" and not once
        index = step % len(row) if looping else min(step, len(row) - 1)
        if looping:
            changes = next(
                (
                    offset
                    for offset in range(1, len(row))
                    if row[(index + offset) % len(row)] != row[index]
                ),
                math.inf,
            )
            until = self.began + (step + changes) * segment.interval
            if self.rotates_idle():
                until = min(until, self.idle_end(len(row) * segment.interval))
        else:
            next_step = next(
                (
                    offset
                    for offset in range(index + 1, len(row))
                    if row[offset] != row[index]
                ),
                math.inf if once else len(row),
            )
            until = self.began + next_step * segment.interval
        self.until = until
        return Frame(self.state, self.segment, index, row[index], until)

    def interrupted(self, now):
        return self.last is None or now - max(self.last, self.until) > RESUME_GAP

    def still(self, target):
        self.until = math.inf
        return Frame(target, "in", 0, self.actions.standing, self.until)

    def rotates_idle(self):
        return self.state in self.actions.idles and len(self.actions.idles) > 1

    def idle_end(self, duration):
        cycles = max(
            1, math.ceil((self.entered + IDLE_SECONDS - self.began) / duration)
        )
        return self.began + cycles * duration
