"""Child processes get only the variables that they need."""

import ast
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bot
import comfy_launch
import setup_host
from tests import guard  # noqa: F401  It is installed on import.

ROOT = Path(__file__).resolve().parents[1]
SOURCES = [*ROOT.glob("*.py"), *ROOT.glob("custom_nodes/**/*.py")]
FILTERS = {"child_environment", "launch_environment"}
STARTERS = {
    *("run", "Popen", "call", "check_call", "check_output"),
    *("getoutput", "getstatusoutput"),
}
SAFE_NAMES = {
    *("PIPE", "DEVNULL", "STDOUT", "SubprocessError", "TimeoutExpired"),
    *("CalledProcessError", "DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP"),
}
MODULES = {"subprocess", "multiprocessing", "pty", "_posixsubprocess"}


def starts_process(name):
    """Return whether a function of os or asyncio starts another program."""
    return name in ("system", "startfile", "fork", "forkpty") or name.startswith(
        ("popen", "exec", "spawn", "posix_spawn", "create_subprocess", "subprocess_")
    )


def problems(source):
    """Return the lines that start a process in a way that this test cannot follow."""
    tree = ast.parse(source)
    found, followed = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for name in node.names:
                module = name.name.split(".")[0]
                plain = name.name == "subprocess" and name.asname in (None, module)
                if module in MODULES and not plain:
                    found.add(node.lineno)
                if name.name in ("os", "asyncio") and name.asname:
                    found.add(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[0]
            names = {name.name for name in node.names}
            if module in MODULES and not names <= SAFE_NAMES:
                found.add(node.lineno)
            if module in ("os", "asyncio") and any(
                starts_process(name) or name in ("*", "subprocess") for name in names
            ):
                found.add(node.lineno)
        elif isinstance(node, ast.Call):
            function = node.func
            if (
                isinstance(function, ast.Attribute)
                and isinstance(function.value, ast.Name)
                and function.value.id == "subprocess"
                and function.attr in STARTERS
            ):
                values = [item.value for item in node.keywords if item.arg == "env"]
                if any(
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id in FILTERS
                    for value in values
                ):
                    followed.add(id(function))
            elif isinstance(function, ast.Name) and function.id == "__import__":
                found.add(node.lineno)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        owner = node.value.id if isinstance(node.value, ast.Name) else None
        if owner == "subprocess" and node.attr not in SAFE_NAMES:
            if id(node) not in followed:
                found.add(node.lineno)
        elif owner == "asyncio" and node.attr == "subprocess":
            found.add(node.lineno)
        elif starts_process(node.attr) and (
            owner in ("os", "asyncio") or node.attr.startswith(("create_subprocess",))
        ):
            found.add(node.lineno)
    return sorted(found)


class ChildProcessTest(unittest.TestCase):
    def test_every_process_gets_the_common_environment(self):
        self.assertGreater(len(SOURCES), 10)
        for path in SOURCES:
            with self.subTest(path.relative_to(ROOT)):
                self.assertEqual(problems(path.read_text(encoding="utf-8")), [])

    def test_the_check_finds_other_ways(self):
        for source in (
            "subprocess.run(['x'])",
            "subprocess.run(['x'], env=None)",
            "subprocess.run(['x'], env=os.environ)",
            "subprocess.run(['x'], env={**os.environ})",
            "subprocess.run(['x'], env=os.environ.copy())",
            "subprocess.run(['x'], env=env)",
            "subprocess.run(['x'], **options)",
            "subprocess.Popen(['x'], -1, None)",
            "subprocess.check_output(['x'])",
            "subprocess.getoutput('x')",
            "start = subprocess.run",
            "with subprocess.Popen(['x']) as process: pass",
            "import subprocess as other",
            "from subprocess import run",
            "from subprocess import *",
            "import multiprocessing",
            "import pty",
            "os.system('x')",
            "os.popen('x')",
            "os.execv('x', [])",
            "os.spawnl(0, 'x')",
            "os.posix_spawn('x', [], {})",
            "os.startfile('x')",
            "import os as other",
            "from os import system",
            "asyncio.create_subprocess_exec('x')",
            "asyncio.create_subprocess_shell('x')",
            "asyncio.subprocess.create_subprocess_exec('x')",
            "from asyncio import create_subprocess_exec",
            "loop.create_subprocess_exec('x')",
            "__import__('subprocess').run(['x'])",
        ):
            with self.subTest(source):
                self.assertEqual(problems(source), [1])
        for source in (
            "subprocess.run(['x'], env=child_environment(os.environ))",
            "subprocess.Popen(['x'], env=launch_environment(os.environ, folder))",
            "import subprocess",
            "import os, asyncio",
            "except_these = (subprocess.SubprocessError, subprocess.TimeoutExpired)",
            "os.path.join('system', 'x')",
        ):
            with self.subTest(source):
                self.assertEqual(problems(source), [])

    def test_required_environment_is_kept(self):
        given = {
            "TELEGRAM_BOT_TOKEN": "token",
            "PATH": "/bin",
            "HOME": "/home",
            "SystemRoot": "C:/Windows",
            "HTTPS_PROXY": "http://proxy",
            "CUDA_VISIBLE_DEVICES": "0",
            "VIRTUAL_ENV": "/old",
            "CONDA_PREFIX": "/conda",
        }
        kept = {key: given[key] for key in given if key != "TELEGRAM_BOT_TOKEN"}
        self.assertEqual(comfy_launch.child_environment(given), kept)
        del kept["VIRTUAL_ENV"], kept["CONDA_PREFIX"]
        self.assertEqual(comfy_launch.launch_environment(given), kept)
        self.assertEqual(
            comfy_launch.launch_environment(given, Path("/new")),
            {**kept, "VIRTUAL_ENV": str(Path("/new"))},
        )
        self.assertIn("TELEGRAM_BOT_TOKEN", given)

    def test_processes_get_only_required_environment(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        report = root / "report"
        code = (
            "import os\n"
            f"with open({str(report)!r}, 'a') as file:\n"
            "    print('TELEGRAM_BOT_TOKEN' in os.environ, 'PATH' in os.environ,"
            " file=file)\n"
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
            "comfy": lambda: bot.comfy("stop"),
            "comfy in an environment": lambda: bot.comfy("stop", environment=root),
            "git": lambda: setup_host.git_value(root, "status"),
            "packages": lambda: setup_host.has_tagger_packages(
                sys.executable, root, os.environ
            ),
            "version": lambda: setup_host.python_version(sys.executable),
            "graphics card": lambda: setup_host.host_backend("Windows", "AMD64", None),
        }
        with (
            patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "token"}),
            patch.object(bot, "COMFY_DIR", root),
            patch.object(bot, "COMFY_CLI", Path(sys.executable)),
        ):
            for name, start in starts.items():
                report.unlink(missing_ok=True)
                with (
                    self.subTest(name),
                    patch.object(
                        subprocess, "Popen", real if name == "manager" else python
                    ),
                    patch.object(setup_host.shutil, "which", return_value="powershell"),
                ):
                    try:
                        start()
                    except setup_host.SetupError:
                        self.assertEqual(name, "graphics card")  # There is none.
                    lines = set(report.read_text().splitlines())
                    self.assertEqual(lines, {"False True"})


if __name__ == "__main__":
    unittest.main()
