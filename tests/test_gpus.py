import io
import json
import lzma
import os
import stat
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from threading import Barrier, Event
from unittest.mock import Mock, patch

from app.comfy import comfy_launch, state
from app.comfy import process as comfy_process
from app.host import card_portrait, live as host_live
from app.host.host_screen import Actor, halves
from app.host.live import CONTROL, parts, width
from app.host.mascot import character_by_id
from app.setup import comfy_screen, engine, gpu_selection, gpus, setup_host, token_screen
from app.translations import CATALOGS, translate
from types import SimpleNamespace
from app.storage.files import SetupError
from tests.bot_files import bot_files

NVIDIA_ID = "GPU-44f08ea2-3abb-7d35-2ce3-07c08f1658a5"
SECOND_ID = "GPU-55931b17-b7e2-204b-62af-7a76d68d2f5b"
AMD_ID = "GPU-0102030405060708"
NVIDIA_LINE = f"{NVIDIA_ID}, NVIDIA GeForce RTX 3060, 12288\n"
NVIDIA = gpus.GPU("nvidia", "NVIDIA GeForce RTX 3060", 12 * gpus.GIB, NVIDIA_ID)
AMD = gpus.GPU("amd", "AMD Radeon", 8 * gpus.GIB, AMD_ID)


def output(stdout=b"", stderr=b"", code=0):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def windows_card(vendor, name, memory=None):
    return {
        "PNPDeviceID": rf"PCI\VEN_{vendor}&DEV_2487&SUBSYS_40101458",
        "Name": name,
        "Memory": memory,
    }


