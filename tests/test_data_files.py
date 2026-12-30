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

from tests.bot_env import without_environment
import bot
import data_files
import setup_host
from data_files import DataFolderError, prepare_data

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


if __name__ == "__main__":
    unittest.main()
