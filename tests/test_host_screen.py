import contextlib
import io
import itertools
import logging
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import segno
from segno import consts, encoder

import tests  # noqa: F401  Install the test guard.
from app.comfy import state
from app.host import host_screen, mascot, owner_screen
from app.host.live import CONTROL, extent, parts, redraw
from app.setup import engine, owner, startup_checks
from app.translations import LANGUAGES, translate

CODE = "ABCD2345"
LINK = f"https://t.me/test_bot?start={CODE}"
TEXT = f"Send {CODE}, or open this link:\n{LINK}\n"
COLOR = {"TERM": "xterm-256color", "COLORTERM": "truecolor"}
SIZES = ((80, 24), (100, 30), (120, 30), (140, 34), (200, 60))


def qr_paper(lines):
    """Read the pixels from the two halves of the ANSI cells on the QR paper."""
    grid = []
    for row in lines[1:22]:
        tile = dict(parts(row))[37]  # Includes one column of the mount.
        foreground = background = None
        upper, lower = [], []
        for style, glyph in re.findall(r"\x1b\[([0-9;]+)m|([ ▀▄])", tile):
            if style == "0":
                foreground = background = None
            elif style.startswith("38;2;"):
                foreground = tuple(map(int, style.split(";")[2:]))
            elif style.startswith("48;2;"):
                background = tuple(map(int, style.split(";")[2:]))
            elif glyph:
                upper.append(foreground if glyph == "▀" else background)
                lower.append(foreground if glyph == "▄" else background)
        grid.extend((upper[1:42], lower[1:42]))
    return grid[1:]  # The paper starts at pixel y=3, in the lower half.


def qr_payload(modules):
    """Read the byte segment of an undamaged QR, including its mask and block order."""
    size, version = len(modules), 4
    mask_bits = sum(modules[8][-1 - i] << i for i in range(8)) | sum(
        modules[-7 + i][8] << (i + 8) for i in range(7)
    )
    error, mask = next(
        (error, mask)
        for error in consts.ECC[version]
        for mask in range(8)
        if encoder.calc_format_info(version, error, mask) == mask_bits
    )
    reserved = encoder.make_matrix(size, size)
    encoder.add_finder_patterns(reserved, size, size)
    encoder.add_alignment_patterns(reserved, size, size)
    unmask = encoder.get_data_mask_functions(False)[mask]
    bits = []
    for edge in range(size - 1, 0, -2):
        right = edge - (edge <= 6)
        ys = reversed(range(size)) if edge % 4 == 0 else range(size)
        for y in ys:
            for x in (right, right - 1):
                if reserved[y][x] == 2:
                    bits.append(str(modules[y][x] ^ unmask(y, x)))
    raw = "".join(bits)
    words = iter(raw[i : i + 8] for i in range(0, len(raw), 8))
    lengths = [
        group.num_data
        for group in consts.ECC[version][error]
        for _ in range(group.num_blocks)
    ]
    blocks = [[] for _ in lengths]
    for i in range(max(lengths)):
        for block, length in zip(blocks, lengths):
            if i < length:
                block.append(next(words))
    data = "".join(word for block in blocks for word in block)
    assert data[:4] == "0100"  # Byte mode.
    count = int(data[4:12], 2)
    return bytes(int(data[i : i + 8], 2) for i in range(12, 12 + 8 * count, 8)).decode()


class Screen(io.StringIO):
    def __init__(self, terminal=True, encoding="utf-8"):
        super().__init__()
        self.terminal, self.name = terminal, encoding

    encoding = property(lambda self: self.name)

    def isatty(self):
        return self.terminal

    def fileno(self):
        return 1