class DetectionTest(unittest.TestCase):
    def test_gpu_names_hide_paths_after_punctuation_but_keep_product_names(self):
        for name in (
            r"Intel (C:\Users\me\driver)",
            "Intel (/home/me/x)",
            "[/Users/me]",
            'Intel "/Users/me"',
            "Intel '//server/share'",
            r"Intel [..\private]",
            r"\\server\share",
        ):
            self.assertEqual(gpus.clean_name(name, "intel"), "Intel", name)
        self.assertEqual(
            gpus.clean_name("Iris Xe Graphics", "intel"), "Iris Xe Graphics"
        )

    def test_nvidia_query_formats(self):
        args = [
            "/trusted/nvidia-smi",
            "--query-gpu=uuid,name,memory.total",
            "--format=csv,noheader,nounits",
        ]
        two = NVIDIA_LINE + NVIDIA_LINE.replace(NVIDIA_ID, SECOND_ID)
        cp950 = NVIDIA_LINE.replace("GeForce RTX 3060", "專業顯示卡").encode("cp950")
        unusual = f'{NVIDIA_ID}, "NVIDIA RTX \x1b商用, ' + "a" * 150 + '", [N/A]\r\n'
        for sample, ids, reason in (
            (output(NVIDIA_LINE.encode()), [NVIDIA_ID], None),
            (output(two.encode()), [NVIDIA_ID, SECOND_ID], None),
            (output(unusual.encode()), [NVIDIA_ID], None),
            (output(cp950), [NVIDIA_ID], None),
            (output(b"No devices were found\r\n", code=6), [], None),
            (
                output(
                    stderr=b"NVIDIA-SMI has failed because it couldn't communicate with "
                    b"the NVIDIA driver. Make sure that the latest NVIDIA driver is installed and running.",
                    code=9,
                ),
                [],
                "driver",
            ),
            (output(stderr="無法初始化裝置".encode("cp950"), code=255), [], "failed"),
            (output(b"unexpected output\n"), [], "failed"),
            (subprocess.TimeoutExpired(args, 30), [], "timeout"),
        ):
            with (
                self.subTest(sample=sample),
                patch.object(gpus, "program", return_value=args[0]),
                patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "fixture-token"}),
                patch.object(subprocess, "run") as run,
            ):
                if isinstance(sample, Exception):
                    run.side_effect = sample
                else:
                    run.return_value = sample
                result = gpus.query_gpus("Windows", vendor="nvidia")
                self.assertEqual([card.id for card in result.cards], ids)
                self.assertEqual(result.reason, reason)
                self.assertEqual(run.call_args.args[0], args)
                self.assertEqual(run.call_args.kwargs["timeout"], 30)
                self.assertNotIn("TELEGRAM_BOT_TOKEN", run.call_args.kwargs["env"])
                if len(result.cards) == 2:
                    self.assertEqual(result.cards[0].name, result.cards[1].name)
                if ids and sample.stdout == cp950:
                    self.assertEqual(result.cards[0].name, "NVIDIA 專業顯示卡")
                if ids and sample.stdout.startswith(unusual.encode()):
                    card = result.cards[0]
                    self.assertIn("商用, ", card.name)
                    self.assertNotIn("\x1b", card.name)
                    self.assertEqual(len(card.name), 120)
                    self.assertIsNone(card.memory)
        self.assertEqual(NVIDIA.label(), "NVIDIA GeForce RTX 3060 (12 GB)")
        self.assertEqual(
            gpus.GPU("amd", "AMD", 3 * gpus.GIB // 2).label("ja"), "AMD（2 GB）"
        )

    def test_names_preserve_manufacturer_and_memory_when_shortened(self):
        for vendor, name, expected in (
            ("intel", "Intel(R)  UHD Graphics 770", "Intel UHD Graphics 770"),
            ("amd", "AMD Radeon(TM)  780M", "AMD Radeon 780M"),
            ("amd", "AMD® Radeon™ 780M", "AMD Radeon 780M"),
        ):
            self.assertEqual(gpus.GPU(vendor, name, gpus.GIB // 2).label(), expected)
        long = gpus.GPU("nvidia", "NVIDIA RTX PRO 6000 Blackwell " * 3, 96 * gpus.GIB)
        for language in CATALOGS:
            label = long.label(language, columns=38)
            self.assertLessEqual(width(label), 38)
            self.assertTrue(label.startswith("NVIDIA RTX PRO 6000"))
            self.assertIn("…", label)
            self.assertIn("96 GB", label)

    def test_program_lookup_ignores_current_directory_and_prefers_system32(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        trusted = root / "PATH"
        system32 = root / "System32"
        fake = root / "current"
        smi = "nvidia-smi.exe"
        shell = "powershell.exe"
        preferred = (system32 / smi, system32 / "WindowsPowerShell/v1.0" / shell)
        for path in (
            *preferred,
            trusted / smi,
            trusted / shell,
            fake / smi,
            fake / shell,
            system32 / shell,
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(mode=0o755)

        for cwd in (system32, fake):
            with (
                self.subTest(cwd=cwd),
                patch.object(Path, "cwd", return_value=cwd),
                patch.dict(
                    os.environ,
                    {
                        "SystemRoot": str(root),
                        "PATH": os.pathsep.join((".", str(cwd), str(trusted))),
                    },
                ),
                patch.object(
                    gpus,
                    "run_query",
                    side_effect=[output(NVIDIA_LINE.encode()), output(b"[]")],
                ) as run,
            ):
                gpus.nvidia("Windows")
                gpus.windows_cards()
                self.assertEqual(
                    [call.args[0][0] for call in run.call_args_list],
                    list(map(str, preferred)),
                )
        for path in preferred:
            path.unlink()
        with (
            patch.object(Path, "cwd", return_value=fake),
            patch.dict(
                os.environ,
                {
                    "SystemRoot": str(root),
                    "PATH": os.pathsep.join((".", str(fake), str(trusted))),
                },
            ),
            patch.object(
                gpus,
                "run_query",
                side_effect=[output(NVIDIA_LINE.encode()), output(b"[]")],
            ) as run,
        ):
            gpus.nvidia("Windows")
            gpus.windows_cards()
            self.assertEqual(
                [call.args[0][0] for call in run.call_args_list],
                [str(trusted / smi), str(trusted / shell)],
            )
            (trusted / smi).unlink()
            (trusted / shell).unlink()
            run.reset_mock()
            self.assertEqual(gpus.nvidia("Windows").reason, "driver")
            self.assertEqual(gpus.windows_cards().reason, "failed")
            run.assert_not_called()

    def test_wsl_prefers_its_nvidia_smi(self):
        with (
            patch.object(Path, "exists", return_value=True),
            patch.object(gpus, "program", return_value=None) as program,
        ):
            self.assertEqual(gpus.query_gpus("Linux", vendor="nvidia").reason, "driver")
            program.assert_called_once_with(
                "nvidia-smi", Path("/usr/lib/wsl/lib/nvidia-smi")
            )

    def test_windows_combinations_and_timeouts(self):
        intel = windows_card("8086", "Intel 中文顯示卡")
        amd = windows_card("1002", "AMD Radeon 780M", memory=8 * gpus.GIB)
        nvidia = windows_card("10DE", "NVIDIA GeForce RTX 3060")
        second_nv = windows_card("10DE", "Unmatched display adapter")
        virtual = {"Name": "Remote display", "PNPDeviceID": "ROOT\\VEN_10DE&DEV_1234"}
        cases = (
            (
                [intel, nvidia, second_nv, virtual],
                NVIDIA_LINE,
                ["nvidia", "intel"],
                "nvidia",
                None,
            ),
            ([amd, nvidia], NVIDIA_LINE, ["nvidia", "amd"], "nvidia", None),
            ([amd], None, ["amd"], None, "AMD on Windows"),
            ([virtual], None, [], None, "No graphics cards"),
            ([nvidia], None, ["nvidia"], None, "Install the NVIDIA driver"),
            ([nvidia], "driver", ["nvidia"], None, "Install the NVIDIA driver"),
            (None, NVIDIA_LINE, ["nvidia"], "nvidia", None),
            (None, None, [], None, "timed out"),
        )
        for rows, smi, vendors, backend, reason in cases:
            with self.subTest(rows=rows, smi=smi):

                def program(name, preferred=None):
                    return None if not smi and name == "nvidia-smi.exe" else name

                def run(command, **kwargs):
                    if command[0] == "powershell.exe":
                        if rows is None:
                            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
                        self.assertEqual(kwargs["timeout"], 30)
                        return output(json.dumps(rows, ensure_ascii=False).encode())
                    if smi == "driver":
                        return output(
                            stderr=b"couldn't communicate with the NVIDIA driver",
                            code=9,
                        )
                    return output(smi.encode())

                with (
                    patch.object(gpus, "program", side_effect=program),
                    patch.object(subprocess, "run", side_effect=run),
                ):
                    result = gpus.query_gpus("Windows")
                    self.assertEqual([card.vendor for card in result.cards], vendors)
                    if rows is None and smi:
                        self.assertTrue(result.incomplete)
                    for card in result.cards:
                        if card.vendor == "intel":
                            self.assertEqual(card.name, intel["Name"])
                            self.assertIsNone(card.memory)
                        if card.vendor == "amd":
                            self.assertEqual(card.memory, amd["Memory"])
                    if reason:
                        with self.assertRaisesRegex(SetupError, reason):
                            engine.host_backend("Windows", "AMD64", None)
                    else:
                        self.assertEqual(
                            engine.host_backend("Windows", "AMD64", None), backend
                        )

    def test_pci_nvidia_reports_the_smi_failure(self):
        pci = gpus.GPU("nvidia", "GeForce", reason="driver")
        for reason in ("timeout", "failed", "driver"):
            with (
                patch.object(
                    gpus, "nvidia", return_value=gpus.GPUResult(reason=reason)
                ),
                patch.object(
                    gpus, "windows_cards", return_value=gpus.GPUResult((pci,))
                ),
            ):
                result = gpus.query_gpus("Windows")
                self.assertEqual(result.cards[0].reason, reason)
                self.assertEqual(result.usable, ())

    def test_queries_overlap_and_subprocess_timeout_kills(self):
        barrier = Barrier(2, timeout=5)

        def run(*_):
            barrier.wait()
            return gpus.GPUResult()

        with (
            patch.object(gpus, "nvidia", side_effect=run),
            patch.object(gpus, "windows_cards", side_effect=run),
        ):
            self.assertEqual(gpus.query_gpus("Windows"), gpus.GPUResult())

        with patch.object(subprocess, "Popen") as popen:
            process = popen.return_value.__enter__.return_value
            process.communicate.side_effect = [
                subprocess.TimeoutExpired(["fixture"], 30),
                (b"", b""),
            ]
            with self.assertRaises(subprocess.TimeoutExpired):
                gpus.run_query(["fixture"])
            process.kill.assert_called_once()

    def test_linux_sysfs_and_partial_result(self):
        with tempfile.TemporaryDirectory() as directory:
            sys = Path(directory)
            targets = {}
            resolve = Path.resolve

            def resolve_device(path, *args, **kwargs):
                if path in targets:
                    return targets[path]
                return resolve(path, *args, **kwargs)

            for number, address, vendor in (
                (0, "0001:02:03.1", "0x1002"),
                (1, "0000:01:00.0", "0x10de"),
                (2, "0000:03:00.0", "0x8086"),
            ):
                device = sys / "class/drm" / f"card{number}" / "device"
                device.mkdir(parents=True)
                # The PCI address belongs to a Linux link target, not a host path.
                targets[device] = PurePosixPath("/sys/devices") / address
                (device / "vendor").write_text(vendor)
                if number == 0:
                    (device / "mem_info_vram_total").write_text(str(8 * gpus.GIB))

            node = sys / "class/kfd/kfd/topology/nodes/1"
            node.mkdir(parents=True)
            (node / "properties").write_text(
                f"domain 1\nlocation_id 537\nunique_id {int(AMD_ID[4:], 16)}\n"
            )
            with (
                patch.object(
                    Path, "resolve", autospec=True, side_effect=resolve_device
                ),
                patch.object(gpus, "program", return_value="/trusted/nvidia-smi"),
                patch.object(
                    subprocess, "run", return_value=output(NVIDIA_LINE.encode())
                ) as run,
            ):
                result = gpus.query_gpus("Linux", sys=sys)
                self.assertEqual(
                    [card.vendor for card in result.cards], ["nvidia", "amd", "intel"]
                )
                self.assertEqual(result.usable[1].id, AMD_ID)
                self.assertEqual(result.usable[1].label("zh-Hant"), "AMD（8 GB）")
                run.reset_mock()
                self.assertEqual(
                    gpus.query_gpus("Linux", vendor="amd", sys=sys).usable,
                    result.usable[1:],
                )
                run.assert_not_called()

            with (
                patch.object(gpus, "nvidia", return_value=gpus.GPUResult((NVIDIA,))),
                patch.object(gpus, "linux_cards", side_effect=PermissionError),
            ):
                result = gpus.query_gpus("Linux", sys=sys)
                self.assertTrue(result.incomplete)
                self.assertEqual(result.reason, "failed")
                self.assertEqual(result.cards, (NVIDIA,))

    def test_linux_sysfs_timeout_does_not_discard_nvidia(self):
        release = Event()
        try:
            with (
                patch.object(gpus, "TIMEOUT", 0.01),
                patch.object(
                    gpus, "linux_cards", side_effect=lambda *_: release.wait(5)
                ),
                patch.object(gpus, "nvidia", return_value=gpus.GPUResult((NVIDIA,))),
            ):
                result = gpus.query_gpus("Linux")
            self.assertEqual(result.usable, (NVIDIA,))
            self.assertTrue(result.incomplete)
            self.assertEqual(result.reason, "timeout")
        finally:
            release.set()


class CardPortraitTest(unittest.TestCase):
    cards = (
        NVIDIA,
        AMD,
        gpus.GPU("intel", "Arc"),
        gpus.GPU("amd", "Fourth"),
        gpus.GPU("nvidia", "Fifth", id=SECOND_ID),
    )

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        self.size = (80, 24)
        self.clock = 0.0
        self.stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        self.addCleanup(self.stream.close)
        with lzma.open(card_portrait.CARDS) as sheet:
            self.header = json.loads(sheet.readline())
            self.pixels = sheet.read()

    def play(self, script, *, actor="girl-2", count=3, path=None, text=False):
        result = gpus.GPUResult(self.cards[:count], incomplete=count > 4)
        portrait = Actor(character_by_id(actor))
        steps = iter(script)
        terminal = SimpleNamespace(
            drawing=False,
            text_only=False,
            ended=False,
            stream=self.stream,
            size=self.size,
            wake=Mock(),
            close=Mock(),
        )

        def start():
            terminal.drawing = True
            return terminal

        terminal.start = start

        def page(title, options, **style):
            self.screen = comfy_screen.Page(title, options, tr, actor=portrait, **style)
            return token_screen.run_page(
                self.screen,
                (read, lambda: None),
                refresh=True,
                finish=self.screen.finish_gpu,
            )

        def read(timeout=None):
            return next(steps)(timeout)

        tr = lambda key, **values: token_screen.readable(
            translate("en", key, **values), translate("en", key, **values)
        )
        with (
            patch.object(card_portrait, "CARDS", path or card_portrait.CARDS),
            patch.object(card_portrait, "monotonic", side_effect=lambda: self.clock),
            patch.object(
                comfy_screen.layout, "monotonic", side_effect=lambda: self.clock
            ),
            patch.object(
                host_live, "console_window_class", return_value="PseudoConsoleWindow"
            ),
            patch.object(host_live, "_windows_text", False),
            patch.dict(
                os.environ,
                COLORTERM="truecolor",
                WT_SESSION="test",
                TELECHANT_TEXT=str(int(text)),
            ),
            patch.object(token_screen.sys, "stdout", self.stream),
            patch.object(token_screen, "page_can_draw", side_effect=host_live.draws),
            patch.object(token_screen, "Live", return_value=terminal),
            patch.object(token_screen, "say") as say,
        ):
            picked = comfy_screen.choose_gpu(page, tr, "en", self.data, lambda: result)
        if text:
            self.assertFalse(terminal.drawing)
            self.assertIn("1.", say.call_args_list[0].args[0])
        return picked

    def draw(self):
        return self.screen(self.clock, *self.size)

    def art(self, clip, index=0, *, group="girl", look="girl-2", vendors=None):
        header = self.header
        if vendors is None:
            vendors = [card.vendor for card in self.cards[:4]]
        number = header["clips"][group][clip][index]
        grid = []
        for row in range(40):
            offset = number * 3200 + row * 80 + 6
            strip = []
            for value in self.pixels[offset : offset + 36]:
                if value == 0:
                    strip.append(None)
                    continue
                ink = header["inks"][value - 1]
                if not isinstance(ink, str):
                    ink = (
                        header["looks"][look][ink[1]]
                        if ink[0] == "look"
                        else header["makers"][vendors[ink[1]]][ink[2]]
                    )
                strip.append(tuple(bytes.fromhex(ink)))
            grid.append(strip)
        self.assertEqual(
            [row[0] for row in self.draw().lines[2:22]],
            [(1, line) for line in halves(grid)],
        )

    def test_enter_swap_search_hold_and_hug_frame_by_frame(self):
        for group, look in (
            ("girl", "girl-2"),
            ("cat-4", "cat-4"),
            ("butler", "butler-2"),
        ):
            with self.subTest(actor=look):
                self.clock = 0.0

                def clip(name, keys, *, limit=None):
                    def step(timeout):
                        if limit:
                            self.assertEqual(timeout, limit)
                        interval = self.header["ms"][name.split(".")[0]] / 1000
                        frames = len(self.header["clips"][group][name])
                        if name.startswith("hold."):
                            frames += 1
                        if limit:
                            frames = min(frames, round(limit / interval))
                        began = self.clock
                        for index in range(frames):
                            self.clock = began + index * interval
                            self.art(
                                name,
                                index % len(self.header["clips"][group][name]),
                                group=group,
                                look=look,
                            )
                        self.clock = began + frames * interval
                        return keys

                    return step

                result, card = self.play(
                    [
                        clip("enter.3", []),
                        clip("hold.3.0", ["\x1b[B"]),
                        clip("swap.3.0.1", []),
                        clip("hold.3.1", ["3"]),
                        clip("search.3.1.2", []),
                        clip("hold.3.2", ["\r"]),
                        clip("hug.3.2", [], limit=0.8),
                    ],
                    actor=look,
                )
                self.assertIs(card, result.cards[2])

    def test_rapid_input_uses_latest_card_and_enter_on_first_card_can_skip_hug(self):
        def step(choice, keys):
            def read(_):
                self.art(choice)
                self.clock += 0.01
                return keys

            return read

        result, card = self.play(
            [
                step("enter.3", ["2"]),
                step("hold.3.1", ["3"]),
                step("hold.3.2", ["1"]),
                step("hold.3.0", ["2"]),
                step("hold.3.1", ["1"]),
                step("hold.3.0", ["\r"]),
                step("hug.3.0", [" "]),
            ]
        )
        self.assertIs(card, result.cards[0])

    def test_small_text_corrupt_and_resized_pages_keep_selection_working(self):
        corrupt = self.data / "corrupt.xz"
        corrupt.write_bytes(b"corrupt")

        def keys(_, *, fallback=None):
            if fallback == "small":
                self.assertIsInstance(self.draw().lines[0], str)
                self.assertIsNone(self.screen.cards.sheet)
            elif fallback == "corrupt":
                self.draw()
                self.assertIs(self.screen.cards.sheet, False)
                self.assertIsNotNone(self.screen.portrait.player)
            else:
                self.assertIsNone(self.screen.cards.sheet)
            return ["2", "\r"]

        for fallback in ("small", "text", "corrupt"):
            with self.subTest(fallback=fallback):
                self.size = (40, 10) if fallback == "small" else (80, 24)
                _, card = self.play(
                    [lambda timeout: keys(timeout, fallback=fallback)],
                    path=corrupt if fallback == "corrupt" else None,
                    text=fallback == "text",
                )
                self.assertIs(card, AMD)

        def resize(_):
            self.art("enter.3")
            self.size = (40, 10)
            self.assertIsInstance(self.draw().lines[0], str)
            self.clock = 0.05
            self.size = (80, 24)
            self.art("hold.3.0")
            return ["2", "\r", " "]

        _, card = self.play([resize])
        self.assertIs(card, AMD)

    def test_retry_keeps_the_card_and_fifth_card_has_its_own_vendor(self):
        gpus.remember_choice(self.data, gpus.GPUResult(self.cards[:2]), AMD)

        def first(_):
            self.art("hold.4.1")
            return ["5"]

        def fifth(_):
            vendors = ["nvidia", "amd", "intel", "nvidia"]
            self.art("search.4.1.3", vendors=vendors)
            self.clock = 1.0
            return ["\x1b[B"]

        def retry(_):
            self.art("hold.4.3", vendors=["nvidia", "amd", "intel", "nvidia"])
            return ["\x1b[A", "\r", " "]

        result, card = self.play([first, fifth, retry], count=5)
        self.assertIs(card, result.cards[4])


class SelectionTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.path = self.data / gpus.GPU_FILE
        self.result = gpus.GPUResult((NVIDIA, AMD))
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def test_override_uses_first_windows_spelling_and_keeps_linux_case_sensitive(self):
        config = self.root / ".env"
        config.write_text("comfy_launch_args=--cpu\nCOMFY_LAUNCH_ARGS=--listen\n")
        with patch("platform.system", return_value="Windows"):
            self.assertEqual(
                gpu_selection.configured_override(self.root, ()), (True, None)
            )
            with patch.dict(os.environ, {"COMFY_LAUNCH_ARGS": "--listen"}):
                self.assertEqual(
                    gpu_selection.configured_override(self.root, ()), (False, None)
                )
        with patch("platform.system", return_value="Linux"):
            self.assertEqual(
                gpu_selection.configured_override(self.root, ()), (False, None)
            )

    def test_installation_vendor_uses_detected_vendors_and_device_variables(self):
        for args, env, cards, expected in (
            (("--cpu",), {}, (NVIDIA, NVIDIA), "nvidia"),
            ((), {"cuda_visible_devices": "0"}, (NVIDIA, AMD), "nvidia"),
            ((), {"ROCR_VISIBLE_DEVICES": "0"}, (NVIDIA, AMD), "amd"),
            (("--cuda-device=0",), {}, (NVIDIA, AMD), None),
        ):
            with self.subTest(args=args, env=env):
                active, hint = gpus.device_override(args, env, "Windows")
                self.assertTrue(active)
                self.assertEqual(gpus.installation_vendor(cards, hint), expected)

    def test_failed_save_is_visible_to_other_threads_until_a_successful_save(self):
        gpus.remember_choice(self.data, self.result, NVIDIA)
        with ThreadPoolExecutor(max_workers=1) as worker:
            with (
                patch.object(gpus, "write_json", side_effect=PermissionError),
                self.assertRaises(PermissionError),
            ):
                worker.submit(gpus.remember_choice, self.data, self.result, AMD).result(
                    timeout=3
                )
            with patch.object(gpus, "query_gpus", return_value=self.result):
                self.assertEqual(
                    comfy_launch.saved_gpu_visibility(self.data, (), {}, "Linux"),
                    ({"ROCR_VISIBLE_DEVICES": AMD_ID}, None),
                )
            worker.submit(gpus.remember_choice, self.data, self.result, NVIDIA).result(
                timeout=3
            )
        self.path.unlink()
        self.assertIsNone(gpus.read_choice(self.data))

    def test_windows_comfy_cli_preserves_case_insensitive_device_override(self):
        override = "cuda_visible_devices"
        with (
            bot_files(self.root),
            patch.object(state, "COMFY_CLI", str(self.root / "comfy.exe")),
            patch("platform.system", return_value="Windows"),
            patch.object(comfy_process.os, "environ", {override: "user"}),
            patch.object(
                comfy_process.subprocess, "Popen", side_effect=OSError("fixture")
            ) as start,
            self.assertRaisesRegex(OSError, "fixture"),
        ):
            comfy_process.comfy(
                "launch", gpu_environment={"CUDA_VISIBLE_DEVICES": NVIDIA_ID}
            )
        self.assertEqual(
            gpus.device_variables(start.call_args.kwargs["env"], "Windows"),
            {"CUDA_VISIBLE_DEVICES": "user"},
        )

    def test_choice_is_required_and_only_explicit_choices_are_saved(self):
        with patch.object(gpus, "query_gpus", return_value=self.result):
            with self.assertRaisesRegex(engine.GPUChoiceRequired, "--gpu") as required:
                engine.host_backend("Linux", "x86_64", None)
            self.assertIs(required.exception.result, self.result)
            self.assertIn(NVIDIA.label(), str(required.exception))
            self.assertIn(AMD_ID, str(required.exception))
            self.assertFalse(self.path.exists())
            gpus.remember_choice(self.data, gpus.GPUResult((NVIDIA,)), NVIDIA)
            self.assertFalse(self.path.exists())
            gpus.remember_choice(
                self.data, self.result, required.exception.select(AMD_ID)
            )
            self.assertEqual(
                engine.host_backend("Linux", "x86_64", None, data=self.data), "amd"
            )
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(
            json.loads(self.path.read_text()),
            {"vendor": "amd", "id": AMD_ID, "name": AMD.name},
        )

    def test_only_invalid_choice_warns_without_file_details(self):
        with patch.object(gpus.logging, "warning") as warning:
            self.assertIsNone(gpus.read_choice(self.data))
        warning.assert_not_called()
        for value in (
            b"\xff",
            b"[]",
            b"[" * 2000,
            b'{"vendor":[],"name":"SECRET","id":"SECRET"}',
            b'{"vendor":"nvidia","name":"SECRET","id":"0"}',
        ):
            with self.subTest(value=value), self.assertLogs(level="WARNING") as logs:
                self.path.write_bytes(value)
                self.assertIsNone(gpus.read_choice(self.data))
                self.assertEqual(len(logs.output), 1)
                self.assertNotIn(str(self.path), logs.output[0])
                self.assertNotIn("SECRET", logs.output[0])
        self.path.unlink()
        target = self.root / "other.json"
        target.write_text(json.dumps({"vendor": "amd", "id": AMD_ID, "name": AMD.name}))
        try:
            self.path.symlink_to(target)
        except OSError as error:
            self.skipTest(f"Cannot create fixture symlink ({type(error).__name__})")
        with self.assertLogs(level="WARNING"):
            self.assertIsNone(gpus.read_choice(self.data))

    def test_corrupt_choice_has_notice_without_querying_but_missing_is_silent(self):
        with (
            patch.object(gpus, "query_gpus") as query,
            patch.object(gpus.logging, "warning") as warning,
        ):
            self.assertEqual(
                comfy_launch.saved_gpu_visibility(self.data, (), {}, "Linux"),
                ({}, None),
            )
            warning.assert_not_called()
            self.path.write_text("broken")
            self.assertEqual(
                comfy_launch.saved_gpu_visibility(self.data, (), {}, "Linux"),
                ({}, "gpu_choice_invalid"),
            )
            warning.assert_called_once()
            query.assert_not_called()

    def test_linux_driver_hint_fits_small_terminal(self):
        result = gpus.GPUResult((gpus.GPU("nvidia", "GeForce", reason="driver"),))
        for language in CATALOGS:
            for system in ("Linux", "Windows"):
                with (
                    self.subTest(language=language, system=system),
                    patch("platform.system", return_value=system),
                ):

                    def tr(key, **values):
                        return translate(language, key, **values)

                    def page(title, options, **style):
                        screen = comfy_screen.Page(title, options, tr, **style)
                        screen.refresh_options()
                        self.assertEqual(
                            tr("gpu_driver_linux") in screen.notes, system == "Linux"
                        )
                        lines = screen.text_frame(40, 10)
                        self.assertLessEqual(len(lines), 10)
                        self.assertTrue(all(width(line) <= 40 for line in lines))
                        visible = "".join("".join(lines).split())
                        hint = "".join(tr("gpu_driver_linux").split())
                        self.assertEqual(hint in visible, system == "Linux")
                        return "back"

                    comfy_screen.choose_gpu(
                        page, tr, language, self.data, lambda: result
                    )

    def test_saved_choice_skips_overrides_and_handles_missing_and_failed_queries(self):
        gpus.remember_choice(self.data, self.result, NVIDIA)
        with patch.object(gpus, "query_gpus") as query:
            for flag in (
                "--cuda-device",
                "--default-device=0",
                "--cpu",
                "--directml=0",
            ):
                self.assertEqual(
                    comfy_launch.saved_gpu_visibility(self.data, [flag], {}, "Linux"),
                    ({}, None),
                )
            for variable in (
                "CUDA_VISIBLE_DEVICES",
                "HIP_VISIBLE_DEVICES",
                "ROCR_VISIBLE_DEVICES",
            ):
                self.assertEqual(
                    comfy_launch.saved_gpu_visibility(
                        self.data, [], {variable: ""}, "Linux"
                    ),
                    ({}, None),
                )
                self.assertEqual(
                    comfy_launch.saved_gpu_visibility(
                        self.data, [], {variable.lower(): ""}, "Windows"
                    ),
                    ({}, None),
                )
            query.assert_not_called()

            query.return_value = gpus.GPUResult()
            with self.assertLogs(level="WARNING"):
                self.assertEqual(
                    comfy_launch.saved_gpu_visibility(self.data, [], {}, "Linux"),
                    ({}, "gpu_missing"),
                )
            query.assert_called_once_with("Linux", vendor="nvidia")
            self.assertTrue(self.path.is_file())
            for reason in ("failed", "timeout"):
                query.return_value = gpus.GPUResult(reason=reason)
                self.assertEqual(
                    comfy_launch.saved_gpu_visibility(self.data, [], {}, "Linux"),
                    ({"CUDA_VISIBLE_DEVICES": NVIDIA_ID}, None),
                )

    def test_gpu_pages_scroll_in_four_languages_in_a_small_window(self):
        keys = {key for key in CATALOGS["en"] if key.startswith("gpu_")}
        for lang, catalog in CATALOGS.items():
            with self.subTest(lang=lang):
                self.assertTrue(keys <= catalog.keys())

                def tr(key, **values):
                    return translate(lang, key, **values)

                self.assertEqual(NVIDIA.label(lang).endswith("(12 GB)"), lang == "en")
                for plain in (True, False):
                    options = [(i, f"GPU {i} " + "長" * 100) for i in range(1, 4)]
                    page = comfy_screen.Page(
                        "gpu_choose",
                        lambda: options,
                        tr,
                        notes=[tr("gpu_intel"), tr("gpu_partial")],
                        gpu_page=True,
                    )
                    page.refresh_options()
                    live = SimpleNamespace(stream=None, drawing=not plain)
                    page.handle(["3"], live, None)
                    lines = page.text_frame(
                        39 if plain else 40, 9 if plain else 10, plain=plain
                    )
                    self.assertTrue(all(width(line) <= 40 for line in lines))
                    self.assertTrue(
                        any(line.lstrip("> ").startswith("3.") for line in lines)
                    )
                    self.assertEqual(page.handle(["\r"], live, None), 3)

    def test_terminal_gpu_retry_and_interactive_numbered_selection(self):
        result = gpus.GPUResult((NVIDIA, AMD, gpus.GPU("amd", "Radeon")))
        pages = Mock(side_effect=["retry", 2])
        query = Mock(side_effect=[gpus.GPUResult(reason="timeout"), result])

        def tr(key, **values):
            return translate("en", key, **values)

        self.assertEqual(
            comfy_screen.choose_gpu(pages, tr, "en", self.data, query, installing=True),
            (result, result.usable[2]),
        )
        self.assertIn(tr("gpu_timeout"), pages.call_args_list[0].kwargs["notes"])
        with (
            patch("builtins.input", side_effect=["invalid", "3"]),
            patch("builtins.print"),
        ):
            self.assertEqual(setup_host.choose_install_gpu(result), result.usable[2])

    def test_single_gpu_description_is_separated_from_back_option(self):
        tr = lambda key, **values: translate("en", key, **values)
        rendered = []
        drawn = []

        def page(title, options, **style):
            screen = comfy_screen.Page(title, options, tr, **style)
            screen.refresh_options()
            rendered.extend(screen.text_frame(40, 10))
            drawn.extend(
                "".join(CONTROL.sub("", text) for _, text in parts(row))
                for row in screen(0, 80, 24).lines
            )
            return "back"

        self.assertIsNone(
            comfy_screen.choose_gpu(
                page, tr, "en", self.data, lambda: gpus.GPUResult((NVIDIA,))
            )
        )
        first_line = tr("gpu_single").split(".")[0]
        index = next(
            i for i, line in enumerate(rendered) if line.startswith(first_line)
        )
        self.assertEqual(rendered[index - 1], "")
        self.assertIn(tr("host_setup_back"), rendered[index - 2])
        option = next(
            i for i, line in enumerate(drawn) if tr("host_setup_back") in line
        )
        description = next(i for i, line in enumerate(drawn) if first_line in line)
        self.assertEqual(description, option + 3)
        self.assertFalse(drawn[description - 1].strip())

    def test_install_gpu_line_truncates_only_the_long_name(self):
        card = gpus.GPU(
            "nvidia", "NVIDIA RTX PRO 6000 Blackwell Workstation Edition", 96 * gpus.GIB
        )
        for language in CATALOGS:
            with self.subTest(language=language):

                def tr(key, **values):
                    return translate(language, key, **values)

                line = comfy_screen.gpu_line(card, tr, language, "gpu_using")(42)
                self.assertLessEqual(width(line), 42)
                self.assertNotIn("\n", line)
                self.assertIn("NVIDIA RTX PRO 6000", line)
                self.assertIn("…", line)
                self.assertTrue(
                    line.endswith("(96 GB)" if language == "en" else "（96 GB）")
                )

    def test_terminal_settings_are_lazy_and_explain_backend_mismatch(self):
        def setup(external=False):
            return comfy_screen.choose_comfy(
                self.root,
                self.root / "ComfyUI",
                "8188",
                "en",
                None,
                None,
                setup=True,
                external=external,
                revisit=True,
                stop=None,
                owns_port=None,
                data=self.data,
            )

        with (
            patch.object(
                comfy_screen.platform, "system", return_value="Linux"
            ) as system,
            patch.object(comfy_screen, "picker_command", return_value=None),
            patch.object(comfy_screen, "running_workspaces"),
            patch.object(comfy_screen, "check_gpus") as check,
            patch.object(comfy_screen, "run_page", return_value="keep") as page,
        ):
            self.assertEqual(setup(), (None, None))
            check.assert_not_called()
            self.assertIn("gpu", dict(page.call_args.args[0].options()))
            system.return_value = "Darwin"
            self.assertEqual(setup(), (None, None))
            self.assertNotIn("gpu", dict(page.call_args.args[0].options()))
            system.return_value = "Linux"
            page.reset_mock()
            with patch.object(comfy_screen, "say"):
                self.assertEqual(setup(external=True), (None, None))
            page.assert_not_called()
            check.assert_not_called()
            page.reset_mock()
            check.side_effect = [self.result, ("nvidia",)]
            page.side_effect = ["gpu", 1, "back", "keep"]
            self.assertEqual(setup(), (None, None))
            self.assertFalse(self.path.exists())
            message_screen = page.call_args_list[2].args[0]
            self.assertIn(translate("en", "gpu_reinstall"), message_screen.notes)
            page.reset_mock()
            no_id = gpus.GPU("amd", "Radeon")
            check.side_effect = [gpus.GPUResult((NVIDIA, no_id)), ("amd",)]
            page.side_effect = ["gpu", 1, "back", "keep"]
            self.assertEqual(setup(), (None, None))
            message_screen = page.call_args_list[2].args[0]
            self.assertEqual(message_screen.notes, [translate("en", "gpu_no_id")])
            page.reset_mock()
            (self.root / ".env").write_text("COMFY_LAUNCH_ARGS=--directml=0\n")
            check.side_effect = [self.result]
            page.side_effect = ["gpu", "back", "keep"]
            self.assertEqual(setup(), (None, None))
            screen = page.call_args_list[1].args[0]
            self.assertEqual(list(dict(screen.options())), ["retry", "back"])
            notice, *cards = screen.notes
            self.assertEqual(notice, translate("en", "gpu_overridden"))
            self.assertEqual(
                [card(60) for card in cards], [NVIDIA.label(), AMD.label()]
            )

    def test_terminal_install_warns_and_clears_previous_choice(self):
        no_id = gpus.GPU("amd", "Radeon")
        result = gpus.GPUResult((NVIDIA, no_id))
        workspace = self.root / "ComfyUI"
        gpus.remember_choice(self.data, result, NVIDIA)

        notice = translate("en", "gpu_overridden")
        overridden = False

        def page(screen, keys, **kwargs):
            if screen.confirmation:
                # The prompt is shown before changing the old choice.
                self.assertEqual(
                    screen.confirmation.gpu_note,
                    "" if overridden else translate("en", "gpu_no_id"),
                )
                self.assertEqual(notice in screen.confirmation.notes, overridden)
                self.assertEqual(gpus.read_choice(self.data).id, NVIDIA_ID)
                return "yes"
            if screen.title == translate("en", "host_comfy_title"):
                return "new"
            self.assertFalse(overridden)
            return 1

        with (
            patch.object(comfy_screen.platform, "system", return_value="Linux"),
            patch.object(comfy_screen, "run_page", side_effect=page),
            patch.object(comfy_screen, "check_gpus", return_value=result),
            patch.object(comfy_screen, "names_workspace", return_value=False),
            patch.object(comfy_screen, "picker_command", return_value=None),
            patch.object(comfy_screen, "occupied", return_value=False),
            patch.object(comfy_screen, "running_workspaces"),
            patch.object(comfy_screen, "page_can_draw", return_value=False),
            patch.object(comfy_screen, "say"),
            patch.object(comfy_screen.portable_git, "check_git"),
        ):

            def install():
                return comfy_screen.choose_comfy(
                    self.root,
                    workspace,
                    "8188",
                    "en",
                    None,
                    None,
                    setup=True,
                    external=False,
                    revisit=False,
                    stop=None,
                    owns_port=None,
                    data=self.data,
                )

            self.assertEqual(install(), (None, {}))
            self.assertFalse(self.path.exists())
            overridden = True
            (self.root / ".env").write_text("CUDA_VISIBLE_DEVICES=0\n")
            gpus.remember_choice(self.data, result, NVIDIA)
            self.assertEqual(install(), (None, {}))
            self.assertEqual(gpus.read_choice(self.data).id, NVIDIA_ID)

    def test_no_choice_preserves_probe_command_and_environment(self):
        workspace = self.root / "ComfyUI"
        python = workspace / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.touch()
        args = ("--listen", "127.0.0.1")
        env = {"PATH": "/fixture/bin", "CONDA_PREFIX": "/fixture/conda"}
        with (
            patch.object(subprocess, "run", return_value=output(b'"nvidia"\n')) as run,
            patch.object(gpus, "query_gpus") as query,
        ):
            plan = comfy_launch.select_launch(
                workspace,
                "auto",
                args,
                "8188",
                data=self.data,
                system="Linux",
                machine="x86_64",
                env=env,
            )
        query.assert_not_called()
        run.assert_called_once_with(
            [str(python), "-s", "-c", comfy_launch.PROBE],
            cwd=workspace,
            env={"PATH": "/fixture/bin", "VIRTUAL_ENV": str(python.parent.parent)},
            capture_output=True,
            timeout=30,
            check=True,
        )
        self.assertEqual(plan.args, (*args, "--port", "8188"))
        self.assertEqual(plan.gpu_environment, {})

    def test_pytorch_mismatch_retries_probe_without_selection(self):
        gpus.remember_choice(self.data, self.result, AMD)
        with (
            patch.object(
                gpus, "query_gpus", return_value=gpus.GPUResult((AMD,))
            ) as query,
            patch.object(
                comfy_launch, "probe_backend", side_effect=[None, "nvidia"]
            ) as probe,
            self.assertLogs(level="WARNING"),
        ):
            env = {"PATH": "/fixture"}
            result = comfy_launch.probe_launch_backend(
                "python", self.root, (), env, self.data, "Linux"
            )
            self.assertEqual(result, ("nvidia", {}, "gpu_backend_mismatch"))
            self.assertEqual(
                probe.call_args_list[0].args[-1], env | {"ROCR_VISIBLE_DEVICES": AMD_ID}
            )
            self.assertEqual(probe.call_args_list[1].args[-1], env)
            self.assertNotIn("ROCR_VISIBLE_DEVICES", env)
            query.assert_called_once_with("Linux", vendor="amd")

    def test_setup_startup_check_and_workspace_probe_use_selection(self):
        gpus.remember_choice(self.data, self.result, NVIDIA)
        env = self.root / ".venv"
        python = env / "bin/python"
        with (
            patch.object(engine.platform, "system", return_value="Linux"),
            patch.object(engine, "environments", return_value=[(env, python)]),
            patch.object(engine, "interpreter", return_value=(python, env, False)),
            patch.object(engine, "running_workspace", return_value=False),
            patch.object(
                gpus, "query_gpus", return_value=gpus.GPUResult((NVIDIA,))
            ) as query,
            patch.object(comfy_launch, "probe_backend", return_value="nvidia") as probe,
            patch.object(engine, "run_install_command", return_value=output()) as start,
            patch.object(subprocess, "run", return_value=output(b"{}")) as catalog,
            patch.dict(os.environ, {"PATH": "/fixture"}, clear=True),
        ):
            engine.check_workspace_start(self.root, (), data=self.data)
            engine.inspect_workspace(self.root, (), data=self.data)
            for call in probe.call_args_list:
                self.assertEqual(call.args[-1]["CUDA_VISIBLE_DEVICES"], NVIDIA_ID)
            self.assertEqual(
                start.call_args.kwargs["env"]["CUDA_VISIBLE_DEVICES"], NVIDIA_ID
            )
            self.assertNotIn("CUDA_VISIBLE_DEVICES", catalog.call_args.kwargs["env"])
            self.assertNotIn("CUDA_VISIBLE_DEVICES", os.environ)
            self.assertEqual(query.call_count, 2)

    def test_bot_launch_child_arguments_and_environment(self):
        workspace = self.root / "ComfyUI"
        workspace.mkdir()
        args = ("--listen", "127.0.0.1", "--port", "8188")
        python = self.root / "python.exe"
        cli = self.root / "bin" / "comfy"
        for portable, environment, visibility in (
            (True, None, {}),
            (True, None, {"CUDA_VISIBLE_DEVICES": NVIDIA_ID}),
            (False, None, {"ROCR_VISIBLE_DEVICES": AMD_ID}),
            (False, self.root / ".venv", {}),
            (False, self.root / ".venv", {"CUDA_VISIBLE_DEVICES": NVIDIA_ID}),
        ):
            plan = comfy_launch.LaunchPlan(
                workspace, python, environment, portable, args, visibility
            )
            process = Mock(pid=11)
            process.__enter__ = Mock(return_value=process)
            process.__exit__ = Mock(return_value=False)
            process.stdout = ['{"ok":true,"data":{}}']
            with (
                self.subTest(
                    portable=portable, environment=environment, visibility=visibility
                ),
                bot_files(self.root),
                patch.dict(os.environ, {"PATH": "/fixture"}, clear=True),
                patch.object(state, "COMFY_DIR", workspace),
                patch.object(state, "COMFY_CLI", str(cli)),
                patch.object(state, "COMFY_DIRECT_PROCESS", None),
                patch.object(comfy_process, "comfy_queue", return_value=None),
                patch.object(comfy_process, "active_process_record", return_value=None),
                patch.object(comfy_process, "select_launch", return_value=plan),
                patch.object(comfy_process, "comfy_settings"),
                patch.object(comfy_process, "remember_process"),
                patch.object(comfy_process, "wait_for_comfy"),
                patch.object(
                    comfy_process,
                    "comfy_cli_environment",
                    side_effect=lambda env, _: env,
                ),
                patch.object(subprocess, "DETACHED_PROCESS", 8, create=True),
                patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True),
                patch.object(subprocess, "Popen", return_value=process) as popen,
            ):
                comfy_process.ensure_comfy()
                if environment is None:
                    expected_args = [
                        str(python),
                        *(["-s"] if portable else []),
                        str(workspace / "main.py"),
                        *args,
                    ]
                    expected_env = comfy_launch.python_output_environment(
                        {"PATH": "/fixture"}
                    )
                else:
                    expected_args = [
                        str(cli),
                        "--skip-prompt",
                        "--here",
                        "--json",
                        "launch",
                        "--background",
                        "--",
                        *args,
                    ]
                    expected_env = {
                        "PATH": os.pathsep.join((str(cli.parent), "/fixture")),
                        "VIRTUAL_ENV": str(environment),
                    }
                self.assertEqual(popen.call_args.args[0], expected_args)
                self.assertEqual(
                    popen.call_args.kwargs["env"], expected_env | visibility
                )
                self.assertEqual(dict(os.environ), {"PATH": "/fixture"})
