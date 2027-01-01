"""Choose a local ComfyUI from the host terminal."""

import logging
import math
import os
import platform
import re
import socket
import sys
import threading
import time
from contextlib import contextmanager
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from shlex import split

from app.comfy.comfy_launch import (
    LaunchError,
    comfy_folders,
    interpreter,
    launch_folders,
    local_json,
    names_workspace,
    running_workspace,
    running_workspaces,
)
from app.comfy.desktop import (
    FOLDER_SETTING,
    OPEN_DESKTOP,
    SETTING,
    DesktopError,
    DesktopSelection,
    desktop_folder,
    node_options,
    running_desktop,
    selection_folders,
)
from app.host import live as host_live
from app.host import setup_layout as layout
from app.host.card_portrait import CardPortrait
from app.host.live import (
    ELLIPSIS,
    Live,
    Timed,
    clusters,
    say,
    shorten,
    terminal_size,
    width,
)
from app.host.live import wrapped as wrap_lines
from app.setup.engine import install_marker
from app.setup import gpu_selection, gpus, portable_git
from app.storage.data_files import data_folder
from app.setup.folder_picker import picked_path, picker_command
from app.setup.setting_files import EnvCaseError, write_env
from app.setup.token_screen import (
    ESC,
    Entry,
    MenuSelection,
    page_can_draw,
    readable,
    run_page,
)
from app.storage.files import SetupError
from app.translations import translate

DIR, PORT = "COMFYUI_DIR", "COMFYUI_PORT"
INVALID = "host_comfy_invalid"
CLOSING_PUNCTUATION = frozenset(".,;:!?%)]}、。，．？！；：％）］｝〉》」』】〕〗〙〛…")


class ChoiceError(Exception):
    """A translated diagnostic for the host menu."""


def check_workspace(workspace, *, python=False, default=False):
    try:
        workspace = workspace.resolve()
    except RuntimeError:
        raise ChoiceError(INVALID) from None
    if default:
        if (workspace / "main.py").is_file() or install_marker(workspace).is_file():
            return
    elif all(
        (workspace / name).is_file() for name in ("main.py", "comfyui_version.py")
    ):
        if not python:
            return
        try:
            interpreter(workspace, platform.system(), {})
            return
        except LaunchError:
            pass
        raise ChoiceError("host_comfy_python")
    workspace.stat()
    raise ChoiceError(INVALID)


def home_relative(path):
    home = Path.home()
    return Path("~") / path.relative_to(home) if path.is_relative_to(home) else path


def escaped(text):
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in text)


def path_groups(text):
    """Keep printable graphemes and each displayed escape together."""
    for visible, chars in groupby(text, str.isprintable):
        if visible:
            yield from clusters("".join(chars))
        else:
            yield from map(escaped, chars)


def path_fit(groups, columns):
    count = 0
    for group in groups:
        columns -= width(group)
        if columns < 0:
            break
        count += 1
    return count


def path_rows(groups, columns):
    row, used = [], 0
    for group in groups:
        size = width(group)
        if size > columns:
            continue
        if used + size > columns:
            yield row
            row, used = [], 0
        row.append(group)
        used += size
    if row:
        yield row


def path_tail(groups, columns):
    if columns < 1:
        return ""
    if path_fit(groups, columns) == len(groups):
        return "".join(groups)
    count = path_fit(reversed(groups), columns - 1)
    return ELLIPSIS + "".join(groups[len(groups) - count :])


