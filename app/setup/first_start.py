"""Select the host language, resume onboarding, and guard explicit setup."""

import errno
import math
import os
from contextlib import contextmanager

from app.comfy.comfy_launch import rejected_tokens
from app.paths import action_hint, command
from app.storage.data_files import DataFolderError
from app.host import setup_layout as layout
from app.host.host_screen import current_actor
from app.host.live import Timed, say
from app.setup.owner import OWNER_RECORD_ERRORS, read_owner
from app.setup.owner_language import OwnerLanguage
from app.setup.private_screen import ask_private
from app.setup.token_screen import (
    MenuSelection,
    MISSING,
    ask_token,
    keyboard,
    read_env,
    readable,
    run_page,
)
from app.translations import (
    DEFAULT_LANGUAGE,
    LANGUAGES,
    mac_language,
    system_language,
    translate,
)

LOCK_FILE = "bot.lock"


def lock_error(error, path, *, locking=False):
    winerror = getattr(error, "winerror", None) if os.name == "nt" else None
    if winerror in (32, 33) or (
        locking
        and winerror is None
        and error.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)
    ):
        return False
    if locking and (
        winerror in (1, 50, 120)
        or error.errno in (errno.ENOLCK, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS)
    ):
        return None
    raise DataFolderError(
        f"Could not use Bot lock {path.name} ({error.strerror or type(error).__name__}). "
        "Correct it, then start again."
    ) from None


