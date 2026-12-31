"""Child processes get only the variables that they need."""

import ast
import json
import os
import runpy
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests import guard  # noqa: F401  It is installed on import.
from app.comfy import comfy_launch, state
from app.comfy import process as comfy_process
from app.paths import PROJECT
from app.setup import engine, first_start, portable_git, releases, tagger_node
from app.storage.files import SetupError

ROOT = PROJECT


class ChildProcessTest(unittest.TestCase):
    def test_comfy_cli_finds_scripts_in_current_conda_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            conda = root / "conda"
            scripts = conda / "Scripts"
            working = root / "working"
            path_bin = root / "path-bin"
            for folder in (scripts, working, path_bin):
                folder.mkdir(parents=True)
                fake = folder / state._COMFY_NAME
                fake.touch()
                fake.chmod(0o755)
            python = conda / "python.exe"
            python.touch()
            comfy = scripts / state._COMFY_NAME
            path_comfy = path_bin / comfy.name
            with (
                patch.dict(
                    os.environ,
                    {
                        "CONDA_PREFIX": str(conda),
                        "PATH": os.pathsep.join((str(path_bin), str(scripts))),
                    },
                    clear=True,
                ),
                patch.object(sys, "executable", str(python)),
                patch.object(sysconfig, "get_path", return_value=str(scripts)),
                patch("app.paths.HOME", root),
                patch("app.storage.data_files.DATA", root / "data"),
            ):
                previous = Path.cwd()
                os.chdir(working)
                try:
                    self.assertEqual(releases.find_program(comfy.name), str(path_comfy))
                    self.assertEqual(runpy.run_path(state.__file__)["COMFY_CLI"], comfy)

                    comfy.unlink()
                    path_comfy.unlink()
                    os.environ["PATH"] = os.pathsep.join((".", ""))
                    self.assertIsNone(runpy.run_path(state.__file__)["COMFY_CLI"])
                finally:
                    os.chdir(previous)

    def test_app_child_commands_do_not_search_for_bare_names(self):
        # These commands come from workspace interpreters, bundled paths or
        # explicit PATH lookups. The two generic runners take those commands.
        resolved = {
            "comfy/comfy_launch.py": {"str(plan.python)", "str(python)"},
            "comfy/process.py": {"state.COMFY_CLI", "command"},
            "setup/engine.py": {
                "str(python)",
                "str(smi)",
                "shell",
                "executable",
                "*uv",
            },
            "setup/folder_picker.py": {"argv"},
            "setup/portable_git.py": {"executable"},
            "setup/releases.py": {"arguments"},
            "setup/tagger_node.py": {"str(python)"},
        }
        app = ROOT / "app"
        sources = [
            (p.relative_to(app).as_posix(), p.read_bytes()) for p in app.rglob("*.py")
        ]
        sources.append(("setup/engine.py", engine.INSTALL))
        for filename, source in sources:
            for call in ast.walk(ast.parse(source)):
                if not isinstance(call, ast.Call):
                    continue
                name = ast.unparse(call.func)
                location = f"{filename}:{call.lineno}"
                self.assertNotEqual(name.rsplit(".", 1)[-1], "which", location)
                if name not in {
                    "subprocess.run",
                    "subprocess.Popen",
                    "subprocess.call",
                    "subprocess.check_call",
                    "subprocess.check_output",
                }:
                    continue
                command = call.args[0]
                if isinstance(command, (ast.List, ast.Tuple)):
                    command = command.elts[0]
                if isinstance(command, ast.Constant) and isinstance(command.value, str):
                    self.assertTrue(
                        PurePosixPath(command.value).is_absolute()
                        or PureWindowsPath(command.value).is_absolute(),
                        location,
                    )
                else:
                    self.assertIn(
                        ast.unparse(command),
                        resolved.get(filename, set()) | {"sys.executable"},
                        location,
                    )

    def test_cancelled_startup_check_kills_its_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            venv = root / ".venv"
            child = MagicMock()
            child.__enter__.return_value = child
            child.communicate.side_effect = KeyboardInterrupt
            with (
                patch.object(
                    engine, "environments", return_value=[(venv, sys.executable)]
                ),
                patch.object(subprocess, "Popen", return_value=child),
                self.assertRaises(KeyboardInterrupt),
            ):
                engine.check_workspace_start(root, ())
            child.kill.assert_called_once()

    @unittest.skipIf(os.name == "nt", "The probe uses executable POSIX fixtures.")
    def test_comfy_install_child_resolves_tools_outside_active_environments(self):
        probe = """
import json
import os
import shutil
import subprocess
from comfy_cli._safe_exec import resolve_binary, resolve_required_binary

git = resolve_required_binary("git")
print(json.dumps({
    "git": git,
    "git_output": subprocess.check_output([git, "--version"], text=True).strip(),
    "gitpython": os.environ["GIT_PYTHON_GIT_EXECUTABLE"],
    "nvidia-smi": resolve_binary("nvidia-smi"),
    "uv": shutil.which("uv"),
}))
"""
        real_run = subprocess.run
        package = portable_git.package_for("Darwin", "arm64")
        for variable, portable in (
            ("VIRTUAL_ENV", False),
            ("CONDA_PREFIX", False),
            ("CONDA_PREFIX", True),
        ):
            with (
                self.subTest(variable=variable, portable=portable),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory).resolve()
                active = root / "active"
                working = root / "working"
                system = root / "system"
                for folder in (active / "bin", working, system):
                    folder.mkdir(parents=True)
                    for name in ("git", "uv", "nvidia-smi"):
                        file = folder / name
                        value = (
                            engine.COMFY_COMMIT
                            if folder == system
                            else "unexpected tool"
                        )
                        file.write_text(f"#!/bin/sh\nprintf '%s\\n' '{value}'\n")
                        file.chmod(0o755)
                bundled = package.executable(package.destination(root))
                if portable:
                    bundled.parent.mkdir(parents=True)
                    bundled.write_bytes((system / "git").read_bytes())
                    bundled.chmod(0o755)
                original_path = os.pathsep.join(
                    ("", ".", str(active / "bin"), str(system))
                )

                def run_probe(command, *, env, cwd, **options):
                    self.assertEqual(command[:3], [sys.executable, "-I", "-c"])
                    self.assertEqual(
                        env["PATH"].split(os.pathsep),
                        (
                            [str(bundled.parent), str(system)]
                            if portable
                            else [str(system)]
                        ),
                    )
                    result = real_run(
                        [*command[:3], probe],
                        cwd=cwd,
                        env=env,
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    found = json.loads(result.stdout)
                    expected_git = bundled if portable else system / "git"
                    self.assertEqual(found["git"], str(expected_git))
                    self.assertEqual(found["gitpython"], str(expected_git))
                    self.assertEqual(found["git_output"], engine.COMFY_COMMIT)
                    self.assertEqual(found["nvidia-smi"], str(system / "nvidia-smi"))
                    self.assertEqual(found["uv"], str(system / "uv"))
                    return result

                workspace = working / "ComfyUI"
                workspace.mkdir()
                with (
                    patch.dict(
                        os.environ,
                        {variable: str(active), "PATH": original_path},
                        clear=True,
                    ),
                    patch.object(engine, "version", return_value=engine.CLI_VERSION),
                    patch.object(
                        engine, "installer_output", return_value=nullcontext({})
                    ),
                    patch.object(engine, "git_value", return_value=engine.COMFY_COMMIT),
                    patch.object(
                        engine.subprocess, "run", side_effect=run_probe
                    ) as installer,
                ):
                    self.assertEqual(engine.git_executable(), str(system / "git"))
                    engine.install_comfy(
                        workspace,
                        "cpu",
                        workspace / ".venv",
                        git=(package, root) if portable else None,
                    )
                    installer.assert_called_once()
                    self.assertEqual(os.environ["PATH"], original_path)
                    self.assertEqual(os.environ[variable], str(active))

    def test_new_comfy_environment_uses_only_managed_python(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "ComfyUI"
            venv = workspace / ".venv"
            managed = root / "managed" / "python3.13"
            managed.parent.mkdir()
            managed.touch()
            resolver = SimpleNamespace(
                _get_python_binary=lambda _: str(venv / "bin/python")
            )
            modules = {
                "comfy_cli": SimpleNamespace(
                    constants=SimpleNamespace(DEFAULT_CONFIG={"test": None}),
                    resolve_python=resolver,
                ),
                "comfy_cli.cmdline": SimpleNamespace(
                    app=lambda: resolver.ensure_workspace_python(workspace)
                ),
            }
            observed = []

            def comfy_cli(command, *, env, **options):
                self.assertEqual(command[:3], [sys.executable, "-I", "-c"])
                self.assertEqual(
                    env["GIT_PYTHON_GIT_EXECUTABLE"], str(root / "system/git")
                )
                with (
                    patch.dict(os.environ, env, clear=True),
                    patch.object(sys, "argv", ["-c", *command[4:]]),
                    patch.dict(sys.modules, modules),
                    patch.object(subprocess, "run") as run,
                    patch.object(
                        subprocess, "check_output", return_value=str(managed)
                    ) as find,
                ):
                    exec(command[3], {})
                    observed.extend(
                        [run.call_args_list[0], find.call_args, run.call_args_list[1]]
                    )

            with (
                patch.dict(
                    os.environ,
                    {
                        "UV_PYTHON": "python3",
                        "UV_NO_MANAGED_PYTHON": "1",
                        "VIRTUAL_ENV": str(root / ".venv"),
                        "PYTHONHOME": str(root),
                        "PYTHONPATH": str(root),
                        "CONDA_PREFIX": str(root),
                    },
                ),
                patch.object(engine, "version", return_value=engine.CLI_VERSION),
                patch.object(engine, "installer_output", return_value=nullcontext({})),
                patch.object(engine, "git_value", return_value=engine.COMFY_COMMIT),
                patch.object(
                    engine, "find_program", return_value=str(root / "system/git")
                ),
                patch.object(subprocess, "run", side_effect=comfy_cli),
            ):
                engine.install_comfy(workspace, "cpu", venv)
            for call in observed:
                self.assertEqual(call.args[0][:4], [sys.executable, "-I", "-m", "uv"])
                env = call.kwargs["env"]
                self.assertEqual(
                    env["UV_PYTHON_INSTALL_DIR"], str(workspace / ".uv-python")
                )
                for name in (
                    "UV_PYTHON",
                    "UV_NO_MANAGED_PYTHON",
                    "VIRTUAL_ENV",
                    "PYTHONHOME",
                    "PYTHONPATH",
                    "CONDA_PREFIX",
                ):
                    self.assertNotIn(name, env)
            self.assertIn("--managed-python", observed[-1].args[0])
            self.assertEqual(observed[-1].args[0][-2:], [str(managed), str(venv)])

    def test_tagger_installs_only_in_the_supplied_python(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entry = root / "__init__.py"
            entry.touch()
            python = root / ".venv/bin/python"
            with (
                patch.object(tagger_node, "has_tagger_packages", return_value=False),
                patch.object(
                    tagger_node, "installer_output", return_value=nullcontext({})
                ),
                patch.object(tagger_node, "verify_tagger_installation"),
                patch.object(subprocess, "run") as run,
            ):
                tagger_node.install_tagger(
                    root,
                    (),
                    entry,
                    python,
                    root,
                    {"UV_PYTHON": "python3", "VIRTUAL_ENV": "other"},
                    (),
                )
            args = run.call_args.args[0]
            self.assertEqual(args[:4], [sys.executable, "-I", "-m", "uv"])
            self.assertEqual(args[args.index("--python") + 1], str(python))
            self.assertIn("--no-python-downloads", args)
            self.assertNotIn("UV_PYTHON", run.call_args.kwargs["env"])
            self.assertNotIn("VIRTUAL_ENV", run.call_args.kwargs["env"])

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
            "graphics card": lambda: engine.host_backend("Windows", "AMD64", None),
        }
        if os.name != "nt":
            starts["macOS language"] = first_start.mac_language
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
                    patch.object(engine, "find_program", return_value="powershell"),
                ):
                    try:
                        start()
                    except SetupError:
                        self.assertEqual(name, "graphics card")  # There is none.
                    lines = set(report.read_text().splitlines())
                    self.assertEqual(lines, {"False True False"})


if __name__ == "__main__":
    unittest.main()
