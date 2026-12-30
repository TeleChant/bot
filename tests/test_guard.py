"""The guard itself, and that every test is behind it."""

import socket
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from tests import guard

from app.comfy import api as comfy_api
from app.comfy import comfy_launch, state
from app.comfy import process as comfy_process
from app.paths import PROJECT


class GuardTest(unittest.TestCase):
    def blocked(self, action):
        """Check that something is stopped, then forget it, so that this test passes."""
        with self.assertRaises(guard.Blocked):
            action()
        self.assertTrue(guard.found)
        guard.found.clear()

    def test_nothing_reaches_comfyui_or_the_internet(self):
        for action in (
            lambda: comfy_api.request_json("http://127.0.0.1:8188/queue"),
            lambda: comfy_api.request_json("http://localhost:8188/system_stats"),
            comfy_process.comfy_queue,
            comfy_api.tagger_loaded,
            lambda: urllib.request.urlopen("https://api.telegram.org/"),
            lambda: socket.create_connection(("192.0.2.1", 80)),
            lambda: socket.socket().connect_ex(("127.0.0.1", 8188)),
        ):
            self.blocked(action)

    def test_a_server_of_the_test_can_be_reached(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        socket.create_connection(server.getsockname()).close()

    def test_real_config_is_hidden_even_through_an_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            data = root / "data"
            data.mkdir()
            env, owner = root / ".env", data / "owner.local.json"
            env.write_text("TELEGRAM_BOT_TOKEN=fixture")
            owner.write_text('{"owner_id": 42}')
            alias = root / "alias"
            alias.symlink_to(owner)
            with patch.multiple(guard, DATA=data, ENV=env):
                for path in (env, owner, alias):
                    with (
                        self.subTest(path=path.name),
                        self.assertRaisesRegex(FileNotFoundError, "Real Bot settings"),
                    ):
                        path.read_text()
            self.assertEqual(owner.read_text(), '{"owner_id": 42}')

    def test_nothing_changes_the_files_of_this_checkout(self):
        data = PROJECT / "data"
        self.assertEqual(guard.DATA, data.resolve())
        there = data.exists()
        with tempfile.TemporaryDirectory() as folder:
            other = Path(folder) / "file"
            other.touch()
            for action in (
                data.mkdir,
                lambda: (data / "rooms.json").write_text("{}"),
                lambda: (data / "rooms.json").unlink(),
                lambda: other.replace(data / "rooms.json"),
                lambda: (data / "link").symlink_to(other),
                lambda: tempfile.NamedTemporaryFile(dir=data),
                lambda: comfy_launch.save_profile(state.COMFY_PROFILE, "auto"),
            ):
                self.blocked(action)
        self.assertEqual(data.exists(), there)

    def test_a_block_that_the_program_swallows_still_fails(self):
        class Careless(unittest.TestCase):
            def runTest(self):
                try:
                    comfy_process.comfy_queue()
                except BaseException:
                    pass

        result = unittest.TestResult()
        Careless().run(result)
        self.assertEqual(len(result.failures), 1)
        self.assertIn("8188", result.failures[0][1])
        guard.found.clear()

    def test_every_test_is_behind_the_guard(self):
        """A module that runs on its own must install it too."""
        for path in (PROJECT / "tests").glob("test_*.py"):
            text = path.read_text(encoding="utf-8")
            self.assertRegex(text, r"(?m)^(from|import) tests\b", path.name)


if __name__ == "__main__":
    unittest.main()