class HostScreenTest(unittest.TestCase):
    def setUp(self):
        host_screen.shared_actor.cache_clear()
        self.addCleanup(host_screen.shared_actor.cache_clear)

    @contextlib.contextmanager
    def assertNoCode(self):
        """Fail if the code reaches logging or stderr."""
        errors, logs = io.StringIO(), io.StringIO()
        handler = logging.StreamHandler(logs)
        logging.getLogger().addHandler(handler)
        level = logging.getLogger().level
        logging.getLogger().setLevel(logging.INFO)
        try:
            with contextlib.redirect_stderr(errors):
                yield logs
        finally:
            logging.getLogger().removeHandler(handler)
            logging.getLogger().setLevel(level)
        self.assertNotIn(CODE, errors.getvalue() + logs.getvalue())

    def test_any_failure_leaves_the_text_and_keeps_the_code_out_of_the_log(self):
        failure = ValueError(LINK)
        for target, name in ((segno, "make"), (mascot, "choose")):
            with (
                self.subTest(name=name),
                tempfile.TemporaryDirectory() as folder,
                self.assertNoCode() as logs,
                patch.object(owner_screen.live, "draws", return_value=True),
                patch.object(owner_screen, "can_draw", side_effect=[True, False]),
                patch.object(target, name, side_effect=failure),
                patch.object(owner_screen, "say") as say,
            ):
                owner_screen.OwnerScreen(data=Path(folder)).waiting(
                    "test_bot",
                    CODE,
                    lambda: 1,
                    600,
                    TEXT,
                    LINK,
                    (),
                    replaced=False,
                    renew=lambda: False,
                )
                say.assert_called_once_with(TEXT)
                self.assertIn("ValueError", logs.getvalue())
        with (
            self.assertNoCode(),
            patch.object(owner_screen.live, "draws", return_value=True),
            patch.dict("sys.modules", {"segno": None}),
            patch.object(owner_screen, "say") as say,
        ):
            owner_screen.OwnerScreen(data=Path("unused")).waiting(
                "test_bot",
                CODE,
                lambda: 1,
                600,
                TEXT,
                LINK,
                (),
                replaced=False,
                renew=lambda: False,
            )
            say.assert_called_once_with(TEXT)

        with (
            self.assertNoCode(),
            patch.object(owner_screen.live, "draws", return_value=False),
            patch.object(owner_screen.still_screen, "show") as show,
            patch.object(owner_screen, "say") as say,
        ):
            owner_screen.OwnerScreen(data=Path("unused")).waiting(
                "test_bot",
                CODE,
                lambda: 1,
                600,
                TEXT,
                LINK,
                (),
                replaced=False,
                renew=lambda: False,
            )
            show.assert_called_once_with(TEXT, (), LINK)
            say.assert_not_called()

    def test_each_layout_fits_and_success_leaves_the_next_steps(self):
        name = "a" * 32
        link = f"https://t.me/{name}?start={CODE}"
        for language, size, actor in itertools.product(
            LANGUAGES, ((40, 10), *SIZES), (0, 6, 12, None)
        ):
            with self.subTest(language=language, size=size, actor=actor):
                chosen = host_screen.Actor(actor) if actor is not None else None
                screen = owner_screen.OwnerScreen(chosen, data=Path("unused"))
                screen.live = Mock()
                screen.linked(name, language, ["one", "two"])
                frame, plain = screen.live.show.call_args.args
                played = []
                playback = owner_screen.layout.Playback.frame

                def record(player, *args, **kwargs):
                    result = playback(player, *args, **kwargs)
                    played.append(result)
                    return result

                with patch.object(owner_screen.layout.Playback, "frame", record):
                    success = frame(0, *size).lines
                if chosen and size[0] >= 80 and size[1] >= 24:
                    (first,) = played
                    self.assertEqual(
                        (first.state, first.segment, first.index), ("cheer", "loop", 0)
                    )
                self.assertEqual(screen.live.show.call_args.kwargs["seconds"], 5)
                done = translate(language, "host_done")
                for word in (done, "@" + name, "one", "two"):
                    self.assertIn(word, plain)
                self.assertTrue(plain.endswith("\n"))
                if chosen is None:
                    continue
                page = owner_screen.OwnerPage(chosen, language, name)

                def check(lines, size=size):
                    self.assertLessEqual(len(lines), size[1])
                    for line in lines:
                        self.assertLessEqual(extent(line), size[0])
                        end = 0
                        for position, text in parts(line):
                            self.assertGreater(position, end)
                            end = position - 1 + extent(text)
                    return CONTROL.sub(
                        "",
                        "\n".join(
                            "".join(text for _, text in parts(line)) for line in lines
                        ),
                    )

                self.assertIn(done, check(success))
                self.assertIn(translate(language, "host_owner_auto"), check(success))
                self.assertIn("Enter", check(success))
                self.assertIn(
                    translate(language, "host_token_continue"), check(success)
                )
                for left, replaced in (
                    (600, False),
                    (0, False),
                    (599, True),
                    (0, True),
                ):
                    frame = page.waiting(
                        CODE, link, lambda left=left: left, 600, replaced, None
                    )
                    shown = check(frame(0, *size).lines)
                    self.assertIn("@" + name, shown)
                    self.assertEqual(CODE in shown, bool(left))
                    self.assertEqual("Enter" in shown, not left)
                    self.assertNotIn("Esc", shown)
                    if replaced:
                        self.assertIn(translate(language, "host_replaced"), shown)
                    if left and size == (40, 10):
                        lines = shown.splitlines()
                        self.assertEqual(lines[0], translate(language, "host_owner"))
                        self.assertEqual(
                            lines[1], translate(language, "host_owner_open_link")
                        )
                        self.assertEqual("".join(lines[2:4]), link)
                        self.assertEqual(
                            lines[4:7],
                            [translate(language, "host_or_send"), "@" + name, CODE],
                        )
                        self.assertTrue(
                            lines[7].startswith(translate(language, "host_owner_time"))
                        )
                        self.assertTrue(lines[-1].startswith("Ctrl+C"))
                    if not left and size == (80, 24):
                        expires = translate(language, "host_expired")
                        self.assertLessEqual(extent(expires), 34)
                        self.assertIn(expires, shown.splitlines()[15])

    @patch.dict(os.environ, COLOR)
    def test_owner_qr_decodes_and_stays_fixed_until_covered(self):
        page = owner_screen.OwnerPage(host_screen.Actor(0), "en", "test_bot")
        left = 600
        frame = page.waiting(CODE, LINK, lambda: left, 600, False, None)
        first = frame(0, 80, 24).lines
        paper = qr_paper(first)
        self.assertEqual((len(paper), set(map(len, paper))), (41, {41}))
        self.assertEqual(set(paper[0]), {(255, 255, 255)})
        self.assertEqual(set(paper[-1]), {(255, 255, 255)})
        modules = [
            [int(cell == (0, 0, 0)) for cell in row[4:-4]] for row in paper[4:-4]
        ]
        self.assertEqual(qr_payload(modules), LINK)
        left -= 1
        changed = frame(1, 80, 24).lines
        self.assertEqual(qr_paper(changed), paper)
        self.assertTrue(any(redraw(a, b) for a, b in zip(first, changed)))
        self.assertFalse(
            any("\033[37G" in redraw(a, b) for a, b in zip(first, changed))
        )
        left = 0
        expired = frame(2, 80, 24).lines
        for previous, current in zip(changed[1:22], expired[1:22]):
            self.assertNotEqual(dict(previous)[37], dict(current).get(37))
            self.assertIn("\033[37G", redraw(previous, current))
        self.assertNotIn(
            ";0;0;0m",
            "".join(text for line in expired for x, text in parts(line) if x >= 36),
        )

        for actor in (0, 6, 12):
            with self.subTest(actor=actor):
                page = owner_screen.OwnerPage(
                    host_screen.Actor(actor), "en", "test_bot"
                )
                countdown = 61
                frame = page.waiting(CODE, LINK, lambda: countdown, 600, False, None)
                played = []
                playback = owner_screen.layout.Playback.frame

                def record(player, *args, **kwargs):
                    result = playback(player, *args, **kwargs)
                    played.append((player, result))
                    return result

                with (
                    patch.object(owner_screen.layout.Playback, "frame", record),
                    patch.object(
                        owner_screen.layout, "monotonic", return_value=10
                    ) as clock,
                ):
                    frame(0, 80, 24)
                    clock.return_value = 11
                    for countdown, variant in ((61, 0), (60, 1), (1, 1), (0, 2)):
                        frame(1, 80, 24)
                        player, drawn = played[-1]
                        self.assertGreater(drawn.index, 0)
                        self.assertEqual(drawn.index, played[1][1].index)
                        self.assertEqual(drawn.segment, "loop")
                        row = player.actions.states["scan"]["loop"].rows[variant]
                        self.assertEqual(drawn.picture, row[drawn.index])
                    countdown = 600
                    renewed = page.waiting(
                        CODE, LINK, lambda: countdown, 600, True, None
                    )
                    renewed(0, 80, 24)
                    player, drawn = played[-1]
                    self.assertEqual(
                        (drawn.segment, drawn.index), ("loop", played[1][1].index)
                    )
                    self.assertEqual(
                        drawn.picture,
                        player.actions.states["scan"]["loop"].rows[0][drawn.index],
                    )

    def test_windows_gets_a_code_that_does_not_change(self):
        environment = {"TERM": "xterm-256color"}
        for size, drawn in (((80, 24), True), ((60, 20), False)):
            screen = Screen()
            with (
                self.subTest(size=size),
                tempfile.TemporaryDirectory() as folder,
                patch.dict(os.environ, environment, clear=True),
                patch.object(owner_screen.live, "WINDOWS", True),
                patch.object(
                    owner_screen.live,
                    "console_mode",
                    return_value=(Mock(), 1, owner_screen.live.VT_OUTPUT),
                ),
                patch.object(owner_screen, "Live", side_effect=AssertionError),
                patch.object(
                    os, "get_terminal_size", return_value=os.terminal_size(size)
                ),
                patch.object(sys, "stdout", screen),
            ):
                made = owner.OwnerRegistration(
                    "", lambda *_: None, Path(folder) / "owner.local.json"
                )
                made.open("a" * 32)
                first, start = made.code, len(screen.getvalue())
                made.issue()
                self.assertIs(sys.stdout, screen)
                shown = screen.getvalue()
                for text, code in ((shown[:start], first), (shown[start:], made.code)):
                    self.assertEqual("▀" in text, drawn)
                    self.assertIn(f"?start={code}", text.splitlines()[-1])
                self.assertIn("no longer work", shown[start:])
                before = screen.getvalue()
                message = {
                    "chat": {"id": 7, "type": "private"},
                    "from": {"id": 7},
                    "text": f"/start {made.code}",
                }
                made.handle_update({"message": message})
                self.assertEqual(made.owner, 7)
                self.assertEqual(screen.getvalue(), before)


