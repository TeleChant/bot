"""Optional private-bot setup between saving a token and linking its owner."""

import sys
from bisect import bisect_right
from math import inf
from threading import Lock
from time import monotonic

from app.host import live as terminal
from app.host import private_art
from app.host import setup_layout as layout
from app.host.live import Timed, display_name, shorten, terminal_size, width
from app.setup.token_screen import ARROWS, MenuSelection, readable, run_page
from app.translations import DEFAULT_LANGUAGE, translate

CHOICES = {
    "ask1": ("No", "Hell no", "Yes"),
    "ask2": ("Absolutely sure", "No", "Definitely No"),
}
ENTERS = ("\r", "\n")
REACTIONS = {
    "girl": (14 * 0.1, 16 * 0.1),
    "cat": (12 * 0.14, 14 * 0.14),
    "butler": (12 * 0.12, 15 * 0.12),
}
# Prompt column and row, option pad and first row, then the footer origin.
QUESTIONS = {
    "girl": (44, 6, 9, 10, 20),
    "cat": (45, 5, 10, 9, 19),
    "butler": (45, 6, 10, 9, 19),
}
HANDOFF = 1.0
ENTER_GAP = 1.0  # A held or repeated Enter must not answer the guide.
TIMES = private_art.TIMES


def tr(language, key):
    return translate(language, "host_private_" + key)


def private_step(elapsed):
    cycle = round(elapsed, 9) % TIMES[-1]
    index = bisect_right(TIMES, cycle) - 1
    return index, cycle - TIMES[index]


