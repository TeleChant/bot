"""Child processes get only the variables that they need."""

import ast
import json
import os
import runpy
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from importlib.metadata import version
from inspect import signature
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests.process_helpers import kill_tree, send_ctrl_c
from tests import guard  # noqa: F401  It is installed on import.
from app.comfy import comfy_launch, state
from app.comfy import process as comfy_process
from app.paths import PROJECT
from app.setup import engine, first_start, portable_git, releases, tagger_node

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
                "command",
                "str(python)",
                "executable",
                "*uv",
            },
            "setup/folder_picker.py": {"argv"},
            "setup/gpus.py": {"command"},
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

    def test_startup_check_prints_unicode_paths_with_a_narrow_system_encoding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "中文-日本語"
            root.mkdir()
            (root / "main.py").write_text(
                "import sys\n"
                "if not sys.flags.utf8_mode:\n"
                "    sys.stdout.reconfigure(encoding='cp1252')\n"
                "print(__file__)\n",
                encoding="utf-8",
            )
            run = engine.run_install_command

            def narrow_system(command, **options):
                script = command.index(str(root / "main.py"))
                return run(
                    [*command[:script], "-X", "utf8=0", *command[script:]], **options
                )

            with (
                patch.object(engine.platform, "system", return_value="Windows"),
                patch.object(
                    engine,
                    "environments",
                    return_value=[(root / ".venv", sys.executable)],
                ),
                patch.object(engine, "run_install_command", side_effect=narrow_system),
            ):
                engine.check_workspace_start(root, ())

    def test_both_install_waits_stop_when_sleep_receives_ctrl_c(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            command = [sys.executable, "-I", "-c", ""]
            runners = {
                "startup check": lambda: engine.run_install_command(
                    command, timeout=5, capture_output=True
                ),
                "installation": lambda: engine.wait_for_install(
                    command,
                    root,
                    os.environ,
                    {},
                    None,
                    None,
                    None,
                    lambda: None,
                ),
            }
            for name, run in runners.items():
                with self.subTest(name=name):
                    child = MagicMock(returncode=None, stdin=None)
                    child.poll.return_value = None
                    child.wait.side_effect = AssertionError("The installer used wait")
                    child.communicate.side_effect = AssertionError(
                        "The installer used communicate"
                    )
                    with (
                        patch.object(subprocess, "Popen", return_value=child),
                        patch.object(engine, "installer_children", return_value=()),
                        patch.object(engine, "sleep", side_effect=KeyboardInterrupt),
                        self.assertRaises(KeyboardInterrupt),
                    ):
                        run()
                    child.kill.assert_called_once()
                    child.wait.assert_not_called()
                    child.communicate.assert_not_called()

    def test_installer_captures_large_output_and_checks_exit(self):
        command = [
            sys.executable,
            "-I",
            "-c",
            "import sys; sys.stdout.buffer.write(b'x' * 1048576); "
            "sys.stderr.buffer.write(b'y' * 1048576); sys.exit(7)",
        ]
        result = engine.run_install_command(command, capture_output=True, timeout=15)
        self.assertEqual(
            (result.returncode, result.stdout, result.stderr),
            (7, b"x" * 1048576, b"y" * 1048576),
        )
        with self.assertRaises(subprocess.CalledProcessError) as failed:
            engine.run_install_command(
                command, capture_output=True, timeout=15, check=True
            )
        self.assertEqual(failed.exception.returncode, 7)

        command[-1] = r"import sys; sys.stdout.buffer.write(b'\xe9\r\n')"
        result = engine.run_install_command(
            command, capture_output=True, encoding="cp1252", timeout=15, check=True
        )
        self.assertEqual((result.stdout, result.stderr), ("é\n", ""))

    def test_installer_timeout_stops_the_child(self):
        command = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]
        with self.assertRaises(subprocess.TimeoutExpired) as expired:
            engine.run_install_command(command, capture_output=True, timeout=0.2)
        self.assertEqual(expired.exception.cmd, command)
        self.assertEqual(expired.exception.timeout, 0.2)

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

                def run_probe(
                    command,
                    cwd,
                    env,
                    output,
                    events,
                    scratch,
                    progress,
                    warn,
                    *,
                    workspace,
                ):
                    self.assertEqual(command[:3], [sys.executable, "-I", "-c"])
                    self.assertEqual(
                        [env[key] for key in ("TMPDIR", "TEMP", "TMP")],
                        [str(scratch)] * 3,
                    )
                    self.assertEqual(scratch.parent, events.parent)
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
                        engine, "wait_for_install", side_effect=run_probe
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

    def test_locked_comfy_cli_supports_install_steps(self):
        from comfy_cli.command import install

        self.assertEqual(version("comfy-cli"), engine.CLI_VERSION)
        signature(install.clone_comfyui).bind(url=None, repo_dir=None)
        signature(install.ensure_workspace_python).bind(None)
        call = signature(install.pip_install_comfyui_dependencies).bind(
            *([None] * 6), python=None, rocm_version=None, cuda_tag=None
        )
        self.assertIn("skip_requirement", call.arguments)
        self.assertIn("skip_torch_or_directml", call.arguments)

    def test_install_steps_fall_back_before_installing(self):
        def dependencies(
            repo,
            gpu,
            platform,
            cuda,
            skip_torch_or_directml,
            skip_requirement,
            *,
            python,
            rocm_version,
            cuda_tag,
        ):
            return skip_torch_or_directml, skip_requirement

        for missing in (
            None,
            "clone_comfyui",
            "ensure_workspace_python",
            "pip_install_comfyui_dependencies",
            "flags",
            "events",
            "pip failure",
        ):
            with (
                self.subTest(missing=missing),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                events = root if missing == "events" else root / "events"
                python = root / "python"
                python.touch()
                pip = MagicMock(spec=dependencies, side_effect=dependencies)
                # inspect.signature needs the real callable's positional interface.
                pip.__signature__ = signature(dependencies)
                if missing == "pip failure":
                    pip.side_effect = RuntimeError("pip failed")
                resolver = SimpleNamespace(_get_python_binary=lambda _: str(python))
                install = SimpleNamespace(
                    clone_comfyui=lambda url, repo_dir: Path(repo_dir).mkdir(),
                    ensure_workspace_python=lambda _: str(python),
                    pip_install_comfyui_dependencies=pip,
                )
                if missing == "flags":
                    del pip.__signature__
                    pip.__signature__ = signature(lambda *args, **kwargs: None)

                workspace = root / "ComfyUI"

                def cli():
                    if hasattr(install, "clone_comfyui"):
                        install.clone_comfyui(url="fixture", repo_dir=str(workspace))
                    if hasattr(install, "ensure_workspace_python"):
                        install.ensure_workspace_python(root)
                    getattr(install, "pip_install_comfyui_dependencies", pip)(
                        root,
                        None,
                        None,
                        None,
                        False,
                        False,
                        python=python,
                        rocm_version=None,
                        cuda_tag=None,
                    )

                if missing in vars(install):
                    delattr(install, missing)
                modules = {
                    "comfy_cli": SimpleNamespace(
                        constants=SimpleNamespace(DEFAULT_CONFIG={}),
                        resolve_python=resolver,
                    ),
                    "comfy_cli.command": SimpleNamespace(install=install),
                    "comfy_cli.cmdline": SimpleNamespace(app=cli),
                }
                with (
                    patch.dict(sys.modules, modules),
                    patch.object(
                        sys, "argv", ["-c", directory, "3.13", directory, str(events)]
                    ),
                ):
                    if missing == "pip failure":
                        with self.assertRaisesRegex(RuntimeError, "pip failed"):
                            exec(engine.INSTALL, {})
                    else:
                        exec(engine.INSTALL, {})
                self.assertEqual(workspace.is_dir(), missing != "clone_comfyui")
                self.assertFalse(
                    workspace.with_name("ComfyUI.telechant-download").exists()
                )
                self.assertEqual(
                    [call.args[4:6] for call in pip.call_args_list],
                    (
                        [(False, True), (True, False)]
                        if missing is None
                        else (
                            [(False, True)]
                            if missing == "pip failure"
                            else [(False, False)]
                        )
                    ),
                )
                if missing is None:
                    self.assertEqual(
                        [
                            (fields[0], fields[2])
                            for line in events.read_text(encoding="ascii").splitlines()
                            if (fields := line.split())
                        ],
                        [
                            ("source", "0"),
                            ("source", "1"),
                            ("python", "0"),
                            ("python", "1"),
                            ("torch", "0"),
                            ("torch", "1"),
                            ("packages", "0"),
                            ("packages", "1"),
                        ],
                    )

    def fake_source_install(self, workspace, clone, *args):
        install = SimpleNamespace(clone_comfyui=clone)

        def cli():
            if not workspace.exists():
                install.clone_comfyui(url="fixture", repo_dir=str(workspace))

        modules = {
            "comfy_cli": SimpleNamespace(
                constants=SimpleNamespace(DEFAULT_CONFIG={}),
                resolve_python=SimpleNamespace(),
            ),
            "comfy_cli.command": SimpleNamespace(install=install),
            "comfy_cli.cmdline": SimpleNamespace(app=cli),
        }
        with (
            patch.dict(sys.modules, modules),
            patch.object(
                sys,
                "argv",
                [
                    "-c",
                    str(workspace.parent),
                    "3.13",
                    str(workspace / ".venv"),
                    "",
                    *args,
                ],
            ),
        ):
            exec(engine.INSTALL, {})

    def test_clone_uses_next_name_without_touching_unverified_download_folders(self):
        for kind in (
            "folder",
            "file",
            "link",
            "other files",
            "linked mark",
            "linked repo",
            "mount",
        ):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                workspace = root / "ComfyUI"
                holder = root / "ComfyUI.telechant-download"
                called = []

                def clone(url, repo_dir):
                    called.append(Path(repo_dir))
                    Path(repo_dir).mkdir()
                    (Path(repo_dir) / "main.py").touch()

                marker = holder / "created-by-telechant"
                if kind == "file":
                    protected = holder
                elif kind == "link":
                    target = root / "user"
                    target.mkdir()
                    try:
                        holder.symlink_to(target, target_is_directory=True)
                    except OSError as error:
                        if os.name == "nt":
                            self.skipTest(
                                f"Cannot create a fixture link: {type(error).__name__}"
                            )
                        raise
                    protected = target / "notes"
                else:
                    holder.mkdir()
                    protected = holder / "notes"
                    if kind in ("other files", "mount", "linked repo"):
                        marker.touch()
                    if kind == "mount":
                        (holder / "repo").mkdir()
                        protected = holder / "repo" / "notes"
                    elif kind in ("linked mark", "linked repo"):
                        target = root / "user"
                        if kind == "linked repo":
                            target.mkdir()
                            link = holder / "repo"
                            protected = target / "notes"
                        else:
                            target.touch()
                            link = marker
                            protected = target
                        try:
                            link.symlink_to(target, target_is_directory=target.is_dir())
                        except OSError as error:
                            if os.name == "nt":
                                self.skipTest(
                                    f"Cannot create a fixture link: {type(error).__name__}"
                                )
                            raise
                protected.write_bytes(b"" if kind == "linked mark" else b"mine")
                mount = os.path.ismount
                with patch.object(
                    os.path,
                    "ismount",
                    side_effect=lambda path: (
                        kind == "mount" and Path(path) == holder / "repo"
                    )
                    or mount(path),
                ):
                    self.fake_source_install(workspace, clone)

                self.assertEqual(
                    called, [root / "ComfyUI.telechant-download-2" / "repo"]
                )
                self.assertTrue((workspace / "main.py").is_file())
                self.assertEqual(
                    protected.read_bytes(), b"" if kind == "linked mark" else b"mine"
                )
                if kind in ("link", "linked mark", "linked repo"):
                    self.assertTrue(
                        {
                            "link": holder,
                            "linked mark": marker,
                            "linked repo": holder / "repo",
                        }[kind].is_symlink()
                    )

    def test_clone_reuses_marked_download_with_read_only_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "ComfyUI"
            holder = root / "ComfyUI.telechant-download"
            part = holder / "repo"
            part.mkdir(parents=True)
            (holder / "created-by-telechant").touch()
            old = part / "object"
            old.write_bytes(b"old")
            old.chmod(0o444)

            def clone(url, repo_dir):
                self.assertEqual(Path(repo_dir), part)
                self.assertFalse(part.exists())
                part.mkdir()
                (part / "main.py").touch()

            self.fake_source_install(workspace, clone)
            self.assertTrue((workspace / "main.py").exists())
            self.assertFalse(holder.exists())

    def test_staged_clone_can_resume_after_interruption_at_each_phase(self):
        for phase in ("clone", "checkout", "rename", "marker"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                workspace = root / "ComfyUI"
                holder = root / "ComfyUI.telechant-download"
                part = holder / "repo"
                renames, removes = os.rename, os.remove
                interrupted = True

                def clone(url, repo_dir):
                    self.assertEqual(Path(repo_dir), part)
                    part.mkdir()
                    (part / "main.py").write_text("fixture", encoding="ascii")
                    if interrupted and phase == "clone":
                        raise KeyboardInterrupt

                def checkout(command, **options):
                    self.assertEqual(
                        command[1:], ["-C", str(part), "checkout", "fixture"]
                    )
                    if interrupted and phase == "checkout":
                        raise KeyboardInterrupt

                def rename(source, target):
                    if interrupted and phase == "rename":
                        raise KeyboardInterrupt
                    renames(source, target)

                def remove(path):
                    if interrupted and phase == "marker":
                        raise KeyboardInterrupt
                    removes(path)

                with (
                    patch.dict(
                        os.environ, {"GIT_PYTHON_GIT_EXECUTABLE": sys.executable}
                    ),
                    patch.object(subprocess, "run", side_effect=checkout),
                    patch.object(os, "rename", side_effect=rename),
                    patch.object(os, "remove", side_effect=remove),
                ):
                    with self.assertRaises(KeyboardInterrupt):
                        self.fake_source_install(
                            workspace, clone, "--commit", "fixture"
                        )
                    self.assertTrue((holder / "created-by-telechant").is_file())
                    self.assertEqual(workspace.exists(), phase == "marker")
                    interrupted = False
                    self.fake_source_install(workspace, clone, "--commit", "fixture")
                self.assertEqual(
                    (workspace / "main.py").read_text(encoding="ascii"), "fixture"
                )
                self.assertFalse(part.exists())

    def test_stopped_source_download_can_clone_again_and_publish_the_pinned_commit(
        self,
    ):
        git = next(
            (
                candidate
                for folder in os.get_exec_path()
                if Path(folder).is_absolute()
                and (candidate := shutil.which("git", path=folder))
                and Path(candidate).resolve()
                not in (Path("/usr/bin/git"), Path("/bin/git"))
            ),
            None,
        )
        if git is None:
            self.skipTest("A non-system Git is not available on PATH")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, workspace = root / "repo", root / "ComfyUI"
            part = root / "ComfyUI.telechant-download" / "repo"
            source.mkdir()
            env = {**os.environ, "GIT_PYTHON_GIT_EXECUTABLE": git}

            def git_call(cwd, *args):
                return subprocess.check_output(
                    [git, *args], cwd=cwd, env=env, text=True
                ).strip()

            git_call(source, "init")
            git_call(source, "config", "user.email", "fixture@example.test")
            git_call(source, "config", "user.name", "Fixture")
            git_call(source, "config", "commit.gpgSign", "false")
            (source / "main.py").write_text("first\n", encoding="ascii")
            git_call(source, "add", "main.py")
            git_call(source, "commit", "-m", "first")
            commit = git_call(source, "rev-parse", "HEAD")
            (source / "main.py").write_text("second\n", encoding="ascii")
            git_call(source, "commit", "-am", "second")
            wrapper = r"""
import os, sys, time
from pathlib import Path
from types import SimpleNamespace
from comfy_cli.command import install
source, workspace, hold = sys.argv[-3:]
del sys.argv[-3:]
clone = install.clone_comfyui
def stage(url, repo_dir):
    clone(url=url, repo_dir=repo_dir)
    if hold == "hold":
        leftover = Path(repo_dir) / "partial"
        leftover.touch()
        leftover.chmod(0o444)
        Path("source-ready").touch()
        time.sleep(60)
install.clone_comfyui = stage
sys.modules["comfy_cli.cmdline"] = SimpleNamespace(
    app=lambda: install.clone_comfyui(url=source, repo_dir=workspace)
)
"""

            def command(mode):
                return [
                    sys.executable,
                    "-I",
                    "-c",
                    wrapper + engine.INSTALL,
                    str(root),
                    "3.13",
                    str(workspace / ".venv"),
                    "",
                    "--commit",
                    commit,
                    str(source),
                    str(workspace),
                    mode,
                ]

            ready = root / "source-ready"
            with ThreadPoolExecutor(1) as worker:
                job = worker.submit(
                    engine.run_install_command, command("hold"), cwd=root, env=env
                )
                try:
                    deadline = time.monotonic() + 10
                    while (
                        not ready.exists()
                        and not job.done()
                        and time.monotonic() < deadline
                    ):
                        time.sleep(0.02)
                    if job.done():
                        job.result()
                    self.assertTrue(ready.exists())
                    self.assertFalse(workspace.exists())
                finally:
                    engine.abort_installers()
                    try:
                        with self.assertRaises(KeyboardInterrupt):
                            job.result(timeout=10)
                    finally:
                        engine.install_stopping.clear()
            self.assertTrue((part / "partial").exists())
            self.assertFalse(workspace.exists())
            engine.run_install_command(command("resume"), cwd=root, env=env, check=True)
            self.assertEqual(git_call(workspace, "rev-parse", "HEAD"), commit)
            self.assertFalse(part.exists())

    def test_installer_nonzero_exit_is_still_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            command = [sys.executable, "-I", "-c", "raise SystemExit(7)"]
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                engine.wait_for_install(
                    command, directory, os.environ, {}, None, None, None, lambda: None
                )
        self.assertEqual(failure.exception.returncode, 7)

    def test_installer_observes_steps_and_cleans_up_on_interrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            events, scratch = root / "events", root / "downloads"
            events.write_text("torch\n", encoding="ascii")
            scratch.mkdir()
            (scratch / "wheel").write_bytes(b"old")
            process = MagicMock(returncode=None)
            clock = 10
            ticks = 0

            def poll_tick(child, deadline):
                nonlocal clock, ticks
                clock += 2
                ticks += 1
                if ticks == 1:
                    (scratch / "wheel").write_bytes(b"old+new")
                elif ticks == 2:
                    events.write_text("torch\npackages\n", encoding="ascii")
                else:
                    raise KeyboardInterrupt
                return False

            progress = MagicMock()
            with (
                patch.object(engine.subprocess, "Popen", return_value=process),
                patch.object(engine, "kill_installer") as stop,
                patch.object(engine, "installer_children", return_value=()),
                patch.object(engine, "poll_installer", side_effect=poll_tick),
                patch.object(engine, "monotonic", lambda: clock),
                self.assertRaises(KeyboardInterrupt),
            ):
                engine.wait_for_install(
                    [], root, {}, {}, events, scratch, progress, lambda: None
                )
            updates = [call.args for call in progress.call_args_list]
            self.assertIn(("torch", 4), updates)
            self.assertEqual(updates[-1], ("packages", 0))
            stop.assert_called_once_with(process, set())

    def test_install_download_activity_requires_a_new_peak(self):
        from app.setup import install_progress

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            events = root / "events"
            events.write_text("torch\n", encoding="ascii")
            tracker = install_progress.Installation()
            process = MagicMock(returncode=None)
            clock = 10
            observed = []
            sizes = [
                None,
                100,
                1_000_000_100,
                800_000_100,
                None,
                800_000_100,
                1_000_000_100,
                10,
                5,
                1_100_000_100,
                None,
                20,
            ]

            def poll_tick(child, deadline):
                nonlocal clock
                report = tracker.current
                observed.append((report.step, report.downloaded, report.activity))
                if len(observed) == len(sizes):
                    process.returncode = 0
                    return True
                clock += 2
                if len(observed) == 10:
                    events.write_text("torch\npackages\n", encoding="ascii")
                return False

            with (
                patch.object(engine, "temporary_size", side_effect=sizes),
                patch.object(engine, "installer_children", return_value=()),
                patch.object(engine, "poll_installer", side_effect=poll_tick),
                patch.object(engine, "monotonic", lambda: clock),
                patch.object(install_progress, "monotonic", lambda: clock),
            ):
                engine.watch_installer(
                    process, events, root, tracker.update, tracker.warn, set()
                )

            self.assertEqual(
                observed,
                [
                    ("torch", None, 10),
                    ("torch", 0, 10),
                    ("torch", 1_000_000_000, 14),
                    *[("torch", 1_000_000_000, 14)] * 6,
                    ("torch", 1_100_000_000, 28),
                    ("packages", None, 30),
                    ("packages", 0, 30),
                ],
            )

    def test_source_and_python_downloads_refresh_activity_without_counting_bytes(self):
        from app.setup import install_progress

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "ComfyUI"
            pack = (
                root
                / "ComfyUI.telechant-download"
                / "repo"
                / ".git"
                / "objects"
                / "pack"
            )
            uv = workspace / ".uv-python"
            events, scratch = root / "events", root / "downloads"
            pack.mkdir(parents=True)
            scratch.mkdir()
            events.write_text("source\n", encoding="ascii")
            tracker = install_progress.Installation()
            process = MagicMock(returncode=None)
            clock = 10
            observed = []

            def poll_tick(child, deadline):
                nonlocal clock
                report = tracker.current
                observed.append((report.step, report.downloaded, report.activity))
                sample = len(observed)
                if sample == 1:
                    (pack / "tmp_pack_fixture").write_bytes(b"source")
                elif sample == 2:
                    events.write_text("source\npython\n", encoding="ascii")
                elif sample == 3:
                    uv.mkdir(parents=True)
                    (uv / "archive").write_bytes(b"python")
                elif sample == 4:
                    events.write_text("source\npython\npackages\n", encoding="ascii")
                elif sample == 5:
                    (uv / "archive").write_bytes(b"more bytes")
                else:
                    process.returncode = 0
                    return True
                clock += 2
                return False

            with (
                patch.object(engine, "status", SimpleNamespace(installation=tracker)),
                patch.object(engine, "installer_children", return_value=()),
                patch.object(engine.InstallerCPU, "observe"),
                patch.object(engine, "poll_installer", side_effect=poll_tick),
                patch.object(engine, "monotonic", lambda: clock),
                patch.object(install_progress, "monotonic", lambda: clock),
                patch.object(
                    engine, "temporary_size", wraps=engine.temporary_size
                ) as measure,
            ):
                engine.watch_installer(
                    process,
                    events,
                    scratch,
                    tracker.update,
                    tracker.warn,
                    set(),
                    workspace=workspace,
                )
            self.assertEqual(
                observed,
                [
                    ("source", 0, 10),
                    ("source", 0, 12),
                    ("python", 0, 14),
                    ("python", 0, 16),
                    ("packages", 0, 18),
                    ("packages", 0, 18),
                ],
            )
            self.assertEqual(
                [entry.args for entry in measure.call_args_list],
                [
                    (scratch, 10.2),
                    (pack, 10.2),
                    (scratch, 12.2),
                    (pack, 12.2),
                    (scratch, 14.2),
                    (uv, 14.2),
                    (scratch, 16.2),
                    (uv, 16.2),
                    (scratch, 18.2),
                    (scratch, 20.2),
                ],
            )

    def test_installer_stall_uses_cpu_but_ignores_retry_logs_and_disk_pressure(self):
        from app.setup import install_progress

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            events = root / "events"
            scratch = root / "downloads"
            scratch.mkdir()
            events.write_text("torch\n", encoding="ascii")
            workloads = {
                "retrying": (
                    "import time\n"
                    "for _ in range(10):\n"
                    "    with open('install.log', 'a', encoding='ascii') as log:\n"
                    "        log.write('Retrying download\\n')\n"
                    "    time.sleep(0.25)\n"
                ),
                "computing": (
                    "import subprocess, sys\n"
                    "subprocess.run([sys.executable, '-I', '-c', "
                    "'import time\\nend = time.monotonic() + 2.5\\n"
                    "while time.monotonic() < end: sum(range(5000))'], check=True)\n"
                ),
            }

            for name, workload in workloads.items():
                with (
                    self.subTest(workload=name),
                    patch.object(install_progress, "STALL_SECONDS", 0.85),
                    patch.object(engine, "CPU_WINDOW_SECONDS", 2),
                    patch.object(engine, "CPU_WORK_SECONDS", 0.08),
                    patch.object(
                        shutil,
                        "disk_usage",
                        side_effect=[
                            SimpleNamespace(free=10**9),
                            SimpleNamespace(free=0),
                        ],
                    ) as disk_usage,
                    engine.status.installing() as tracker,
                ):
                    engine.wait_for_install(
                        [sys.executable, "-I", "-c", workload],
                        root,
                        os.environ,
                        {},
                        events,
                        scratch,
                        tracker.update,
                        tracker.warn,
                    )
                    self.assertEqual(
                        tracker.current.stalled(time.monotonic()), name == "retrying"
                    )
                    disk_usage.assert_not_called()
            self.assertEqual(
                (root / "install.log").read_text(encoding="ascii").splitlines(),
                ["Retrying download"] * 10,
            )

    def check_installer_interrupt(self, mode):
        from tests.test_status_screen import BOT
        import psutil

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            fixture = r"""
import json, os, signal, subprocess, sys, time
from pathlib import Path
from types import SimpleNamespace
from app.setup import engine, setup_host
from tests.process_helpers import watch_ctrl_c

root = Path(sys.argv[1])
mode = sys.argv[2]
watch_ctrl_c(root)
code = (
    "import os, subprocess, sys, signal, time; from pathlib import Path; "
    "child = subprocess.Popen([sys.executable, '-c', "
    "'import signal,time; signal.signal(signal.SIGINT, signal.SIG_IGN); time.sleep(60)']); "
    "Path('children').write_text(f'{os.getpid()} {child.pid}'); time.sleep(60)"
)
children = engine.installer_children
def marked(process):
    found = children(process)
    if found and (root / "children").exists():
        (root / "ready").touch()
    return found
engine.installer_children = marked
def install():
    engine.wait_for_install(
        [sys.executable, "-c", code], root, os.environ, {}, None, None, None, lambda: None,
    )

if mode == "cli":
    from contextlib import nullcontext
    # A shell may start the test in the background with SIGINT ignored.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    setup_host.require_home = lambda: None
    setup_host.data_folder = lambda _: root
    setup_host.check_data_format = setup_host.prepare_data = lambda _: None
    setup_host.file_lock = lambda *a, **k: nullcontext()
    setup_host.setup = lambda *a, **k: install()
    setup_host.main(["--workspace", str(root), "--yes"])
"""
            bot = BOT.rsplit("main.telegram_request = telegram", 1)[0]
            bot += r"""
from app.setup.telegram_setup import TelegramSetup
from app.setup.telegram_setup.requests import StartRequest
import threading

class Setup(TelegramSetup):
    def tick(self):
        if not (root / "ready").exists() and self.job is None:
            group = SimpleNamespace(chat_id=-101, language="en")
            start = StartRequest(group, {}, {}, 1)
            self.panels[start.panel] = 123
            self.remember_install(start)
            self.job = start, True, self.executor.submit(install)
        super().tick()

main.TelegramSetup = Setup
main.close_terminal_comfy = lambda **kwargs: None
real_abort = main.abort_installers
def abort():
    if mode == "force" and threading.current_thread() is threading.main_thread():
        (root / "first-stop").touch()
        time.sleep(20)
    real_abort()
main.abort_installers = abort
def telegram(api, method, fields, **kwargs):
    if method == "getMe":
        return {"result": {"username": "test_bot", "id": 900}}
    if method == "getWebhookInfo":
        return {"result": {"url": ""}}
    if method == "getUpdates":
        time.sleep(0.05)
        return {"result": []}
    return {"result": True}
main.telegram_request = telegram
main.run_bot()
"""
            log = root / "output"
            with log.open("w", encoding="utf-8") as output:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        fixture + (bot if mode != "cli" else ""),
                        str(root),
                        mode,
                    ],
                    stdout=output,
                    stderr=output,
                )

            def wait_for(path):
                end = time.monotonic() + 8
                while not path.exists():
                    if process.poll() is not None or time.monotonic() >= end:
                        self.fail(log.read_text(encoding="utf-8", errors="replace"))
                    time.sleep(0.02)

            child = None
            try:
                wait_for(root / "ready")
                child = psutil.Process(int((root / "children").read_text().split()[-1]))
                send_ctrl_c(process, root)
                if mode == "force":
                    wait_for(root / "first-stop")
                    send_ctrl_c(process, root)
                process.wait(timeout=8)
                _, alive = psutil.wait_procs([child], timeout=4)
                self.assertFalse(
                    [p for p in alive if p.status() != psutil.STATUS_ZOMBIE]
                )
                if mode != "cli":
                    records = json.loads(
                        (root / "setup-install.local.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(records[0]["message_id"], 123)
                else:
                    self.assertIn("Setup interrupted.", log.read_text(encoding="utf-8"))
            finally:
                if process.poll() is None:
                    with suppress(OSError):
                        kill_tree(process)
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
                if (root / "children").exists():
                    for pid in (root / "children").read_text().split():
                        with suppress(psutil.NoSuchProcess, OSError):
                            psutil.Process(int(pid)).kill()

    def test_telegram_installer_stops_on_first_ctrl_c(self):
        self.check_installer_interrupt("graceful")

    def test_telegram_installer_stops_on_second_ctrl_c(self):
        self.check_installer_interrupt("force")

    def test_cli_installer_stops_on_ctrl_c(self):
        self.check_installer_interrupt("cli")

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
                "comfy_cli.command": SimpleNamespace(install=SimpleNamespace()),
                "comfy_cli.cmdline": SimpleNamespace(
                    app=lambda: resolver.ensure_workspace_python(workspace)
                ),
            }
            observed = []

            def comfy_cli(
                command, cwd, env, output, events, scratch, progress, warn, *, workspace
            ):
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
                patch.object(engine, "wait_for_install", side_effect=comfy_cli),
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
                patch.object(tagger_node, "run_install_command") as run,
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
                    patch.object(engine, "find_program", return_value=sys.executable),
                ):
                    start()
                    lines = set(report.read_text().splitlines())
                    self.assertEqual(lines, {"False True False"})


if __name__ == "__main__":
    unittest.main()