class FirstSetupTest(unittest.TestCase):
    ACTIVE, WAITING = '{"initialized": true}', '{"initialized": false}'

    def start(self, owner=None, group=None, *, named=False, unfinished=False, cli=True):
        """Return the next steps and the problems that the host sees."""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data, workspace = root / "data", root / "ComfyUI"
            data.mkdir()
            if unfinished:
                engine.install_marker(workspace).touch()
            for name, text in (("owner.local.json", owner), ("rooms.-100.json", group)):
                if text is not None:
                    (data / name).write_text(text)
            environment = {"COMFYUI_DIR": str(workspace)} if named else {}
            with (
                patch.multiple(
                    state,
                    DIRECTORY=root,
                    DATA=data,
                    COMFY_DIR=workspace,
                    COMFY_CLI=root / "comfy" if cli else None,
                    ROOMS_FILE=data / "rooms.json",
                    CHECKPOINTS=workspace / "models/checkpoints",
                    WORKFLOW=data / "workflow.local.json",
                    TAG_WORKFLOW=data / "tag-workflow.local.json",
                ),
                patch.dict(os.environ, environment, clear=True),
            ):
                stage = startup_checks.setup_stage()
                steps = "\\n".join(startup_checks.next_steps())
                return steps, "\n".join(startup_checks.startup_issues(stage))

    def test_a_first_setup_shows_the_next_steps_and_no_warnings(self):
        owner = '{"owner_id": 7}'
        for state, options, count in (
            ((), {}, 3),
            ((owner,), {}, 2),
            ((owner, self.WAITING), {}, 1),
            ((owner, self.WAITING), {"unfinished": True}, 1),
        ):
            with self.subTest(state=state, options=options):
                steps, issues = self.start(*state, **options)
                self.assertEqual(issues, "")
                self.assertIn(f"{count}. ", steps)
                self.assertNotIn(f"{count + 1}. ", steps)
                self.assertEqual("continue" in steps, bool(options))


if __name__ == "__main__":
    unittest.main()
