"""Choose a local ComfyUI from the host terminal."""

import os
import platform
import re
import socket
import sys
import threading
import time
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
from app.host.host_screen import GRAY, GREEN, RED, SHORT, VIOLET, YELLOW, color, fits
from app.host.live import beside, say, terminal_size, width
from app.setup.engine import install_marker
from app.setup.folder_picker import picked_path, picker_command
from app.setup.setting_files import EnvCaseError, write_env
from app.setup.token_screen import (
    ESC,
    TEXT,
    Entry,
    MenuSelection,
    dialogue_box,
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


def display(path):
    return "".join(c for c in str(home_relative(path)) if c.isprintable())


def path_lines(text, columns):
    """Shorten the middle. Wrap a final folder name too wide for one line."""
    if width(text) <= columns:
        return [text]
    end = re.search(r"[/\\]([^/\\]+)$", text.rstrip("/\\"))
    if not end:
        return list(wrapped(text, columns))
    suffix = end[0]
    room = min(columns - width(suffix) - 1, columns // 2)
    prefix = text[: end.start()] or text[:1]
    if room < width(prefix[:3]):
        return [prefix[:3] + "…", *wrapped(end[1], columns)]
    start = ""
    for char in prefix:
        if width(start + char) > room:
            break
        start += char
    return [start + "…" + suffix]


def full_path(path, columns, suffix=""):
    text = "".join(
        c if c.isprintable() else repr(c)[1:-1] for c in str(home_relative(path))
    )
    lines = list(wrapped(text, columns, literal=True))
    if width(lines[-1] + suffix) > columns:
        last = lines.pop()
        # Keep the port together, with as much of the final path line as fits.
        cut = len(last)
        while width(last[cut - 1 :] + suffix) <= columns and cut > 1:
            cut -= 1
        lines.extend((last[:cut], last[cut:]))
    lines[-1] += suffix
    return lines


def location(path, port, columns):
    suffix = f" ({port})" if port else ""
    if width(suffix) + 8 > columns:
        return [*path_lines(display(path), columns), suffix.strip()]
    lines = path_lines(display(path), columns - width(suffix))
    lines[-1] += suffix
    return lines


def wrapped(text, columns, *, literal=False):
    while width(text) > columns:
        used = 0
        for cut, char in enumerate(text, 1):
            used += width(char)
            if used > columns:
                break
        limit = max(1, cut - 1)
        if literal:
            yield text[:limit]
            text = text[limit:]
            continue
        if text[limit - 1].isascii() and text[limit].isascii():
            space = text.rfind(" ", 1, limit + 1)
            limit = space if space > 0 else limit
        # Carry the preceding character over with any closing punctuation.
        while limit > 1 and text[limit:].lstrip()[:1] in CLOSING_PUNCTUATION:
            limit -= 1
        yield text[:limit].rstrip()
        text = text[limit:].lstrip()
    yield text


def looks_like_token(text):
    return re.search(r"[0-9]{5,}:", text) is not None


class Page(MenuSelection):
    def __init__(
        self,
        lines,
        options,
        tr,
        language,
        *,
        actor=None,
        speech="comfy_menu",
        mood="smile",
        search=None,
        entry=False,
    ):
        self.selection = (), 0
        super().__init__()
        self.lines, self.options, self.tr = lines, options, tr
        self.language = language
        self.actor, self.speech, self.mood = actor, speech, mood
        self.search = search
        self.entry = Entry() if entry else None
        self.active = self.small = self.plain_small = False
        # Plain text also refreshes while the graphical page is active.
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

    def details(self, columns, *, plain=False):
        lines = []
        for value, shade in self.lines:
            if isinstance(value, Path):
                words = full_path(value, columns)
            elif isinstance(value, tuple):
                path, port = value
                if self.speech == "comfy_confirm":
                    words = full_path(path, columns, f" ({port})")
                else:
                    words = location(path, port, columns)
            elif isinstance(value, list):
                combined, *separate = value
                words = (
                    [combined]
                    if width(combined) <= columns
                    else [line for word in separate for line in wrapped(word, columns)]
                )
            else:
                words = list(wrapped(value, columns))
            lines.extend(
                color(word, shade) if shade and not plain else word for word in words
            )
        return lines

    def option(self, index, columns, selection, *, plain=False):
        shown, selected_index = selection
        choice, label = shown[index]
        selected = index == selected_index and not plain
        prefix = "" if plain else "> " if selected else "  "
        number = f"{prefix}{index + 1}. "
        indent = " " * width(number)
        first, *more = wrapped(label, columns - len(indent))
        lines = [number + first, *(indent + line for line in more)]
        if selected:
            lines = [color(line, YELLOW) for line in lines]
        if isinstance(choice, tuple):
            lines += [
                indent + (line if plain else color(line, GRAY))
                for line in location(*choice, columns - len(indent))
            ]
        return lines

    def input_lines(self, columns):
        text = self.entry.text
        if looks_like_token(text):
            text = "*" * min(len(text), columns - 2)
        first, *more = path_lines(text, columns - 2)
        return ["> " + first, *("  " + line for line in more)]

    def plain_status(self, columns):
        if self.plain_small:
            return ""
        lines = (
            self.input_lines(max(4, columns))
            if self.entry is not None
            else wrapped(self.tr("host_comfy_selected", number=self.index + 1), columns)
        )
        shown = "\n".join(lines)
        return readable(shown, shown)

    @property
    def instructions(self):
        key = "host_comfy_entry_keys" if self.entry is not None else "host_comfy_keys"
        return self.tr(key)

    @property
    def plain(self):
        try:
            columns, rows = terminal_size(sys.stdout)
        except OSError:
            columns, rows = 80, 24
        columns = max(2, columns - 1)
        self.refresh_options()
        keys = self.instructions
        if self.entry is not None and width(keys) > columns:
            keys = "Enter / Esc"
        footer = list(wrapped(keys, columns))
        status = (
            self.input_lines(max(4, columns))
            if self.entry is not None
            else list(
                wrapped(self.tr("host_comfy_selected", number=self.index + 1), columns)
            )
        )
        lines, self.plain_presented = (
            self.body(
                columns, rows - len(footer) - len(status), self.selection, plain=True
            )
            if columns >= 12
            else (None, None)
        )
        self.plain_small = lines is None
        if self.plain_small:
            lines = list(wrapped(self.tr("host_comfy_enlarge"), columns))[:rows]
        else:
            lines += footer
        words = "\n".join(lines) + "\n"
        return readable(words, words)

    def body(self, columns, rows, selection, *, plain=False):
        shown, selected = selection
        lines = self.details(columns, plain=plain)
        if not shown:
            return (lines if len(lines) <= rows else None), None
        chosen = self.option(selected, columns, selection, plain=plain)
        room = rows - len(lines) - len(chosen) - 1
        if room < 0:
            lines = [line for line in lines if line]
            room = rows - len(lines) - len(chosen) - 1
            if room < 0:
                return None, None
        before, after = [], []
        remaining = len(shown) - 1
        for index in range(selected - 1, -1, -1):
            option = self.option(index, columns, selection, plain=plain)
            if len(option) > room:
                break
            before[:0] = option
            room -= len(option)
            remaining -= 1
        for index in range(selected + 1, len(shown)):
            option = self.option(index, columns, selection, plain=plain)
            if len(option) > room:
                break
            after.extend(option)
            room -= len(option)
            remaining -= 1
        return [*lines, "", *before, *chosen, *after], (
            shown[selected][0] if remaining else None
        )

    def full_frame(self, seconds, columns, rows, *, present=False):
        if columns < 20:
            return None
        box_width = min(columns - 1, 100)
        typed = self.input_lines(box_width - 6) if self.entry is not None else []
        if typed and int(seconds * 2) % 2 == 0:
            typed[-1] += "█"
        typed = [" " + line for line in typed]
        room = rows - 2 - len(typed)
        speech = self.actor.says(self.language, self.speech) if self.actor else ""
        selection = self.selection
        for actor in (self.actor, None) if self.actor else (None,):
            if actor:
                if columns < 80 or room < SHORT:
                    continue
                body, marked = self.body(TEXT, min(room, SHORT), selection)
            else:
                body, marked = self.body(min(79, columns - 1), room, selection)
            if body is None:
                continue
            if actor:
                searching = self.search and self.search.is_alive()
                mood = "scan" if searching and self.mood == "smile" else self.mood
                picture = actor.block(mood, seconds, short=True)
                body = beside(picture, (body, TEXT), gap=1)
            drawn = body + dialogue_box(
                box_width,
                VIOLET,
                speech,
                self.instructions,
                "Enter / Esc",
                typed,
                voice=YELLOW,
            )
            if fits(drawn, columns, rows):
                if present:
                    self.presented = marked
                return drawn

    def frame(self, seconds, columns, rows):
        self.active = True
        words = self.full_frame(seconds, columns, rows, present=True)
        self.small = words is None
        if self.small:
            return (
                list(wrapped(self.tr("host_comfy_enlarge"), columns - 1))[:rows]
                if columns >= 3 and rows
                else [""]
            )
        return words

    def handle(self, keys, live, drop):
        if any(key in ("\r", "\n") for key in keys):
            visible = not self.plain_small
            if self.active:
                try:
                    visible = not self.small and self.full_frame(
                        0, *terminal_size(live.stream)
                    )
                except OSError:
                    visible = False
            if not visible:
                keys = [key for key in keys if key not in ("\r", "\n")]
        if self.entry is None:
            options = [choice for choice, _ in self.selection[0]]
            marked = self.presented if self.active else self.plain_presented
            for key in keys:
                if (
                    key in ("\r", "\n")
                    and marked is not None
                    and options
                    and options[self.index] != marked
                ):
                    continue
                if (result := self.choose([key], options)) is not None:
                    return result
            return None
        action = self.entry.feed(keys, back=True, visible=True)
        if action:
            return "" if action == ESC else self.entry.text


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

    def page(title, options, details=(), **style):
        screen = Page(
            [(tr(title), None), *details], options, tr, language, actor=actor, **style
        )
        return run_page(screen, keys, refresh=True)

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
    while True:
        can_install = installable()
        found, search = discover()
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

        details = []
        if setup:
            details += [(tr("host_comfy_current"), None), ((current, port), GRAY)]
        if note:
            details.extend((line, RED) for line in note.splitlines())
        choice = page(
            "host_comfy_title",
            options,
            details,
            mood="bad" if note else "smile",
            search=search,
        )
        if not choice:
            return False
        if choice == "keep":
            return original, None
        entered = str(current) if choice == "check" else None
        picker_error = False
        if choice == "folder":
            say(tr("host_comfy_folder_open") + "\n")
            try:
                entered = picked_path(picker, keys[0])
            except (OSError, UnicodeError):
                picker_error = True
                choice = "path"
            else:
                if entered is None:
                    continue
        if choice == "path":
            details = [(tr("host_comfy_folder_failed"), RED)] if picker_error else []
            entered = page(
                "host_comfy_paste",
                tuple,
                details,
                entry=True,
                mood="bad" if picker_error else "smile",
            )
            if not entered:
                continue
        selected_port = port
        running = isinstance(choice, tuple)
        try:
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
            summary = [
                ("", None),
                ((workspace, selected_port), None),
                (
                    [
                        tr("host_comfy_version_models", version=version, models=models),
                        tr("host_comfy_version", version=version),
                        models,
                    ],
                    None,
                ),
            ]
            if not running and choice != "new":
                summary.append((tr("host_comfy_stopped"), GRAY))
            summary += [
                ("", None),
                (tr("host_comfy_writes"), GREEN),
                (tr("host_comfy_installs"), GREEN),
            ]
            if output is not None:
                summary += [("", None), (tr("host_comfy_output"), None), (output, None)]
            if running:
                summary.append((tr("host_comfy_args"), GRAY))
            if setup and moved:
                summary.append((tr("host_comfy_old_images"), GRAY))
            if not page(
                "host_comfy_confirm",
                lambda: [("yes", tr("host_comfy_yes"))],
                summary,
                speech="comfy_confirm",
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
