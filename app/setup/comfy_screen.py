"""Choose a local ComfyUI from the host terminal."""

import os
import re
import socket
import sys
import platform
from shlex import split
import threading
import time
from pathlib import Path
from textwrap import wrap

from app.comfy.comfy_launch import (
    LaunchError,
    interpreter,
    names_workspace,
    running_workspaces,
    running_workspace,
)
from app.setup.folder_picker import picked_path, picker_command
from app.host.host_screen import fits
from app.host.live import say, terminal_size, width
from app.setup.setup_host import EnvCaseError, SetupError, install_marker, write_env
from app.setup.token_screen import ESC, Entry, MenuSelection, readable, run_page
from app.translations import translate

DIR, PORT = "COMFYUI_DIR", "COMFYUI_PORT"
INVALID = "host_comfy_invalid"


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


def display(path):
    if path.is_relative_to(Path.home()):
        path = Path("~") / path.relative_to(Path.home())
    return tail(visible(str(path)), 46)


def visible(text):
    return "".join(c for c in text if c.isprintable())


def tail(text, columns):
    if width(text) <= columns:
        return text
    end = ""
    for char in reversed(text):
        if width(char + end) >= columns:
            break
        end = char + end
    return "…" + end


def wrapped(text, columns):
    for line in wrap(text, columns) or [""]:
        while width(line) > columns:
            limit = next(
                i for i in range(1, len(line) + 1) if width(line[:i]) > columns
            )
            yield line[: limit - 1]
            line = line[limit - 1 :]
        yield line


def looks_like_token(text):
    return re.search(r"[0-9]{5,}:", text) is not None


class Page(MenuSelection):
    def __init__(self, lines, options, keys, *, entry=False, selected=None, enlarge=""):
        self.lines, self.options, self.keys = lines, options, keys
        self.selected, self.enlarge = selected, enlarge
        self.fitted = self.small = False
        super().__init__()
        self.entry, self.shown = Entry() if entry else None, ()

    def words(self, *, plain=False):
        if plain:
            options = tuple(self.options())
            # Keep the chosen row when discovery inserts running workspaces.
            if options != self.shown:
                previous = self.shown[self.index][0] if self.shown else None
                self.index = next(
                    (i for i, (key, _) in enumerate(options) if key == previous), 0
                )
                self.shown = options
        return [
            *self.lines,
            *(
                f"{'> ' if i == self.index and not plain else ''}{i + 1}. {label}"
                for i, (_, label) in enumerate(self.shown)
            ),
            *([self.input_line()] if self.entry is not None and not plain else []),
            self.keys,
        ]

    def input_line(self):
        text = self.entry.text
        return "> " + ("*" * len(text) if looks_like_token(text) else text)

    def plain_status(self, columns):
        line = (
            self.input_line()
            if self.entry is not None
            else self.selected(self.index + 1)
        )
        shown = "\n".join(wrapped(line, columns))
        return readable(shown, shown)

    def layout(self, columns, *, plain=False):
        return [
            line
            for word in self.words(plain=plain)
            for paragraph in word.split("\n")
            for line in wrapped(paragraph, columns - 1)
        ]

    @property
    def plain(self):
        try:
            columns = max(4, terminal_size(sys.stdout)[0])
        except OSError:
            columns = 80
        words = "\n".join(self.layout(columns, plain=True)) + "\n"
        return readable(words, words)

    def full_frame(self, columns, rows):
        if columns >= 4:
            words = self.layout(columns)
            if fits(words, columns, rows):
                return words

    def frame(self, seconds, columns, rows):
        words = self.full_frame(columns, rows)
        self.small = words is None
        if words is not None:
            self.fitted = True
        elif self.fitted:
            return (
                list(wrapped(self.enlarge, columns - 1))[:rows] if columns >= 3 else []
            )
        return words

    def handle(self, keys, live, drop):
        if self.fitted and any(key in ("\r", "\n") for key in keys):
            try:
                visible = not self.small and self.full_frame(
                    *terminal_size(live.stream)
                )
            except OSError:
                visible = False
            if not visible:
                keys = [key for key in keys if key not in ("\r", "\n")]
        if self.entry is None:
            return self.choose(keys, [choice for choice, _ in self.shown])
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

    def page(lines, options, *, entry=False):
        screen = Page(
            lines,
            options,
            tr("host_comfy_keys"),
            entry=entry,
            selected=lambda number: tr("host_comfy_selected", number=number),
            enlarge=tr("host_comfy_enlarge"),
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
        return found

    def installable():
        return not default.is_symlink() and (
            not default.exists() or install_marker(default).is_file()
        )

    ambiguous = []
    picker = picker_command()
    note = tr(problem) if problem else ""
    while True:
        can_install = installable()
        found = discover()
        found.extend(ambiguous)
        ambiguous = []

        def options():
            items = [("keep", tr("host_comfy_keep"))] if setup else []
            items.extend(
                (
                    pair,
                    tr("host_comfy_use_running", path=display(pair[0]), port=pair[1]),
                )
                for pair in dict.fromkeys(found)
            )
            if picker:
                items.append(("folder", tr("host_comfy_folder")))
            items.append(("path", tr("host_comfy_path")))
            if can_install:
                items.append(("new", tr("host_comfy_new")))
            if problem:
                items.append(("check", tr("host_comfy_check")))
            return items

        lines = [tr("host_comfy_title")]
        if setup:
            lines.append(tr("host_comfy_current", path=display(current), port=port))
        if note:
            lines.extend(note.splitlines())
        choice = page(lines, options)
        if not choice:
            return False
        if choice == "keep":
            return original, None
        entered = str(current) if choice == "check" else None
        if choice == "folder":
            say(tr("host_comfy_folder_open") + "\n")
            try:
                entered = picked_path(picker, keys[0])
            except (OSError, UnicodeError):
                say(tr("host_comfy_folder_failed") + "\n")
                choice = "path"
            else:
                if entered is None:
                    continue
        if choice == "path":
            entered = page([tr("host_comfy_paste")], tuple, entry=True)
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
                ports = {port for _, port in discover(workspace)}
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
            summary = [
                tr("host_comfy_confirm"),
                display(workspace),
                tr(
                    "host_comfy_version",
                    version=version_at(workspace) or tr("host_comfy_unknown"),
                ),
                tr("host_comfy_count" if exact else "host_comfy_at_least", count=count),
                tr(
                    "host_comfy_running" if running else "host_comfy_stopped",
                    port=selected_port,
                ),
                tr("host_comfy_writes"),
                tr("host_comfy_installs"),
            ]
            if running:
                summary.append(tr("host_comfy_args"))
            if setup and moved:
                summary.append(tr("host_comfy_old_images"))
            if not page(summary, lambda: [("yes", tr("host_comfy_yes"))]):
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
