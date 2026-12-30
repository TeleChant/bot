"""Child processes get only the variables that they need."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import guard  # noqa: F401  It is installed on import.
from app.comfy import comfy_launch, state
from app.comfy import process as comfy_process
from app.paths import PROJECT
from app.setup import engine, first_start, tagger_node
from app.storage.files import SetupError

ROOT = PROJECT


class ChildProcessTest(unittest.TestCase):
    def test_processes_get_only_required_environment(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        report = root / "report"
        code = (
            "import os\n"
            f"with open({str(report)!r}, 'a') as file:\n"
            "    print('TELEGRAM_BOT_TOKEN' in os.environ, 'PATH' in os.environ,"
            " 'BOT_TOKEN' in os.environ, file=file)\n"
        )
        (root / "cm_cli.py").write_text(code)
        launch = comfy_launch.LaunchPlan(
            root, Path(sys.executable), Path(sys.prefix), False, ()
        )
        real = subprocess.Popen

        def python(command, *args, **kwargs):
            """Run the reporting code instead of the program."""
            return real([sys.executable, "-c", code + "print('{}')"], *args, **kwargs)

        starts = {
            "manager": lambda: comfy_launch.manager_settings(launch),
            "probe": lambda: comfy_launch.probe_backend(
                Path(sys.executable), root, (), os.environ
            ),
            "comfy": lambda: comfy_process.comfy("stop"),
            "comfy in an environment": lambda: comfy_process.comfy(
                "stop", environment=root
            ),
            "git": lambda: engine.git_value(root, "status"),
            "packages": lambda: tagger_node.has_tagger_packages(
                sys.executable, root, os.environ
            ),
            "version": lambda: engine.python_version(sys.executable),
            "macOS language": first_start.mac_language,
            "graphics card": lambda: engine.host_backend("Windows", "AMD64", None),
        }
        with (
            patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "fixture-token", "BOT_TOKEN": "fixture-token"},
            ),
            patch.object(state, "COMFY_DIR", root),
            patch.object(state, "COMFY_CLI", Path(sys.executable)),
        ):
            for name, start in starts.items():
                report.unlink(missing_ok=True)
                with (
                    self.subTest(name),
                    patch.object(
                        subprocess, "Popen", real if name == "manager" else python
                    ),
                    patch.object(engine.shutil, "which", return_value="powershell"),
                ):
                    try:
                        start()
                    except SetupError:
                        self.assertEqual(name, "graphics card")  # There is none.
                    lines = set(report.read_text().splitlines())
                    self.assertEqual(lines, {"False True False"})


if __name__ == "__main__":
    unittest.main()