def path_lines(text, columns):
    """Shorten the middle, keeping escape codes and the folder name intact."""
    if columns < 1:
        return [""]
    if width(shown := escaped(text)) <= columns:
        return [shown]
    end = re.search(r"[/\\][^/\\]+$", text.rstrip("/\\"))
    if not end:
        return [
            "".join(row) for row in path_rows(list(path_groups(text)), columns)
        ] or [""]
    suffix = escaped(end[0])
    prefix = list(path_groups(text[: end.start()])) or [suffix[0]]
    room = min(columns - width(suffix) - 1, columns // 2)
    cut = path_fit(prefix, room)
    if cut < min(3, len(prefix)):
        cut = path_fit(prefix[:3], columns - 1)
        head = "".join(prefix[:cut]) + ELLIPSIS
        return [
            head,
            *(
                "".join(row)
                for row in path_rows(list(path_groups(end[0][1:])), columns)
            ),
        ]
    return ["".join(prefix[:cut]) + ELLIPSIS + suffix]


def full_path(path, columns, suffix=""):
    groups = list(path_groups(str(home_relative(path))))
    lines = ["".join(row) for row in path_rows(groups, columns)]
    if not lines:
        return [suffix]
    if width(lines[-1] + suffix) > columns:
        lines.append(suffix.strip())
    else:
        lines[-1] += suffix
    return lines


def location(path, port, columns, *, single=False):
    text = str(home_relative(path))
    suffix = f" ({port})" if port else ""
    if width(suffix) >= columns or (not single and width(suffix) + 8 > columns):
        return [*path_lines(text, columns), suffix.strip()]
    room = columns - width(suffix)
    lines = path_lines(text, room)
    if single and len(lines) > 1:
        lines = [path_tail(list(path_groups(text)), room)]
    lines[-1] += suffix
    return lines


def wrapped(text, columns, *, literal=False):
    # Carry the preceding character over with any closing punctuation.
    yield from wrap_lines(
        text, columns, words=None, literal=literal, closing=CLOSING_PUNCTUATION
    )


def looks_like_token(text):
    return re.search(r"[0-9]{5,}:", text) is not None


@dataclass
class Confirmation:
    workspace: Path
    port: str
    version: str
    models: str
    output: Path | None
    notes: list
    gpu: Callable[[int], str] | None = None
    unavailable: tuple[Callable[[int], str], ...] = ()
    gpu_note: str = ""
    desktop: DesktopSelection | None = None


class Page(MenuSelection):
    def __init__(
        self,
        title,
        options,
        tr,
        *,
        actor=None,
        current=None,
        notes=(),
        entry=False,
        initial="",
        confirmation=None,
        checking=False,
        checked_path=None,
        prompt=None,
        gpu_page=False,
        cards=(),
        selected_gpu=0,
        space_before_notes=False,
        pending=None,
    ):
        self.selection = (), 0
        super().__init__()
        self.title, self.options, self.tr = tr(title), options, tr
        self.current, self.notes, self.confirmation = current, notes, confirmation
        self.prompt = prompt
        self.gpu_page, self.pending = gpu_page, pending
        self.space_before_notes = space_before_notes
        self.checking, self.checked_path = checking, checked_path
        self.entry = Entry() if entry else None
        if self.entry is not None:
            self.entry.text = initial
        self.portrait = layout.Portrait(actor)
        self.cards = (
            CardPortrait(actor.character, cards, selected_gpu)
            if actor is not None and len(cards) >= 2
            else None
        )
        self.selected_gpu = selected_gpu if cards else None
        self.hug = False
        self.presented = self.plain_presented = None
        self.plain_too_small = False

    @property
    def index(self):
        return self.selection[1]

    @index.setter
    def index(self, index):
        self.selection = self.selection[0], index

    def refresh_options(self):
        options = tuple(self.options())
        shown, index = self.selection
        if options != shown:
            # Keep the chosen row when discovery inserts running workspaces.
            previous = shown[index][0] if shown else self.selected_gpu
            index = next(
                (i for i, (key, _) in enumerate(options) if key == previous), 0
            )
            self.selection = options, index

    def watch(self):
        return (
            self.selection,
            self.entry and self.entry.text,
            self.portrait.leaving,
            self.cards and self.cards.selection,
        )

    def typed(self, columns):
        text = self.entry.text if self.entry is not None else self.checked_path
        return (
            "*" * min(len(text), columns)
            if looks_like_token(text)
            else path_tail(list(path_groups(text)), columns)
        )

    def key_pairs(self, count):
        back = ("Esc", self.tr("host_setup_back"))
        if self.checking:
            return (back,) if self.pending is not None else ()
        if self.entry is not None:
            return ("Enter", self.tr("host_setup_check")), back
        if self.confirmation is not None:
            return ("Enter", self.tr("host_comfy_yes")), back
        numbers = "1" if count == 1 else f"1–{count}"
        return (
            (f"↑↓ / {numbers}", self.tr("host_setup_select")),
            ("Enter", self.tr("host_setup_confirm")),
            back,
        )

    def current_lines(self, columns):
        if self.current:
            yield self.tr("host_comfy_current")
            yield from location(*self.current, columns)

    def small_confirmation(self, columns, room):
        """Leave out details, but never a part of a location. None if it cannot fit."""
        confirm = self.confirmation
        place = full_path(confirm.workspace, columns, f" ({confirm.port})")
        paths = []
        if confirm.desktop is not None:
            paths.extend(
                (
                    ("host_comfy_desktop_base", confirm.desktop.base),
                    ("host_comfy_desktop_user", confirm.desktop.user),
                    ("host_comfy_desktop_input", confirm.desktop.input),
                )
            )
        if confirm.output is not None:
            paths.append(("host_comfy_output", confirm.output))
        output = [
            line
            for label, path in paths
            for line in (*wrapped(self.tr(label), columns), *full_path(path, columns))
        ]
        room -= len(place) + len(output)
        if (
            room < 0
            or width(place[-1]) > columns
            or any(
                width(group) > columns
                for path in (confirm.workspace, *(path for _, path in paths))
                for group in path_groups(str(path))
            )
        ):
            return None
        version = self.tr("host_comfy_version", version=confirm.version)
        facts = []
        if confirm.gpu is not None:
            gpu_lines = [confirm.gpu(columns)]
            if confirm.gpu_note:
                gpu_lines.extend(wrapped(confirm.gpu_note, columns))
            if len(gpu_lines) > room:
                return None
            facts.extend(gpu_lines)
            room -= len(gpu_lines)
        items = (version, confirm.models, *confirm.notes)
        for item in items:
            lines = list(wrapped(item, columns))
            if len(lines) <= room:
                facts += lines
                room -= len(lines)
        end = list(wrapped(self.tr("host_comfy_writes"), columns))
        end = end if len(end) <= room else []
        unavailable = [line(columns) for line in confirm.unavailable[: room - len(end)]]
        return [*place, *facts, *output, *end, *unavailable]

    def text_frame(self, columns, rows, *, plain=False):
        # Plain output leaves the last row and column free.
        too_small = not self.checking and (
            columns + plain < layout.SMALL_COLUMNS or rows + plain < layout.SMALL_ROWS
        )
        if plain:
            self.plain_too_small = too_small
        if too_small:
            if plain:
                self.plain_presented = False
            else:
                self.presented = False
            return layout.compact_page((self.tr("host_setup_enlarge"),), columns, rows)

        shown, selected = self.selection
        count = len(shown)
        pairs = self.key_pairs(count)
        keys = "   ".join(f"{key} {label}" for key, label in pairs)
        footer = list(wrapped(keys, columns)) if keys else []
        title = list(wrapped(self.title, columns))
        room = max(0, rows - len(title) - len(footer))
        marked = gap = None
        enlarge = list(wrapped(self.tr("host_setup_enlarge"), columns))
        if self.confirmation:
            body = self.small_confirmation(columns, room)
            if body is None:
                body, marked = enlarge, False
        elif self.entry is not None or self.checking:
            content = (
                "> " + self.typed(columns - 2)
                if self.checked_path is not None
                or (not plain and self.entry is not None)
                else ""
            )
            notes = [line for note in self.notes for line in wrapped(note, columns)]
            guide = (
                list(wrapped(self.tr("host_comfy_path_guide"), columns))
                if self.entry
                else []
            )
            body = [line for line in (content, *notes, *guide) if line]
        else:
            details = [
                line
                for detail in (
                    *self.current_lines(columns),
                    *((self.prompt,) if self.prompt else ()),
                    *self.notes,
                )
                for line in (
                    [detail(columns)] if callable(detail) else wrapped(detail, columns)
                )
            ]
            options = []
            for index, (choice, label) in enumerate(shown):
                prefix = (
                    "" if plain else "> " if index == selected else "  "
                ) + f"{index + 1}. "
                available = columns - len(prefix)
                if isinstance(choice, tuple):
                    lead = (
                        label + " " if plain and available >= width(label) + 17 else ""
                    )
                    path_room = available - width(lead)
                    label = lead + location(*choice, max(1, path_room), single=True)[-1]
                if callable(label):
                    label = label(available)
                options.append(
                    prefix
                    + (
                        shorten(label, available)
                        if self.gpu_page
                        else layout.tail(label, available)
                    )
                )
            # In a small terminal keep both the diagnostic and the selected row.
            spaced = self.gpu_page and details and room >= 3
            if spaced:
                details.insert(0, "")
            hidden = len(details) > max(0, room - 1)
            details = details[: max(0, room - 1)]
            visible = layout.visible_options(count, selected, room - len(details))
            choices = [options[i] for i in visible]
            if spaced and choices:
                gap = len(title) + len(choices)
            body = [*choices, *details] if self.gpu_page else [*details, *choices]
            if shown and selected not in visible:
                marked = False
            elif shown and len(visible) < count:
                marked = shown[selected][0] if visible else False
            if hidden and shown and shown[selected][0] == "keep":
                marked = False  # The location to keep cannot be seen.
                body = [*enlarge, *(options[i] for i in visible)]

        lines = [*title, *body[:room], *footer]
        if plain:
            self.plain_presented = marked
        else:
            self.presented = marked
        frame = layout.compact_page(lines, columns, rows)
        if gap is not None:
            frame.insert(gap, "")
            frame.pop()
        return frame

    @property
    def plain(self):
        try:
            columns, rows = terminal_size(sys.stdout)
        except OSError:
            columns, rows = 80, 24
        width = max(2, columns - 1)
        lines = self.text_frame(width, max(1, rows - 1), plain=True)
        words = "\n".join(lines).rstrip() + "\n"
        return readable(words, words)

    def plain_status(self, columns):
        if self.plain_too_small:
            return ""
        if self.entry is not None:
            shown = "> " + self.typed(columns - 2)
        elif self.confirmation is not None or self.checking:
            return ""
        else:
            shown = self.tr("host_comfy_selected", number=self.index + 1)
        return readable(shown, shown)

    def confirmation_rows(self):
        """Place both complete locations beside the character. None without room."""
        confirm = self.confirmation
        if confirm.desktop is not None:
            lines = self.small_confirmation(42, 15)
            if lines is None:
                return None
            return [
                (36, row, line, layout.SECONDARY) for row, line in enumerate(lines, 6)
            ]
        place = full_path(confirm.workspace, 42)
        output = full_path(confirm.output, 42) if confirm.output is not None else []
        if confirm.gpu is not None:
            info = (
                self.tr("host_comfy_port") + "  " + str(confirm.port),
                self.tr("host_comfy_version", version=confirm.version),
                confirm.models,
            )
            notes = (self.tr("host_comfy_writes"), *confirm.notes)
            lines = [
                *place,
                *(line for detail in info for line in wrapped(detail, 42)),
                confirm.gpu(42),
                *(wrapped(confirm.gpu_note, 42) if confirm.gpu_note else ()),
                *(
                    [*wrapped(self.tr("host_comfy_output"), 42), *output]
                    if output
                    else []
                ),
                *(line for note in notes for line in wrapped(note, 42)),
            ]
            if len(lines) > 15 or any(width(line) > 42 for line in (*place, *output)):
                return None
            lines.extend(line(42) for line in confirm.unavailable[: 15 - len(lines)])
            return [
                (36, row, line, layout.SECONDARY) for row, line in enumerate(lines, 6)
            ]
        port = (36, self.tr("host_comfy_port") + "  " + str(confirm.port))
        version = layout.tail(confirm.version, 11)
        version = (56, self.tr("host_comfy_version", version=version))
        notes = [list(wrapped(note, 42)) for note in confirm.notes]
        extra = max(0, len(place) - 2), max(0, len(output) - 2)
        # Long locations take the empty rows first.
        ports = 9 + extra[0]
        models = 11 if extra == (0, 0) else ports + 1
        first = notes.pop(0) if notes and len(notes[0]) == 1 else []
        label = models + 1 + (len(first) or not any(extra))
        writes = label + 1 + max(2 if not any(extra) else 0, len(output))
        writes += not any(extra)
        rest = [line for note in notes for line in note]
        if writes + len(rest) > 20 + (not any(extra)):
            return None
        rows = [
            *((36, 6 + n, line, layout.GOLD) for n, line in enumerate(place)),
            (port[0], ports, port[1], layout.SECONDARY),
            (version[0], ports, version[1], layout.FOREGROUND),
            (36, models, confirm.models, layout.FOREGROUND),
            *((36, models + 1, line, layout.SECONDARY) for line in first),
            (36, writes, self.tr("host_comfy_writes"), layout.SUCCESS),
            *(
                (36, writes + 1 + n + (writes + 1 + n >= 21), line, layout.SECONDARY)
                for n, line in enumerate(rest)
            ),
        ]
        if output:
            rows.append((36, label, self.tr("host_comfy_output"), layout.SECONDARY))
            rows.extend(
                (36, label + 1 + n, line, layout.FOREGROUND)
                for n, line in enumerate(output)
            )
        return rows

    def __call__(self, seconds, columns, rows):
        details = self.confirmation_rows() if self.confirmation else ()
        if columns < layout.COLUMNS or rows < layout.ROWS or details is None:
            self.portrait.small()
            if self.cards:
                self.cards.hidden = True
            return Timed(self.text_frame(columns, rows), math.inf)
        pixels, runs = {}, []
        layout.header(pixels, runs, 36, 2, 2, "ComfyUI")
        shown, selected = self.selection
        pairs = self.key_pairs(len(shown))
        self.presented = None
        end = 36
        if self.entry is not None or self.checking:
            title, *description = wrapped(self.title, 42)
            runs.append((36, 6, title, layout.ACCENT))
            for row, line in enumerate(description, 8):
                runs.append((36, row, line, layout.SECONDARY))
            if self.entry is not None:
                runs.append((36, 8, self.tr("host_comfy_path_guide"), layout.SECONDARY))
            bad = bool(self.notes) and not self.checking
            if self.entry is not None or self.checked_path is not None:
                layout.field(
                    runs,
                    35,
                    11,
                    43,
                    self.tr("host_comfy_path_label"),
                    self.typed(43 - 7),
                    layout.ERROR if bad else layout.ACCENT,
                    cursor=not self.checking,
                )
            notes = (line for note in self.notes for line in wrapped(note, 42))
            for row, line in zip((15, 16, 17, 18, 20, 21, 22, 23), notes):
                runs.append((36, row, line, layout.ERROR if bad else layout.SECONDARY))
            layout.hints(runs, 36, 19, pairs)
            state = "lost" if bad else "search"
        elif self.confirmation:
            runs.append((36, 4, self.title, layout.ACCENT))
            runs.extend(details)
            layout.hints(runs, 36, 21, pairs)
            state = "found"
        else:
            runs.append((36, 4, self.title, layout.ACCENT))
            row = 6
            details = [
                *((line, layout.SECONDARY) for line in self.current_lines(42)),
                *(((self.prompt, layout.SECONDARY),) if self.prompt else ()),
                *((line, layout.ERROR) for line in self.notes),
            ]
            for detail, shade in details if not self.gpu_page else ():
                for line in wrapped(detail, 42):
                    runs.append((36, row, line, shade))
                    row += 1
            start = max(7, row + (row > 6))
            capacity = (22 - start) // 2
            if self.gpu_page and details:
                capacity = min(capacity, 4)
            visible = layout.visible_options(len(shown), selected, capacity)
            for row, index in enumerate(visible):
                choice, label = shown[index]
                y = start + 2 * row
                if isinstance(choice, tuple):
                    extra = len(str(index + 1)) - 1
                    room = 37 - extra
                    label, description = location(*choice, room, single=True)[-1], label
                    runs.append((42 + extra, y + 1, description, layout.SECONDARY))
                if callable(label):
                    label = label(36)
                layout.option(
                    pixels,
                    runs,
                    y,
                    index + 1,
                    shorten(label, 36) if self.gpu_page else label,
                    index == selected,
                )
            if self.gpu_page:
                notes = (
                    line
                    for detail, _ in details
                    for line in (
                        [detail(42)] if callable(detail) else wrapped(detail, 42)
                    )
                )
                notes_start = start + 2 * len(visible) + self.space_before_notes
                for y, line in zip(range(notes_start, 22), notes):
                    runs.append((36, y, line, layout.SECONDARY))
            if shown and len(visible) < len(shown):
                self.presented = shown[selected][0] if visible else False
            layout.hints(runs, 36, 22, pairs)
            state, end = (
                "found" if self.prompt else "lost" if self.notes else "find"
            ), 35
        if self.cards and (frame := self.cards.draw(seconds, pixels, runs)):
            return frame
        return self.portrait.draw(state, seconds, 6, end, pixels, runs)

    def finish_gpu(self, read, live):
        if not self.cards.sheet:
            self.portrait.leave(live)
        elif (
            self.hug
            and live.drawing
            and not self.cards.hidden
            and layout.can_choose(live)
        ):
            self.cards.select(self.index, hug=True)
            live.wake.set()
            keys = read(0.8)
            if "\x03" in keys:
                raise KeyboardInterrupt
            if "\x04" in keys:
                raise SystemExit("The terminal was closed.")

    def handle(self, keys, live, drop):
        if self.pending is not None:
            if ESC in keys:
                return ""
            return self.pending.result() if self.pending.done() else None
        can_choose = layout.can_choose(live)
        if self.entry is not None:
            if not can_choose:
                keys = (key for key in keys if key not in ("\r", "\n"))
            action = self.entry.feed(keys, back=True, visible=True)
            if action:
                return "" if action == ESC else self.entry.text
            return None
        options = [choice for choice, _ in self.selection[0]]
        drawn = live.drawing
        marked = self.presented if drawn else self.plain_presented
        animated = drawn and self.cards and self.cards.sheet and not self.cards.hidden
        if not can_choose:
            marked = False
        for position, key in enumerate(keys):
            if key in ("\r", "\n") and (
                marked is False
                or (
                    marked is not None
                    and options[self.index] != marked
                    and not (animated and isinstance(options[self.index], int))
                )
            ):
                continue
            previous = self.index
            if (result := self.choose([key], options)) is not None:
                self.hug = isinstance(result, int) and position == len(keys) - 1
                return result
            if self.cards and self.index != previous:
                choice = options[self.index]
                self.cards.select(choice if isinstance(choice, int) else None)


def path_spellings(text):
    """Try the literal path first, then terminal quotes or macOS drag escapes."""
    yield text
    text = text.strip()
    yield text
    if text[:1] in ("'", '"') and text[-1:] == text[:1]:
        yield text[1:-1]
    if os.name != "nt" and not re.match(r"^(?:[A-Za-z]:|\\\\)", text):
        try:
            fields = split(text)
        except ValueError:
            fields = []
        if len(fields) == 1:
            yield fields[0]


def workspace_at(path):
    path.stat()  # Let missing and inaccessible paths reach their diagnostics.
    if not path.is_dir():
        return None
    if not os.access(path, os.R_OK | os.X_OK):
        raise PermissionError

    if desktop_folder(path):
        raise ChoiceError(OPEN_DESKTOP)

    def is_workspace(candidate):
        try:
            check_workspace(candidate)
        except (ChoiceError, OSError):
            return False
        return True

    candidate = next((p for p in (path, path / "ComfyUI") if is_workspace(p)), None)
    if candidate is None:
        children = [child for child in path.iterdir() if is_workspace(child)]
        if children:
            candidate = children[0] if len(children) == 1 else None
        else:
            candidate = next(
                (p for p in list(path.parents)[:2] if is_workspace(p)), None
            )
    if (
        candidate is not None
        and candidate != path
        and desktop_folder(candidate.resolve())
    ):
        raise ChoiceError(OPEN_DESKTOP)
    return candidate


def entered_workspace(text, *, literal=False):
    if not literal and looks_like_token(text):
        raise ChoiceError("host_comfy_token_in_path")
    error = INVALID
    for spelling in (text,) if literal else path_spellings(text):
        try:
            path = Path(spelling)
            if not literal:
                path = path.expanduser()
            if not path.is_absolute():
                continue
            path = path.resolve()
            if candidate := workspace_at(path):
                return candidate
            error = INVALID
        except FileNotFoundError:
            error = "host_comfy_missing"
        except (OSError, ValueError, RuntimeError):
            error = "host_comfy_access"
    raise ChoiceError(error)


def occupied(port):
    # Check only the configured port, without sending any application data.
    with socket.socket() as sock:
        sock.settimeout(0.35)
        try:
            return sock.connect_ex(("127.0.0.1", int(port))) == 0
        except OSError:
            return False


def checkpoint_count(workspace):
    count = [0]
    deadline = time.monotonic() + 2

    def scan():
        for _, _, files in os.walk(workspace / "models/checkpoints"):
            for name in files:
                if time.monotonic() >= deadline:
                    return False
                if Path(name).suffix.lower() in {
                    ".ckpt",
                    ".pt",
                    ".pth",
                    ".bin",
                    ".safetensors",
                    ".pkl",
                    ".sft",
                }:
                    count[0] += 1
        return time.monotonic() < deadline

    complete = []
    worker = threading.Thread(target=lambda: complete.append(scan()), daemon=True)
    worker.start()
    worker.join(max(0, deadline - time.monotonic()))
    return count[0], bool(complete and complete[0])


def version_at(workspace):
    try:
        path = workspace / "comfyui_version.py"
        if not path.is_file():
            return None
        with path.open(encoding="utf-8") as file:
            match = re.search(
                r"""(?m)^\s*__version__\s*=\s*['"]([0-9A-Za-z.+_-]+)['"]""",
                file.read(8192),
            )
            return match[1] if match else None
    except (OSError, UnicodeError):
        return None


def running_output(workspace, port):
    """Report an output folder only when the running instance supplies usable args."""
    try:
        args = local_json(port, "/system_stats", timeout=2)["system"]["argv"]
        if not isinstance(args, list) or not args or not args[0]:
            return None
        if not all(isinstance(arg, str) and "\0" not in arg for arg in args):
            return None
        if args[0].startswith("-"):
            return None
        return comfy_folders(workspace, args[1:], strict=True)[1]
    except (KeyError, TypeError, ValueError, OSError, RuntimeError):
        return None


def download_git(package, destination, read, tr):
    percent = -5
    try:

        def progress(size):
            nonlocal percent
            if any(key in (ESC, "\x03") for key in read(0)):
                raise portable_git.GitCancelled
            shown = size * 100 // package.size
            if shown >= percent + 5 or (shown == 100 and percent != 100):
                percent = shown
                say(tr("host_git_progress", percent=shown) + "\n")

        portable_git.download(package, destination, progress)
    except (portable_git.GitCancelled, KeyboardInterrupt):
        return tr("host_git_cancelled")
    except portable_git.GitDownloadError as error:
        return tr(error.key, detail=" ".join(str(error).split())[:250])
    return ""


def check_gpus(tr, keys, actor, query):
    result = Future()

    def scan():
        try:
            result.set_result(query())
        except Exception as error:
            result.set_exception(error)

    threading.Thread(target=scan, daemon=True).start()
    return run_page(
        Page("gpu_checking", tuple, tr, actor=actor, checking=True, pending=result),
        keys,
        key_timeout=lambda _: 0.1,
    )


def gpu_line(card, tr, language, key=None):
    def label(columns):
        room = columns - width(tr(key, name="")) if key else columns
        name = card.label(language, columns=room)
        return tr(key, name=name) if key else name

    return label


def choose_gpu(
    page, tr, language, data, query, *, installing=False, override=(False, None)
):
    while (result := query()) != "":
        usable = result.usable
        overridden = len(usable) >= 2 and override[0]
        style = {}
        if installing and len(usable) == 1:
            return result, usable[0]
        if installing and overridden and gpus.installation_vendor(usable, override[1]):
            return result, None
        notes = gpu_selection.result_notes(result, tr, language)
        title = "gpu_title"
        if len(usable) < 2:
            key = "gpu_single" if usable else gpu_selection.result_text(result)
            if key == "gpu_unsupported" and gpu_selection.needs_linux_driver_hint(
                result
            ):
                key = "gpu_driver"
            options = [("retry", tr("gpu_retry"))] if not usable else []
            notes[:0] = [tr(key), *(gpu_line(card, tr, language) for card in usable)]
        elif overridden and not installing:
            options = [("retry", tr("gpu_retry"))]
            notes[:0] = [
                tr("gpu_overridden"),
                *(gpu_line(card, tr, language) for card in usable),
            ]
        else:
            title = "gpu_choose_backend" if overridden else "gpu_choose"
            if overridden:
                notes.insert(0, tr("gpu_overridden"))
            saved = None if overridden else gpus.read_choice(data)
            options = []
            selected = 0
            for index, card in enumerate(usable):
                key = "gpu_selected" if saved and saved.matches(card) else None
                if key:
                    selected = index
                options.append((index, gpu_line(card, tr, language, key)))
            options.append(("retry", tr("gpu_retry")))
            style = dict(cards=usable, selected_gpu=selected)
        options.append(("back", tr("host_setup_back")))
        choice = page(
            title,
            lambda: options,
            notes=notes,
            gpu_page=True,
            space_before_notes=len(usable) == 1,
            **style,
        )
        if isinstance(choice, int):
            return result, usable[choice]
        if choice != "retry":
            break
    return None


def choose_comfy(
    root,
    current,
    port,
    language,
    keys,
    original,
    *,
    setup,
    external,
    revisit,
    stop,
    owns_port,
    actor=None,
    launch_args=(),
    has_token=False,
    data=None,
):
    """Return the updated .env snapshot, or False to go back to language."""

    def tr(key, **values):
        return readable(
            translate(language, key, **values), translate("en", key, **values)
        )

    if external:
        if not has_token:
            say(tr("host_comfy_external") + "\n")
        return original, None

    data = data or data_folder(root)
    gpu_supported = platform.system() in {"Windows", "Linux"}
    default = root / "ComfyUI"
    configured = names_workspace(os.environ.get(DIR))
    current_desktop = os.environ.get(SETTING) == "1" or desktop_folder(current)
    problem = None
    if not setup and not revisit and current_desktop:
        if os.environ.get(SETTING) == "1" and selection_folders(
            os.environ.get(FOLDER_SETTING), current, port
        ):
            return original, None
        problem = OPEN_DESKTOP
    elif not setup and not revisit:
        try:
            check_workspace(current if configured else default, default=not configured)
            return original, None
        except FileNotFoundError:
            problem = "host_comfy_missing" if configured else None
        except OSError:
            problem = "host_comfy_access" if configured else None
        except ChoiceError as error:
            problem = str(error) if configured else None

    def page(title, options, **style):
        screen = Page(title, options, tr, actor=actor, **style)
        finish = screen.finish_gpu if screen.cards else None
        return run_page(screen, keys, refresh=True, finish=finish)

    @contextmanager
    def notice(key, path=None):
        screen = Page(key, tuple, tr, actor=actor, checking=True, checked_path=path)
        plain = screen.plain
        if not page_can_draw():
            say(plain)
            yield
            return
        live = Live(sys.stdout, screen, plain)
        try:
            result = live.start()
            started = not host_live.WINDOWS or result is not None
        except (OSError, RuntimeError, ValueError):
            started = False
        if not started:
            say(plain)
            yield
            return
        try:
            yield
        finally:
            screen.portrait.leave(live)
            live.close()
            keys[1]()

    def discover(workspace=None):
        found = []
        worker = threading.Thread(
            target=running_workspaces,
            args=(time.monotonic() + 3, found, workspace),
            daemon=True,
        )
        worker.start()
        if workspace is not None:
            worker.join(3)
        return found, worker

    def installable():
        return (
            not desktop_folder(default)
            and not default.is_symlink()
            and (not default.exists() or install_marker(default).is_file())
        )

    def gpu_query():
        return gpus.query_gpus(platform.system())

    def pick_gpu(*, installing=False, override=(False, None)):
        return choose_gpu(
            page,
            tr,
            language,
            data,
            lambda: check_gpus(tr, keys, actor, gpu_query),
            installing=installing,
            override=override,
        )

    ambiguous = []
    picker = picker_command()
    note = tr(problem) if problem else ""
    retry = None
    while True:
        if retry is None:
            can_install = installable()
            found, _ = discover()
            found.extend(ambiguous)
            ambiguous = []

            def options():
                items = [("keep", tr("host_comfy_keep"))] if setup else []
                items.extend(
                    (pair, tr("host_comfy_use_running"))
                    for pair in dict.fromkeys(found)
                )
                if picker:
                    items.append(("folder", tr("host_comfy_folder")))
                items.append(("path", tr("host_comfy_path")))
                if can_install:
                    items.append(("new", tr("host_comfy_new")))
                if setup and gpu_supported and not current_desktop:
                    items.append(("gpu", tr("gpu_title")))
                if problem:
                    items.append(("check", tr("host_comfy_check")))
                return items

            choice = page(
                "host_comfy_title",
                options,
                current=(current, port) if setup else None,
                notes=note.splitlines(),
            )
            if not choice:
                return False
            if choice == "gpu":
                if selected := pick_gpu(
                    override=gpu_selection.configured_override(root, launch_args)
                ):
                    result, card = selected
                    notes = []
                    backend = check_gpus(
                        tr,
                        keys,
                        actor,
                        lambda: (
                            gpu_selection.installed_backend(current, launch_args),
                        ),
                    )
                    if not backend:
                        continue
                    if backend[0] and backend[0] != card.vendor:
                        key = "gpu_reinstall"
                    else:
                        try:
                            gpus.remember_choice(data, result, card)
                        except OSError:
                            key = (
                                "gpu_clear_failed"
                                if card.id is None
                                else "gpu_save_failed_setup"
                            )
                        else:
                            key = "gpu_saved" if card.id is not None else "gpu_no_id"
                        if card.id is None and key == "gpu_clear_failed":
                            notes.append(tr("gpu_no_id"))
                    page(
                        "gpu_title",
                        lambda: [("back", tr("host_setup_back"))],
                        notes=[
                            *notes,
                            tr(key),
                            *([tr("gpu_next")] if key == "gpu_saved" else []),
                        ],
                        gpu_page=True,
                    )
                continue
            if choice == "keep":
                return original, None
            entered = str(current) if choice == "check" else None
            picker_error = False
            if choice == "folder":
                try:
                    with notice("host_comfy_folder_open"):
                        entered = picked_path(picker, keys[0])
                except (OSError, UnicodeError):
                    picker_error = True
                    choice = "path"
                else:
                    if entered is None:
                        continue
        else:
            choice, picker_error = "path", False
        if choice == "path":
            initial, notes = retry or ("", ())
            retry = None
            note = ""
            if picker_error:
                notes = [tr("host_comfy_folder_failed")]
            entered = page(
                "host_comfy_paste", tuple, notes=notes, entry=True, initial=initial
            )
            if not entered:
                continue
        selected_port = port
        running = isinstance(choice, tuple)
        desktop = None
        confirmed = False
        selected_gpu = None
        overridden = False
        try:
            if (
                choice == "new"
                and not install_marker(default).exists()
                and gpu_supported
            ):
                override = gpu_selection.configured_override(root, launch_args)
                selected_gpu = pick_gpu(installing=True, override=override)
                if selected_gpu is None:
                    continue
                overridden = override[0] and len(selected_gpu[0].usable) >= 2
            with notice("host_comfy_checking", entered):
                if running:
                    workspace, selected_port = choice
                    if desktop_folder(workspace) or (
                        current_desktop and workspace == current
                    ):
                        desktop = running_desktop(workspace, selected_port)
                elif choice == "new":
                    workspace = default
                else:
                    workspace = entered_workspace(entered, literal=choice == "folder")
                    if current_desktop and workspace.resolve() == current.resolve():
                        raise ChoiceError(OPEN_DESKTOP)
                    matches, _ = discover(workspace)
                    ports = {port for _, port in matches}
                    target = workspace.resolve()
                    ports.update(
                        found_port
                        for place, found_port in list(found)
                        if found_port not in ports
                        and place.resolve() == target
                        and running_workspace(place, found_port)
                    )
                    running = bool(ports)
                    if len(ports) == 1:
                        selected_port = ports.pop()
                    elif ports and port not in ports:
                        ambiguous = [
                            (workspace, found_port) for found_port in sorted(ports)
                        ]
                        raise ChoiceError("host_comfy_multiple")
                if desktop is None and choice != "new":
                    check_workspace(workspace, python=True)
                moved = current.resolve() != workspace.resolve()
                changed = moved or selected_port != port
                if (
                    not running
                    and occupied(selected_port)
                    and not (setup and changed and owns_port())
                ):
                    raise ChoiceError("host_comfy_occupied")
                if desktop is not None:
                    catalog = desktop.catalog()
                    count = len(
                        node_options(catalog, "CheckpointLoaderSimple", "ckpt_name")
                    )
                    exact, output = True, desktop.folders[1]
                else:
                    count, exact = checkpoint_count(workspace)
                    if running:
                        output = running_output(workspace, selected_port)
                    else:
                        start, base, folders = launch_folders(workspace, launch_args)
                        output = (
                            start / folders.output_directory
                            if folders.output_directory
                            else base / "output"
                        )
                models = tr(
                    "host_comfy_count" if exact else "host_comfy_at_least", count=count
                )
                version = version_at(workspace) or tr("host_comfy_unknown")
            note = ""
            summary = []
            gpu = None
            gpu_note = ""
            unavailable = ()
            if selected_gpu:
                result, card = selected_gpu
                if overridden:
                    summary.append(tr("gpu_overridden"))
                else:
                    gpu = gpu_line(card, tr, language, "gpu_using")
                unavailable = tuple(
                    gpu_line(other, tr, language, "gpu_unavailable_short")
                    for other in result.cards
                    if other.reason
                )
                if result.incomplete:
                    summary.append(tr("gpu_partial"))
                if gpu_selection.needs_linux_driver_hint(result):
                    summary.append(tr("gpu_driver_linux"))
                if not overridden and card.id is None and len(result.usable) > 1:
                    gpu_note = tr("gpu_no_id")
                    gpu = gpu_line(card, tr, language, "gpu_line")
            if not running and choice != "new":
                summary.append(tr("host_comfy_stopped"))
            summary.append(
                tr("host_comfy_desktop_writes" if desktop else "host_comfy_installs")
            )
            if running and not desktop:
                summary.append(tr("host_comfy_args"))
            if setup and moved:
                summary.append(tr("host_comfy_old_images"))
            if not page(
                "host_comfy_confirm",
                lambda: [("yes", tr("host_comfy_yes"))],
                confirmation=Confirmation(
                    workspace,
                    selected_port,
                    version,
                    models,
                    output,
                    summary,
                    gpu,
                    unavailable,
                    gpu_note,
                    desktop.selection if desktop else None,
                ),
                gpu_page=selected_gpu is not None,
            ):
                continue

            if choice == "new":
                try:
                    portable_git.check_git(root)
                except portable_git.GitRequired:
                    package = portable_git.package_for()
                    if package is None:
                        command = (
                            portable_git.linux_install_command()
                            if platform.system() == "Linux"
                            else None
                        )
                        note = (
                            tr("host_git_manual_command", command=command)
                            if command
                            else tr("host_git_manual")
                        )
                        continue
                    destination = package.destination(root)
                    decision = page(
                        "host_git_title",
                        lambda: [
                            ("download", tr("host_git_download")),
                            ("back", tr("host_setup_back")),
                        ],
                        prompt=tr(
                            "host_git_offer",
                            size=round(package.size / 1_000_000),
                            path=destination,
                        ),
                    )
                    if decision != "download":
                        continue
                    note = download_git(package, destination, keys[0], tr)
                    if note:
                        continue

            confirmed = True
            updates = {}
            if desktop or (moved and (choice != "new" or configured)):
                updates[DIR] = str(workspace.resolve())
            if desktop or selected_port != port:
                updates[PORT] = selected_port

            if desktop:
                updates[SETTING] = "1"
                updates[FOLDER_SETTING] = desktop.selection.encode()
            elif not desktop and os.environ.get(SETTING) == "1":
                updates[SETTING] = "0"
                updates[FOLDER_SETTING] = ""

            def validate_selection():
                try:
                    if desktop:
                        if desktop.selection.connect().process != desktop.process:
                            raise DesktopError()
                    elif choice != "new":
                        check_workspace(workspace, python=True)
                    if (
                        running
                        and not desktop
                        and not running_workspace(workspace, selected_port)
                    ):
                        raise ChoiceError("host_comfy_gone")
                    if setup and changed and not current_desktop:
                        stop()
                    if not running and occupied(selected_port):
                        raise ChoiceError("host_comfy_occupied")
                    if choice == "new" and not installable():
                        raise ChoiceError(INVALID)
                except OSError as error:
                    if not has_token:
                        raise
                    key = (
                        "host_comfy_missing"
                        if isinstance(error, FileNotFoundError)
                        else "host_comfy_access"
                    )
                    raise ChoiceError(key) from None

            def before_replace():
                if updates and not os.access(
                    root / ".env" if original is not None else root, os.W_OK
                ):
                    raise PermissionError
                validate_selection()

            if updates:
                try:
                    saved = write_env(
                        root / ".env", original, updates, before_replace=before_replace
                    )
                except DesktopError:
                    raise
                except (OSError, SetupError) as error:
                    if desktop or not has_token:
                        raise
                    validate_selection()
                    key = (
                        "host_comfy_env_case"
                        if isinstance(error, EnvCaseError)
                        else "host_comfy_save_failed"
                    )
                    logging.warning("%s", translate("en", key))
                    say(tr(key) + "\n")
                    saved = original
            else:
                before_replace()
                saved = original
            if overridden:
                if selected_gpu[1] is not None:
                    gpus.terminal_install_vendor(data, selected_gpu[1].vendor)
            elif selected_gpu:
                try:
                    gpus.remember_choice(data, *selected_gpu)
                except OSError:
                    key = "gpu_save_failed_setup" if setup else "gpu_save_failed"
                    if selected_gpu[1].id is None:
                        key = "gpu_clear_failed"
                    say(tr(key) + "\n")
            return saved, updates
        except EnvCaseError:
            note = tr("host_comfy_env_case")
        except (ChoiceError, OSError, SetupError) as error:
            key = (
                str(error)
                if isinstance(error, (ChoiceError, DesktopError))
                else "host_comfy_save_failed"
            )
            note = tr(key, port=selected_port)
            if key == "host_comfy_python" and can_install:
                note += "\n" + tr("host_comfy_try_new")
            if (
                choice == "path"
                and not (has_token and confirmed)
                and key
                in (
                    INVALID,
                    "host_comfy_missing",
                    "host_comfy_access",
                )
            ):
                retry = entered, [tr("host_comfy_path_invalid"), *note.splitlines()]
                note = ""