def open_lock_file(path):
    if os.name != "nt":
        return path.open("a+b")

    # The CRT can collapse both sharing and access errors into EACCES.
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create.restype = wintypes.HANDLE
    read_write, share_read_write, open_always = 0xC0000000, 3, 4
    handle = create(str(path), read_write, share_read_write, None, open_always, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except OSError:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise
    return os.fdopen(fd, "r+b")


@contextmanager
def runtime_lock(data):
    """Yield True if held, False if busy, or None if locking is unsupported."""
    path = data / LOCK_FILE
    try:
        data.mkdir(mode=0o700, exist_ok=True)
    except OSError as error:
        raise DataFolderError(
            f"Could not create the Bot lock directory ({error.strerror or type(error).__name__}). "
            "Correct it, then start again."
        ) from None
    try:
        file = open_lock_file(path)
    except OSError as error:
        yield lock_error(error, path)
        return
    # Python opens the file as non-inheritable. Never unlink a lock file that
    # another process might already have opened.
    with file:
        try:
            if os.name == "nt":
                import msvcrt

                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            yield lock_error(error, path, locking=True)
        else:
            yield True


class LanguageScreen(MenuSelection):
    def __init__(self, actor, language=None):
        self.portrait = layout.Portrait(actor)
        preferred = system_language()
        self.codes = (preferred, *(code for code in LANGUAGES if code != preferred))
        super().__init__(self.codes.index(language or preferred))

    @property
    def language(self):
        return self.codes[self.index]

    def options(self, names=LANGUAGES):
        return [f"{number}. {names[code]}" for number, code in enumerate(self.codes, 1)]

    @property
    def plain(self):
        localized = "\n".join(
            [
                translate(self.language, "host_language_title"),
                *self.options(),
                translate(self.language, "host_language_plain"),
                "",
            ]
        )
        english = {
            "en": "English",
            "ja": "Japanese",
            "zh-Hant": "Traditional Chinese",
            "zh-Hans": "Simplified Chinese",
        }
        fallback = "\n".join(
            [
                translate("en", "host_language_title"),
                *self.options(english),
                translate("en", "host_language_plain").replace("–", "-"),
                "",
            ]
        )
        return readable(localized, fallback)

    def watch(self):
        return self.index, self.portrait.leaving

    def __call__(self, seconds, columns, rows):
        language = self.language
        title = translate(language, "host_language_title")
        pairs = (
            ("↑↓ / 1–4", translate(language, "host_setup_select")),
            ("Enter", translate(language, "host_setup_confirm")),
        )
        if columns < layout.COLUMNS or rows < layout.ROWS:
            self.portrait.small()
            footer = "   ".join(f"{key} {label}" for key, label in pairs)
            if columns < layout.SMALL_COLUMNS or rows < layout.SMALL_ROWS:
                items = [translate(language, "host_setup_enlarge")]
            else:
                items = [
                    title,
                    *(
                        ("> " if index == self.index else "  ") + option
                        for index, option in enumerate(self.options())
                    ),
                    footer,
                ]
            lines = layout.compact_page(items, columns, rows)
            return Timed(lines, math.inf)
        pixels = {}
        runs = [(38, 6, title, layout.ACCENT)]
        layout.header(pixels, runs, 38, 3, 1, "TeleChant")
        for index, label in enumerate(LANGUAGES[code] for code in self.codes):
            layout.option(
                pixels, runs, 9 + index * 2, index + 1, label, index == self.index, 5
            )
        layout.hints(runs, 38, 19, pairs)
        return self.portrait.draw("welcome", seconds, 5, 38, pixels, runs)

    def handle(self, keys, live, drop):
        if live is not None and live.drawing and not layout.can_choose(live):
            keys = [key for key in keys if key not in ("\r", "\n")]
        return self.choose(keys, self.codes, back=False)


def ask_language(actor, language, keys):
    return run_page(LanguageScreen(actor, language), keys)


def save_language(languages, owner, language):
    if languages.choose_on_host(owner, language):
        return True
    key = "host_language_save_failed"
    say(readable(translate(language, key), translate(DEFAULT_LANGUAGE, key)) + "\n")
    return False


def saved_host_language(owner_path):
    languages = OwnerLanguage(owner_path)
    try:
        owner = read_owner(owner_path)
    except OWNER_RECORD_ERRORS:
        owner = None
    return languages.read(owner) or languages.host_language() or system_language()


def first_start(
    root, owner_path, token, check, *, interactive, select_comfy, token_saved=None
):
    """Return the token, actor, host language, and language choices for Telegram."""
    languages = OwnerLanguage(owner_path)
    try:
        owner = read_owner(owner_path)
    except OWNER_RECORD_ERRORS:
        if not token:
            raise SystemExit(
                "Restore the Bot owner record before entering a token."
            ) from None
        return token, None, None, languages

    if not interactive and not token:
        raise SystemExit(MISSING)

    if owner is not None and token:
        return token, None, languages.read(owner), languages

    saved = languages.read(owner) if owner is not None else languages.host_language()
    if not interactive or (token and any(owner_path.parent.glob("rooms*.json"))):
        return token, None, saved, languages

    actor = current_actor(owner_path.parent)
    language = saved
    env = root / ".env"
    # A choice that cannot be saved must not keep a configured Bot from starting.
    fixed = bool(token) and (
        env.is_symlink()
        or not os.access(root, os.W_OK)
        or (env.exists() and not os.access(env, os.W_OK))
    )
    if fixed and language is not None:
        return token, actor, language, languages
    original = None if fixed else read_env(env, writable=not token)

    with keyboard() as keys:
        choose_language = language is None
        revisit = False
        while True:
            if choose_language:
                language = ask_language(actor, language, keys)
                save_language(languages, owner, language)
            if fixed:
                break
            selection = select_comfy(
                language,
                keys,
                original,
                actor=actor,
                revisit=revisit,
                has_token=bool(token),
            )
            if selection is False:
                choose_language = True
                continue
            original, updates = selection
            if token:
                break
            revisit = updates is not None
            token, identity = ask_token(
                root,
                check,
                actor=actor,
                language=language,
                back=True,
                keys=keys,
                original=original,
                with_identity=True,
            )
            if token:
                if owner is None:
                    if token_saved is not None:
                        token_saved(token)
                    ask_private(actor, language, identity, keys)
                break
            choose_language = not revisit
    return token, actor, language, languages


def replace_rejected_token(
    root, owner_path, rejected, check, actor, language, token_saved
):
    try:
        new_host = read_owner(owner_path) is None and not any(
            owner_path.parent.glob("rooms*.json")
        )
    except OWNER_RECORD_ERRORS:
        new_host = False
    with keyboard() as keys:
        token, identity = ask_token(
            root,
            check,
            actor=actor,
            language=language,
            keys=keys,
            with_identity=True,
            rejected=rejected,
        )
        rejected_tokens.add(rejected.strip())
        os.environ["TELEGRAM_BOT_TOKEN"] = token
        if new_host:
            token_saved(token)
            ask_private(actor, language, identity, keys)
    return token


def setup_language(owner_path, root, select_comfy):
    try:
        owner = read_owner(owner_path)
    except OWNER_RECORD_ERRORS:
        raise SystemExit(
            f"Restore the Bot owner record before running {action_hint('setup')}."
        ) from None
    languages = OwnerLanguage(owner_path)
    saved = languages.read(owner) if owner is not None else languages.host_language()
    original = read_env(root / ".env", writable=False)
    actor = current_actor(owner_path.parent)
    with keyboard() as keys:
        while True:
            language = ask_language(actor, saved, keys)
            if not save_language(languages, owner, language):
                raise SystemExit(1)
            if (
                select_comfy(language, keys, original, actor=actor, setup=True)
                is not False
            ):
                break
            saved = language
    key = "host_setup_done"
    values = {"command": command()}
    say(
        readable(
            translate(language, key, **values),
            translate(DEFAULT_LANGUAGE, key, **values),
        )
        + "\n"
    )