class PrivateScreen(MenuSelection):
    def __init__(self, actor, language, identity):
        super().__init__()
        self.language = language
        self.kind = actor.character.kind if actor else "girl"
        self.portrait = layout.Portrait(actor)
        username = display_name(identity.username)
        name = display_name(identity.name) or username
        if name == username:
            self.identity = shorten("@" + username, 39)
        else:
            account = shorten("@" + username, 28)
            self.identity = shorten(name, 37 - width(account)) + "  " + account
        self.phone = private_art.Phone(
            language, shorten(name, 22), shorten("@" + username, 22)
        )
        self.lock = Lock()
        self.pose, self.question = "guard", None
        self.started = self.guide_at = monotonic()
        self.paused_guide = 0
        self.tiny_at, self.tiny_time = None, 0
        self.enter_at = self.started  # Enter can still be down from the last page.

    def tr(self, key):
        return tr(self.language, key)

    @staticmethod
    def guide_keys(language):
        return tuple(
            (key, tr(language, label))
            for key, label in (("← →", "steps"), ("Enter", "done"), ("Tab", "skip"))
        )

    @staticmethod
    def question_keys(language):
        return (
            ("↑↓ / 1–3", translate(language, "host_setup_select")),
            ("Enter", translate(language, "host_setup_confirm")),
        )

    def clock(self, tiny):
        now = monotonic()
        if tiny:
            if self.tiny_at is None:
                self.tiny_at = now
            now = self.tiny_at
        elif self.tiny_at is not None:
            self.tiny_time += now - self.tiny_at
            self.tiny_at = None
        return now - self.tiny_time

    def watch(self):
        return self.pose, self.started, self.guide_at, self.index

    def step_text(self, step, language):
        return f"{step + 1}/5 {tr(language, f'step_{step + 1}')}"

    @staticmethod
    def reminders(language):
        return tr(language, "access"), tr(language, "limit")

    def answer_lines(self, language, *, ascii_keys=False):
        mark = "> "
        pairs = self.question_keys(language)
        if ascii_keys:
            pairs = (("1-3", pairs[0][1]), pairs[1])
        status = (
            "   ".join(f"{key} {label}" for key, label in pairs)
            if self.pose == self.question
            else self.reaction(language)
        )
        return [
            tr(language, self.question),
            *(
                f"{mark if index == self.index else '  '}{index + 1}. {label}"
                for index, label in enumerate(CHOICES[self.question])
            ),
            *tr(language, "group_notice").splitlines(),
            status,
        ]

    def reaction(self, language):
        suffix = "no" if self.pose == "ask_no" else "yes"
        return tr(language, f"{self.kind}_{suffix}")

    @property
    def plain(self):
        try:
            columns, rows = terminal_size(sys.stdout)
        except OSError:
            columns, rows = layout.COLUMNS, layout.ROWS
        tiny = columns < layout.SMALL_COLUMNS or rows < layout.SMALL_ROWS

        def message(language, *, ascii_keys=False):
            if tiny:
                enlarge = translate(language, "host_setup_enlarge")
                return "\n".join(layout.compact_page([enlarge], columns, rows)).rstrip()
            if self.pose == "handoff":
                return "\n".join((tr(language, "next"), tr(language, "scan")))
            if self.pose != "guard":
                return "\n".join(self.answer_lines(language, ascii_keys=ascii_keys))
            pairs = self.guide_keys(language)
            if ascii_keys:
                pairs = (("Left/Right", pairs[0][1]), *pairs[1:])
            return "\n".join(
                [
                    tr(language, "title"),
                    *(self.step_text(step, language) for step in range(5)),
                    *self.reminders(language),
                    *(f"{key} {label}" for key, label in pairs),
                ]
            )

        with self.lock:
            self.clock(tiny)
            return (
                readable(
                    message(self.language), message(DEFAULT_LANGUAGE, ascii_keys=True)
                )
                + "\n"
            )

    def compact(self, step, columns, rows):
        if self.pose == "guard":
            items = [
                self.tr("title"),
                self.step_text(step, self.language),
                *self.reminders(self.language),
                *(f"{key} {label}" for key, label in self.guide_keys(self.language)),
            ]
        elif self.pose == "handoff":
            items = [self.tr("next"), self.tr("scan")]
        else:
            items = self.answer_lines(self.language)
        return layout.compact_page(items, columns, rows)

    def __call__(self, seconds, columns, rows):
        tiny = columns < layout.SMALL_COLUMNS or rows < layout.SMALL_ROWS
        with self.lock:
            now = self.clock(tiny)
            if tiny:
                enlarge = translate(self.language, "host_setup_enlarge")
                return Timed(layout.compact_page([enlarge], columns, rows), inf)
            step, age = private_step(max(0, now - self.guide_at))
            until = TIMES[step + 1] - TIMES[step] - age if self.pose == "guard" else inf
            if columns < layout.COLUMNS or rows < layout.ROWS:
                return Timed(self.compact(step, columns, rows), seconds + until)
            return self.draw(seconds, now, step, age, until)

    def draw(self, seconds, now, step, age, until):
        pixels, runs, spans = {}, [], None
        layout.meter(pixels, 2, 1, 4)
        runs.extend(
            [
                (18, 0, self.tr("title"), layout.ACCENT),
                (
                    min(18, 43 - width(self.identity)),
                    1,
                    self.identity,
                    layout.SECONDARY,
                ),
            ]
        )
        guard = self.pose == "guard"
        handoff = self.pose == "handoff"
        phone_overlay = None
        variant = 0
        if guard:
            (spans, phone_runs), change = self.phone.at(step, age)
            runs.extend(phone_runs)
            until = min(until, change - age)
            if self.kind == "cat":
                variant = step
            runs.extend(
                [
                    (2, 21, f"{step + 1}/5", layout.GOLD),
                    (7, 21, self.tr(f"step_{step + 1}"), layout.GOLD),
                    (2, 22, self.tr("access"), layout.FOREGROUND),
                    (2, 23, self.tr("limit"), layout.SECONDARY),
                ]
            )
            for row, pair in enumerate(self.guide_keys(self.language), 21):
                layout.hints(runs, 57, row, (pair,))
        elif handoff:
            tick = min(9, int((now - self.started) * 10 + 1e-9))
            phone_overlay = private_art.pass_phone(tick)
            if tick < 7:
                until = self.started + (tick + 1) / 10 - now
            runs.append((2, 22, self.tr("next"), layout.ACCENT))
            if tick >= 6:
                runs.append((44, 11, self.tr("scan"), layout.SECONDARY))
        else:
            self.answers(pixels, runs)
            if (
                self.kind == "girl"
                and self.pose == "ask_no"
                and self.question == "ask1"
            ):
                variant = 1
        portrait = self.portrait.draw(
            self.pose,
            seconds,
            0,
            44,
            pixels,
            runs,
            row=2,
            half=int(not (guard or handoff)),
            height=37 if guard or handoff else 40,
            spans=spans,
            now=now,
            start_loop=True,
            loop_start=self.started,
            variant=variant,
            once=handoff or self.pose in ("ask_no", "ask_yes"),
            pixel_overlay=phone_overlay,
        )
        return Timed(portrait.lines, min(portrait.until, seconds + until))

    def answers(self, pixels, runs):
        column, row, pad, first, footer = QUESTIONS[self.kind]
        shade = layout.ACCENT if self.question == "ask1" else layout.ERROR
        runs.append((column, row, self.tr(self.question), shade))
        for index, label in enumerate(CHOICES[self.question]):
            layout.option(
                pixels,
                runs,
                first + index * 3,
                index + 1,
                label,
                self.index == index,
                pad,
            )
        if self.pose == self.question:
            select, confirm = self.question_keys(self.language)
            layout.hints(runs, column, footer, (("↑↓", select[1]), confirm))
        else:
            shade = layout.SUCCESS if self.pose == "ask_no" else layout.SECONDARY
            runs.append((column, footer, self.reaction(self.language), shade))
        for row, line in enumerate(self.tr("group_notice").splitlines(), 22):
            runs.append((column, row, line, layout.SECONDARY))

    def enter(self, pose, now):
        self.pose, self.started = pose, now
        if pose in CHOICES:
            self.question = pose
            self.index, self.number = CHOICES[pose].index("No"), ""

    def duration(self):
        if self.pose == "handoff":
            return HANDOFF
        no, yes = REACTIONS[self.kind]
        return {"ask_no": no, "ask_yes": yes}.get(self.pose)

    def key_timeout(self, live):
        with self.lock:
            now = monotonic() - self.tiny_time
            duration = self.duration()
            if duration is not None:
                if self.tiny_at is not None:
                    return 0.2
                left = max(0.01, self.started + duration - now)
                # Without a drawing, only this loop notices a small window.
                return left if live.drawing else min(0.2, left)
            return 0.2 if not live.drawing else None

    def handle(self, keys, live, drop):
        repeated = False
        if any(key in ENTERS for key in keys):
            pressed = monotonic()
            repeated = pressed - self.enter_at < ENTER_GAP
            self.enter_at = pressed
        if not layout.can_choose(live) or (
            (
                live.fd is not None
                or (terminal.WINDOWS and live.thread.ident is not None)
            )
            and live.size is None
            and not live.ended
            and not (terminal.WINDOWS and live.text_only)
        ):
            return None
        with self.lock:
            now = self.clock(False)
            if (duration := self.duration()) is not None:
                if now >= self.started + duration:
                    drop()
                    if self.pose != "ask_no":
                        return True
                    self.guide_at = now - self.paused_guide
                    self.enter("guard", now)
                return None

            for key in keys:
                if self.pose == "guard":
                    if key in ARROWS:
                        step, _ = private_step(now - self.guide_at)
                        step = (step + ARROWS[key]) % 5
                        self.guide_at = now - TIMES[step]
                        self.started = now
                    elif key == "\t" or (key in ENTERS and not repeated):
                        self.paused_guide = now - self.guide_at
                        self.enter("ask1" if key == "\t" else "handoff", now)
                        drop()
                        break
                elif (
                    answer := self.choose((key,), CHOICES[self.question], back=False)
                ) is not None:
                    pose = {"Yes": "ask2", "Absolutely sure": "ask_yes"}.get(
                        answer, "ask_no"
                    )
                    self.enter(pose, now)
                    drop()
                    break


def ask_private(actor, language, identity, keys):
    screen = PrivateScreen(actor, language, identity)
    keys[1]()
    run_page(
        screen,
        keys,
        refresh=True,
        finish=lambda *_: None,
        key_timeout=screen.key_timeout,
    )
    keys[1]()
