"""Everything that TeleChant writes is in data/."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bot
import data_files
import setup_host
from data_files import DATA, DataFolderError, prepare_data
from tests.bot_env import without_environment

ROOT = Path(bot.__file__).resolve().parent


def program(folder):
    """Copy the program to a folder of its own."""
    folder.mkdir()
    for path in ROOT.glob("*.py"):
        shutil.copy(path, folder)
    for name in ("locales", "examples", "custom_nodes"):
        shutil.copytree(ROOT / name, folder / name)
    return folder


class DataFilesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def test_a_whole_use_writes_only_in_the_folder(self):
        root = program(self.root / "TeleChant")
        script = Path(__file__).with_name("data_flow.py")
        with without_environment():
            result = subprocess.run(
                [sys.executable, str(script), str(root)],
                capture_output=True,
                text=True,
                timeout=120,
                cwd=self.root,
            )
        self.assertEqual(result.returncode, 0, result.stderr[-3000:])
        found = json.loads(result.stdout.splitlines()[-1])
        # The installation of ComfyUI and .env are not files of the Bot.
        self.assertEqual(found["root"], [".env", "ComfyUI", "data"], found)
        self.assertEqual(
            set(found["data"]),
            {
                "bot.lock",
                "comfy-folders.local.json",
                "comfy-process.local.json",
                "comfyui-launch.log",
                "forced-prompts.local.json",
                "launch-profile.local.json",
                "owner.local.json",
                "rooms.-100123.json",
                "tagger.local.json",
                "topic-sessions.-100123.local.json",
                "upgrade.local.json",
                "workflow.local.json",
                "workflow.old-1.local.json",
            },
        )
        if os.name != "nt":
            self.assertEqual((found["folder"], found["owner"]), ("0o700", "0o600"))

    def test_every_place_is_in_the_folder(self):
        places = [
            getattr(bot, name)
            for name in (
                *("WORKFLOW", "TAG_WORKFLOW", "ROOMS_FILE", "COMFY_FOLDERS"),
                *("COMFY_PROFILE", "COMFY_STARTED"),
            )
        ]
        self.assertEqual({path.parent for path in places}, {DATA})
        self.assertEqual(DATA, ROOT / "data")
        # No other module builds a place of its own.
        for path in ROOT.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for wrong in (
                'DIRECTORY / "rooms',
                'ROOT / "rooms',
                "root / WORKFLOW",
                "root / TAGGER_WORKFLOW",
                '.local.json"',
            ):
                lines = [
                    line
                    for line in text.splitlines()
                    if wrong in line and "/" in line and "DATA /" not in line
                ]
                self.assertEqual(lines, [], path.name)

    def test_the_installer_can_be_first(self):
        """It creates the folder, and the Bot then finds the result."""
        root = self.root / "TeleChant"
        root.mkdir()
        with (
            patch.object(setup_host, "ROOT", root),
            patch.object(setup_host, "HOST_LOCK", self.root / "lock"),
            patch.object(setup_host, "setup") as setup,
            patch("sys.argv", ["setup_host.py", "--yes"]),
            patch.dict(os.environ, {}, clear=True),
        ):
            setup.return_value.failures = {}
            setup_host.main()
        self.assertEqual(os.listdir(root), ["data"])
        self.assertEqual(os.listdir(root / "data"), ["upgrade.local.json"])

    def test_the_example_settings_use_the_folder_of_the_project(self):
        """Someone copies .env.example and only adds the token."""
        example = (ROOT / ".env.example").read_text(encoding="utf-8")
        filled = example.replace("TELEGRAM_BOT_TOKEN=", "TELEGRAM_BOT_TOKEN=made-up")
        root = program(self.root / "TeleChant")
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import bot, setup_host, os;"
            "values = setup_host.read_settings(bot.DIRECTORY / '.env');"
            "print(bot.COMFY_DIR, os.environ['TELEGRAM_BOT_TOKEN'], bot.COMFY_ARGS,"
            " sorted(k for k in values if k.startswith(('COMFY', 'TELE'))), sep='|')"
        )
        shown = {}
        for name, text in (
            ("example", filled),
            ("defaults", filled.replace("# COMFY_", "COMFY_")),
            ("only a token", "TELEGRAM_BOT_TOKEN=made-up"),
        ):
            (root / ".env").write_text(text, encoding="utf-8")
            kept = {k: v for k, v in os.environ.items() if not k.startswith("COMFY")}
            kept.pop("TELEGRAM_BOT_TOKEN", None)
            result = subprocess.run(
                [sys.executable, "-c", code, str(root)],
                capture_output=True,
                text=True,
                env=kept,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            shown[name] = result.stdout.strip().split("|")
        self.assertEqual(shown["example"][0], str(root / "ComfyUI"))
        self.assertEqual(shown["example"], shown["only a token"])
        self.assertEqual(shown["example"][3], "['TELEGRAM_BOT_TOKEN']")
        # What the example calls a default is the default.
        self.assertEqual(shown["example"][:3], shown["defaults"][:3])
        self.assertIn(
            f'os.environ.get("COMFY_IDLE_MINUTES", "{self.minutes(example)}")',
            (ROOT / "bot.py").read_text(encoding="utf-8"),
        )

    @staticmethod
    def minutes(example):
        [line] = [l for l in example.splitlines() if "COMFY_IDLE_MINUTES=" in l]
        return line.split("=")[1]

    def test_old_files_beside_the_program_are_not_used(self):
        root = program(self.root / "TeleChant")
        for name in ("rooms.-100.json", "owner.local.json", "workflow.local.json"):
            (root / name).write_text("{}")
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import bot;"
            "print(bot.WORKFLOW.exists(), list(bot.ROOMS_FILE.parent.glob('*')))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code, str(root)], capture_output=True, text=True
        )
        self.assertEqual(result.stdout.strip(), "False []", result.stderr)
        self.assertFalse((root / "data").exists())  # Importing creates nothing.
        self.assertEqual((root / "rooms.-100.json").read_text(), "{}")

    @unittest.skipIf(os.name == "nt", "Windows has other rights")
    def test_only_the_owner_can_read_the_folder(self):
        folder = self.root / "data"
        folder.mkdir()
        folder.chmod(0o755)  # Such as from a shell that writes the log there.
        (folder / "bot.log").write_text("log")
        self.assertEqual(prepare_data(folder), folder)
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(os.listdir(folder), ["bot.log"])

    def test_a_folder_that_cannot_be_used_stops_the_start(self):
        def file(place):
            place.write_text("mine")

        def dangling(place):
            place.symlink_to(self.root / "gone")

        def no_parent(place):
            self.root.chmod(0o500)

        def read_only(place):
            place.mkdir()
            stat = patch.object(
                data_files.tempfile, "TemporaryFile", side_effect=PermissionError("/x")
            )
            stat.start()
            self.addCleanup(stat.stop)

        cases = [file, dangling, read_only]
        if os.name != "nt" and os.geteuid():
            cases.insert(0, no_parent)
        for case in cases:
            with self.subTest(case.__name__):
                place = self.root / "data"
                if place.is_symlink() or place.is_file():
                    place.unlink()
                case(place)
                try:
                    with self.assertRaises(DataFolderError) as raised:
                        prepare_data(place)
                    self.assertNotIn(str(self.root), str(raised.exception))
                    with (
                        patch.object(bot, "DATA", place),
                        patch.object(bot, "upgrade_settings") as upgrade,
                        patch.object(bot, "poll_bot") as poll,
                        self.assertRaisesRegex(SystemExit, "Correct it"),
                    ):
                        bot.main()
                    upgrade.assert_not_called()
                    poll.assert_not_called()
                    with (
                        patch.object(setup_host, "ROOT", self.root),
                        patch.object(
                            setup_host, "file_lock", lambda *a, **k: patch.dict({})
                        ),
                        patch.object(setup_host, "setup") as setup,
                        patch("sys.argv", ["setup_host.py"]),
                        self.assertRaisesRegex(SystemExit, "Setup failed"),
                    ):
                        setup_host.main()
                    setup.assert_not_called()
                finally:
                    self.root.chmod(0o700)
        self.assertFalse((self.root / "rooms.json").exists())

    def test_a_link_from_the_folder_to_env_is_no_workflow(self):
        """The repair must not write into the settings of the program."""
        root, folder = self.root, self.root / "data"
        folder.mkdir()
        (root / ".env").write_text("TELEGRAM_BOT_TOKEN=made-up")
        workflow = folder / "workflow.local.json"
        workflow.symlink_to(root / ".env")
        with self.assertRaises(setup_host.WorkflowAccessError):
            setup_host.refuse_shared(workflow)
        setup_host.json_replace(workflow, {"new": 1}, (root / ".env").read_bytes())
        self.assertEqual((root / ".env").read_text(), "TELEGRAM_BOT_TOKEN=made-up")

    @unittest.skipUnless(shutil.which("git"), "Git is not installed")
    def test_git_ignores_the_folder_and_what_the_program_leaves_outside(self):
        (self.root / ".gitignore").write_bytes((ROOT / ".gitignore").read_bytes())
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        ignored = [
            *("data", "data/rooms.-1.json", "data/bot.log", ".env", ".venv/x"),
            *("__pycache__/x.pyc", "tests/__pycache__/x.pyc", "ComfyUI/main.py"),
            *(".ComfyUI.telechant-install.json", ".telechant-abc"),
        ]
        shown = [".env.example", "bot.py", "examples/image-to-text.json", "tests/data"]
        result = subprocess.run(
            ["git", "check-ignore", "--no-index", *ignored, *shown],
            cwd=self.root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.stdout.split(), ignored)
        (self.root / "elsewhere").mkdir()
        (self.root / "data").symlink_to(self.root / "elsewhere")  # Also a link.
        result = subprocess.run(
            ["git", "check-ignore", "data"], cwd=self.root, capture_output=True
        )
        self.assertEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
