"""Choose a local ComfyUI from the host terminal."""

import math
import os
import platform
import re
import socket
import sys
import threading
import time
from contextlib import contextmanager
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
from app.host import setup_layout as layout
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
        if not any(part.lower().endswith(".app") for part in workspace.parts):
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
    lines = list(path_rows(groups, columns))
    if not lines:
        return [suffix]
    if width("".join(lines[-1]) + suffix) > columns:
        last = lines.pop()
        # Keep the port together, with as much of the final path line as fits.
        kept = path_fit(reversed(last[1:]), columns - width(suffix))
        cut = len(last) - kept
        lines.extend((last[:cut], last[cut:]))
    result = ["".join(line) for line in lines]
    result[-1] += suffix
    return result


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
        confirmation=None,
        checking=False,
        checked_path=None,
    ):
        self.selection = (), 0
        super().__init__()
        self.title, self.options, self.tr = tr(title), options, tr
        self.current, self.notes, self.confirmation = current, notes, confirmation
        self.checking, self.checked_path = checking, checked_path
        self.entry = Entry() if entry else None
        self.portrait = layout.Portrait(actor)
        self.presented = self.plain_presented = None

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
            previous = shown[index][0] if shown else None
            index = next(
                (i for i, (key, _) in enumerate(options) if key == previous), 0
            )
            self.selection = options, index

    def watch(self):
        return self.selection, self.entry and self.entry.text, self.portrait.leaving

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
            return ()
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

    def text_confirmation(self, columns):
        confirm = self.confirmation
        yield from full_path(confirm.workspace, columns, f" ({confirm.port})")
        yield (
            self.tr("host_comfy_port")
            + "  "
            + str(confirm.port)
            + "   "
            + self.tr("host_comfy_version", version=confirm.version)
        )
        yield confirm.models
        if confirm.output is not None:
            yield self.tr("host_comfy_output")
            yield from full_path(confirm.output, columns)
        yield self.tr("host_comfy_writes")
        yield from confirm.notes

    def text_frame(self, columns, rows, *, plain=False):
        shown, selected = self.selection
        count = len(shown)
        pairs = self.key_pairs(count)
        if columns < 24 and pairs:
            keys = [pairs[0][0], "Enter / Esc"] if len(pairs) == 3 else ["Enter / Esc"]
        else:
            keys = ["   ".join(f"{key} {label}" for key, label in pairs)]
        footer = [line for text in keys if text for line in wrapped(text, columns)]
        title = list(wrapped(self.title, columns))
        room = max(0, rows - len(title) - len(footer))
        marked = None
        if self.confirmation:
            full = plain and rows >= 22
            if full:
                body = [
                    line
                    for item in self.text_confirmation(columns)
                    for line in wrapped(item, columns, literal=True)
                    if line
                ]
            else:
                confirm = self.confirmation
                version = self.tr("host_comfy_version", version=confirm.version)
                facts = f"{version}   {confirm.models}"
                suffix = f" ({confirm.port})"
                path = list(path_groups(str(home_relative(confirm.workspace))))
                location_lines = (
                    [path_tail(path, columns - width(suffix)) + suffix]
                    if width(suffix) < columns
                    else [path_tail(path, columns), *wrapped(suffix.strip(), columns)]
                )
                body = [
                    *location_lines,
                    *(
                        [facts]
                        if width(facts) <= columns
                        else [
                            shorten(version, columns),
                            shorten(confirm.models, columns),
                        ]
                    ),
                    *(shorten(note, columns) for note in confirm.notes),
                ]
                if confirm.output is not None:
                    body += [
                        self.tr("host_comfy_output"),
                        path_tail(
                            list(path_groups(str(home_relative(confirm.output)))),
                            columns,
                        ),
                    ]
                body.append(
                    shorten(self.tr("host_comfy_writes").rstrip(".。"), columns)
                )
            if room < min(2, len(body)):
                marked = False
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
                for detail in (*self.current_lines(columns), *self.notes)
                for line in wrapped(detail, columns)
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
                options.append(prefix + layout.tail(label, available))
            # In a small terminal keep both the diagnostic and the selected row.
            details = details[: max(0, room - 1)]
            visible = layout.visible_options(count, selected, room - len(details))
            body = [*details, *(options[i] for i in visible)]
            if not plain and selected not in visible:
                marked = False
            elif shown and len(visible) < count:
                marked = shown[selected][0] if visible else False

        if self.confirmation and plain and rows >= 22:
            rows = max(rows, len(title) + len(body) + len(footer))
            room = len(body)
        lines = [*title, *body[:room], *footer]
        if plain:
            self.plain_presented = marked
        else:
            self.presented = marked
        return layout.compact_page(lines, columns, rows)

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
        if self.entry is not None:
            shown = "> " + self.typed(columns - 2)
        elif self.confirmation is not None or self.checking:
            return ""
        else:
            shown = self.tr("host_comfy_selected", number=self.index + 1)
        return readable(shown, shown)

    def draw_confirmation(self, runs):
        confirm = self.confirmation

        def path_at(row, path, shade):
            groups = list(path_groups(str(home_relative(path))))
            cut = path_fit(groups, 42)
            first, rest = "".join(groups[:cut]), groups[cut:]
            runs.extend(
                [(36, row, first, shade), (36, row + 1, path_tail(rest, 42), shade)]
            )

        path_at(6, confirm.workspace, layout.GOLD)
        runs.extend(
            [
                (
                    36,
                    9,
                    self.tr("host_comfy_port") + "  " + str(confirm.port),
                    layout.SECONDARY,
                ),
                (
                    56,
                    9,
                    self.tr(
                        "host_comfy_version", version=layout.tail(confirm.version, 11)
                    ),
                    layout.FOREGROUND,
                ),
                (36, 11, confirm.models, layout.FOREGROUND),
                (36, 17, self.tr("host_comfy_writes"), layout.SUCCESS),
            ]
        )
        if confirm.output is not None:
            runs.append((36, 13, self.tr("host_comfy_output"), layout.SECONDARY))
            path_at(14, confirm.output, layout.FOREGROUND)
        row = 12
        for note in confirm.notes:
            lines = list(wrapped(note, 42))
            if row == 12 and len(lines) > 1:
                row = 18
            if row <= 21 < row + len(lines):
                row = 22
            for line in lines:
                runs.append((36, row, line, layout.SECONDARY))
                row = 18 if row == 12 else row + 1

    def __call__(self, seconds, columns, rows):
        if columns < layout.COLUMNS or rows < layout.ROWS:
            self.portrait.small()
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
            for row, line in enumerate(notes, 15):
                if row == 19:
                    break
                runs.append((36, row, line, layout.ERROR if bad else layout.SECONDARY))
            layout.hints(runs, 36, 19, pairs)
            state = "lost" if bad else "search"
        elif self.confirmation:
            runs.append((36, 4, self.title, layout.ACCENT))
            self.draw_confirmation(runs)
            layout.hints(runs, 36, 21, pairs)
            state = "found"
        else:
            runs.append((36, 4, self.title, layout.ACCENT))
            row = 6
            for detail, shade in [
                *((line, layout.SECONDARY) for line in self.current_lines(42)),
                *((line, layout.ERROR) for line in self.notes),
            ]:
                for line in wrapped(detail, 42):
                    runs.append((36, row, line, shade))
                    row += 1
            start = max(7, row + (row > 6))
            visible = layout.visible_options(len(shown), selected, (22 - start) // 2)
            for row, index in enumerate(visible):
                choice, label = shown[index]
                y = start + 2 * row
                if isinstance(choice, tuple):
                    room = 37 - max(0, len(str(index + 1)) - 2)
                    label, description = location(*choice, room, single=True)[-1], label
                    runs.append((42, y + 1, description, layout.SECONDARY))
                layout.option(pixels, runs, y, index + 1, label, index == selected)
            if shown and len(visible) < len(shown):
                self.presented = shown[selected][0] if visible else False
            layout.hints(runs, 36, 22, pairs)
            state, end = ("lost" if self.notes else "find"), 35
        return self.portrait.draw(state, seconds, 6, end, pixels, runs)

    def handle(self, keys, live, drop):
        if self.entry is not None:
            action = self.entry.feed(keys, back=True, visible=True)
            if action:
                return "" if action == ESC else self.entry.text
            return None
        options = [choice for choice, _ in self.selection[0]]
        drawn = live.drawing
        marked = self.presented if drawn else self.plain_presented
        if self.confirmation:
            try:
                columns, rows = terminal_size(live.stream)
                if rows < 5 or columns < 12:
                    marked = False
            except (AttributeError, OSError, ValueError):
                pass
        for key in keys:
            if key in ("\r", "\n") and (
                marked is False
                or (marked is not None and options[self.index] != marked)
            ):
                continue
            if (result := self.choose([key], options)) is not None:
                return result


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

    def is_workspace(candidate):
        try:
            check_workspace(candidate)
        except (ChoiceError, OSError):
            return False
        return True

    for candidate in (path, path / "ComfyUI"):
        if is_workspace(candidate):
            return candidate
    children = [child for child in path.iterdir() if is_workspace(child)]
    if children:
        return children[0] if len(children) == 1 else None
    return next(
        (parent for parent in list(path.parents)[:2] if is_workspace(parent)), None
    )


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
):
    """Return the updated .env snapshot, or False to go back to language."""

    def tr(key, **values):
        return readable(
            translate(language, key, **values), translate("en", key, **values)
        )

    if external:
        say(tr("host_comfy_external") + "\n")
        return original, None

    default = root / "ComfyUI"
    configured = names_workspace(os.environ.get(DIR))
    problem = None
    if not setup and not revisit:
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
        return run_page(
            Page(title, options, tr, actor=actor, **style), keys, refresh=True
        )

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
            live.start()
        except (OSError, RuntimeError, ValueError):
            say(plain)
            yield
            return
        try:
            yield
        finally:
            screen.portrait.leave(live)
            live.close()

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
        return not default.is_symlink() and (
            not default.exists() or install_marker(default).is_file()
        )

    ambiguous = []
    picker = picker_command()
    note = tr(problem) if problem else ""
    path_error = ()
    while True:
        can_install = installable()
        found, _ = discover()
        found.extend(ambiguous)
        ambiguous = []

        def options():
            items = [("keep", tr("host_comfy_keep"))] if setup else []
            items.extend(
                (pair, tr("host_comfy_use_running")) for pair in dict.fromkeys(found)
            )
            if picker:
                items.append(("folder", tr("host_comfy_folder")))
            items.append(("path", tr("host_comfy_path")))
            if can_install:
                items.append(("new", tr("host_comfy_new")))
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
        if choice == "path":
            notes = [tr("host_comfy_folder_failed")] if picker_error else path_error
            entered = page("host_comfy_paste", tuple, notes=notes, entry=True)
            if not entered:
                continue
        selected_port = port
        running = isinstance(choice, tuple)
        try:
            with notice("host_comfy_checking", entered):
                if running:
                    workspace, selected_port = choice
                elif choice == "new":
                    workspace = default
                else:
                    workspace = entered_workspace(entered, literal=choice == "folder")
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
                if choice != "new":
                    check_workspace(workspace, python=True)
                moved = current.resolve() != workspace.resolve()
                changed = moved or selected_port != port
                if (
                    not running
                    and occupied(selected_port)
                    and not (setup and changed and owns_port())
                ):
                    raise ChoiceError("host_comfy_occupied")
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
            path_error = ()
            summary = []
            if not running and choice != "new":
                summary.append(tr("host_comfy_stopped"))
            summary.append(tr("host_comfy_installs"))
            if running:
                summary.append(tr("host_comfy_args"))
            if setup and moved:
                summary.append(tr("host_comfy_old_images"))
            if not page(
                "host_comfy_confirm",
                lambda: [("yes", tr("host_comfy_yes"))],
                confirmation=Confirmation(
                    workspace, selected_port, version, models, output, summary
                ),
            ):
                continue

            updates = {}
            if moved and (choice != "new" or configured):
                updates[DIR] = str(workspace.resolve())
            if selected_port != port:
                updates[PORT] = selected_port

            def before_replace():
                if updates and not os.access(
                    root / ".env" if original is not None else root, os.W_OK
                ):
                    raise PermissionError
                if choice != "new":
                    check_workspace(workspace, python=True)
                if running and not running_workspace(workspace, selected_port):
                    raise ChoiceError("host_comfy_gone")
                if setup and changed:
                    stop()
                if not running and occupied(selected_port):
                    raise ChoiceError("host_comfy_occupied")
                if choice == "new" and not installable():
                    raise ChoiceError(INVALID)

            if updates:
                saved = write_env(
                    root / ".env", original, updates, before_replace=before_replace
                )
            else:
                before_replace()
                saved = original
            return saved, updates
        except EnvCaseError:
            note = tr("host_comfy_env_case")
        except (ChoiceError, OSError, SetupError) as error:
            key = (
                str(error)
                if isinstance(error, ChoiceError)
                else "host_comfy_save_failed"
            )
            note = tr(key, port=selected_port)
            if key == "host_comfy_python" and can_install:
                note += "\n" + tr("host_comfy_try_new")
            if choice == "path":
                path_error = note.splitlines()
                if key in (INVALID, "host_comfy_missing"):
                    path_error.insert(0, tr("host_comfy_path_invalid"))
