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
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests.process_helpers import kill_tree, send_ctrl_c
from tests.public_comfy import read_only_server
from tests import guard  # noqa: F401  It is installed on import.
from app.comfy import comfy_launch, state
from app.comfy import process as comfy_process
from app.paths import PROJECT
from app.setup import (
    engine,
    first_start,
    portable_git,
    releases,
    setup_host,
    tagger_node,
)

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

    @contextmanager
    def local_checkout(self, root):
        source, workspace = root / "source", root / "ComfyUI 工作"
        source.mkdir()
        profile = root / "fixture profile"
        profile.mkdir()
        env = engine.isolated_install_environment(profile, root)
        try:
            git = engine.git_executable()
        except FileNotFoundError:
            self.skipTest("Git is unavailable")

        def command(cwd, *args):
            return subprocess.check_output(
                [git, *args], cwd=cwd, env=env, text=True, stderr=subprocess.PIPE
            ).strip()

        try:
            command(source, "init")
        except subprocess.CalledProcessError as error:
            if sys.platform == "darwin" and git == "/usr/bin/git":
                self.skipTest("Apple Git is unavailable")
            raise error
        command(source, "config", "user.email", "fixture@example.test")
        command(source, "config", "user.name", "Fixture")
        (source / "main.py").write_text("pinned", encoding="ascii")
        command(source, "add", "main.py")
        command(source, "commit", "-m", "pinned")
        commit = command(source, "rev-parse", "HEAD")
        (source / "main.py").write_text("later", encoding="ascii")
        command(source, "commit", "-am", "later")
        yield source, workspace, profile, env, command, commit

    def test_public_comfy_installs_into_selected_workspace_and_isolates_profile(self):
        comfy = Path(sys.executable).with_name(state._COMFY_NAME)
        if not comfy.is_file():
            self.skipTest("The test interpreter has no local comfy executable")
        with (
            read_only_server(self, {"/history": {}}) as (port, _),
            tempfile.TemporaryDirectory() as directory,
            self.local_checkout(Path(directory).resolve()) as (
                source,
                workspace,
                profile,
                env,
                git,
                commit,
            ),
        ):
            root = workspace.parent
            git(root, "clone", str(source), str(workspace))
            git(workspace, "checkout", "--detach", commit)
            git(workspace, "remote", "set-url", "origin", engine.COMFY_SOURCE)

            def cli(environment, *args):
                return subprocess.check_output(
                    [
                        str(comfy),
                        "--where",
                        "local",
                        "--workspace",
                        str(workspace),
                        "--skip-prompt",
                        *args,
                    ],
                    cwd=root,
                    env={
                        **environment,
                        "COMFY_LOCAL_URL": f"http://127.0.0.1:{port}",
                        "NO_PROXY": "127.0.0.1",
                        "no_proxy": "127.0.0.1",
                    },
                    encoding="utf-8",
                )

            cli(env, "set-default", str(workspace))
            cli(env, "manager", "enable-gui")

            def cli_state(environment):
                result = json.loads(cli(environment, "--json", "env").splitlines()[-1])
                self.assertTrue(result["ok"])
                return result["data"]

            baseline = cli_state(env)

            def profile_files():
                return {
                    entry.relative_to(profile): entry.read_bytes()
                    for entry in profile.rglob("*")
                    if entry.is_file()
                }

            baseline_files = profile_files()

            selected = workspace / "venv"
            foreign = root / "foreign environment"
            subprocess.run(
                [sys.executable, "-I", "-m", "venv", "--without-pip", str(selected)],
                cwd=root,
                env=env,
                check=True,
            )
            python = selected / (
                "Scripts/python.exe" if os.name == "nt" else "bin/python"
            )
            pip_folder = Path(
                subprocess.check_output(
                    [
                        str(python),
                        "-I",
                        "-X",
                        "utf8",
                        "-c",
                        "import sysconfig; print(sysconfig.get_path('purelib'))",
                    ],
                    env=env,
                    encoding="utf-8",
                ).strip()
            )
            pip = pip_folder / "pip"
            pip.mkdir()
            (pip / "__init__.py").touch()
            (pip / "__main__.py").write_text(
                """
import json, os, sys
from pathlib import Path
if sys.argv[1] != '--version':
    with Path('pip-calls.jsonl').open('a', encoding='utf-8') as log:
        print(json.dumps({
            'args': sys.argv[1:],
            'python': sys.executable,
            'venv': os.environ.get('VIRTUAL_ENV'),
            'conda': os.environ.get('CONDA_PREFIX'),
            'profile': str(Path.home()),
            'cache': os.environ.get('XDG_CACHE_HOME'),
            'secret': any('fake-bot-secret' in v for v in os.environ.values()),
        }), file=log)
    if Path('fail-pip').exists():
        sys.exit(7)
""",
                encoding="utf-8",
            )
            original = {
                **env,
                "VIRTUAL_ENV": str(foreign),
                "CONDA_PREFIX": str(foreign),
                "PATH": os.pathsep.join((".", str(foreign / "bin"), env["PATH"])),
                "TELEGRAM_BOT_TOKEN": "fake-bot-secret",
                "ALIAS": "fake-bot-secret",
                "COMFY_CACHE_DIR": str(profile / "foreign-cache"),
            }
            observed = root / "pip.log"
            stages = []

            def progress(stage, amount):
                if amount is None:
                    stages.append(stage)

            def run_with_profile_check(*args, **kwargs):
                result = wait(*args, **kwargs)
                scratch_home = Path(args[2]["HOME"])
                self.assertNotEqual(scratch_home, profile)
                self.assertEqual(
                    cli_state(args[2])["workspace"]["manager_mode"], "disable"
                )
                return result

            wait = engine.wait_for_install
            version_env = engine.isolated_install_environment(
                root / "version profile", root
            )
            with (
                observed.open("wb") as log,
                patch.dict(os.environ, original, clear=True),
                patch.object(engine, "COMFY_COMMIT", commit),
                patch.object(
                    engine,
                    "installer_output",
                    return_value=nullcontext(
                        {
                            "stdout": log,
                            "stderr": subprocess.STDOUT,
                        }
                    ),
                ),
                patch.object(
                    engine, "wait_for_install", side_effect=run_with_profile_check
                ),
            ):
                self.assertEqual(
                    subprocess.check_output(
                        [str(comfy), "--no-json", "--version"],
                        env=version_env,
                        text=True,
                    ).strip(),
                    engine.CLI_VERSION,
                )
                engine.install_comfy(
                    workspace, "cpu", selected, restore=True, progress=progress
                )
                calls = workspace / "pip-calls.jsonl"
                recorded = [json.loads(line) for line in calls.read_text().splitlines()]
                self.assertEqual(len(recorded), 2)
                self.assertEqual(
                    recorded[0]["args"][:4],
                    ["install", "torch", "torchvision", "torchaudio"],
                )
                self.assertEqual(
                    recorded[1]["args"], ["install", "-r", "requirements.txt"]
                )
                self.assertEqual(stages, ["source", "python", "torch", "packages"])
                for item in recorded:
                    self.assertEqual(Path(item["python"]).parent, python.parent)
                    self.assertEqual(item["venv"], str(selected))
                    self.assertIsNone(item["conda"])
                    self.assertFalse(item["secret"])
                    self.assertNotEqual(item["profile"], str(profile))
                    self.assertEqual(Path(item["cache"]).parent, Path(item["profile"]))
                calls.unlink()
                (workspace / "fail-pip").touch()
                with self.assertRaises(engine.InstallerCommandError) as error:
                    engine.install_comfy(workspace, "cpu", selected, restore=True)
                self.assertNotEqual(error.exception.returncode, 0)
                self.assertEqual(error.exception.cmd[-1], "--skip-requirement")
                self.assertEqual(len(calls.read_text().splitlines()), 1)
            self.assertEqual(profile_files(), baseline_files)
            public_state = cli_state(env)
            self.assertEqual(public_state["workspace"], baseline["workspace"])
            self.assertEqual(public_state["config"], baseline["config"])
            self.assertFalse((profile / "foreign-cache").exists())
            self.assertIn(
                "Failed to install PyTorch dependencies",
                observed.read_text(encoding="utf-8"),
            )
            self.assertEqual(git(workspace, "rev-parse", "HEAD"), commit)

    def fake_source_install(
        self,
        workspace,
        clone,
        *,
        stop_at=None,
        before_publish=None,
        observed=None,
        prefix=None,
    ):
        selected = workspace / ".venv"

        def run(command, cwd, env, output, stage, *args, **kwargs):
            if observed is not None:
                observed.append((command, dict(env), stage))
            if stage == "source" and command[1] == "clone":
                part = Path(command[-1])
                clone(part)
                (part / ".git").mkdir(exist_ok=True)
            if stage == "source" and command[3] == "checkout":
                self.assertEqual(command[-2:], ["--detach", engine.COMFY_COMMIT])
                if stop_at == "checkout":
                    raise KeyboardInterrupt
            if stage == "python" and command[4] == "venv":
                python = selected / (
                    "Scripts/python.exe" if os.name == "nt" else "bin/python"
                )
                python.parent.mkdir(parents=True)
                python.touch()

        def capture(command, **kwargs):
            if command[1:5] == ["-I", "-X", "utf8", "-c"]:
                return SimpleNamespace(stdout=str(prefix or selected))
            if command[3] == "config":
                stdout = engine.COMFY_SOURCE
            elif command[3] == "rev-parse":
                stdout = engine.COMFY_COMMIT
            else:
                managed = workspace / ".uv-python" / "python"
                managed.parent.mkdir()
                managed.touch()
                stdout = str(managed)
            return SimpleNamespace(stdout=stdout)

        publish = engine.rename_checkout

        def rename(part, target):
            if before_publish is not None:
                before_publish(target)
            if stop_at == "rename":
                raise KeyboardInterrupt
            publish(part, target)

        with (
            patch.object(engine, "version", return_value=engine.CLI_VERSION),
            patch.object(engine, "installer_output", return_value=nullcontext({})),
            patch.object(engine, "git_executable", return_value=sys.executable),
            patch.object(engine, "wait_for_install", side_effect=run),
            patch.object(engine, "run_install_command", side_effect=capture),
            patch.object(engine, "rename_checkout", side_effect=rename),
        ):
            engine.install_comfy(workspace, "cpu", selected)

    def test_new_comfy_environment_uses_only_managed_python(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "ComfyUI"
            active = root / "other environment"
            tools = root / "tools"
            current = os.pathsep.join((".", str(active / "bin"), str(tools)))

            def clone(part):
                part.mkdir()
                (part / ".git").mkdir()

            observed = []
            with patch.dict(
                os.environ,
                {
                    "VIRTUAL_ENV": str(active),
                    "CONDA_PREFIX": str(active),
                    "PATH": current,
                    "UV_PYTHON": "python3",
                    "PYTHONPATH": str(root),
                },
            ):
                self.fake_source_install(workspace, clone, observed=observed)
                self.assertEqual(os.environ["PATH"], current)
                self.assertEqual(os.environ["VIRTUAL_ENV"], str(active))
            python_steps = [
                (cmd, env) for cmd, env, stage in observed if stage == "python"
            ]
            self.assertEqual(len(python_steps), 2)
            for cmd, env in python_steps:
                self.assertEqual(cmd[:4], [sys.executable, "-I", "-m", "uv"])
                self.assertEqual(
                    env["UV_PYTHON_INSTALL_DIR"], str(workspace / ".uv-python")
                )
                self.assertEqual(env["PATH"], str(tools))
                for name in ("VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONPATH", "UV_PYTHON"):
                    self.assertNotIn(name, env)
            self.assertEqual(python_steps[0][0][-1], "3.13")
            self.assertEqual(
                python_steps[1][0][-2:],
                [
                    str(workspace / ".uv-python" / "python"),
                    str(workspace / ".venv"),
                ],
            )
            self.assertIn("--managed-python", python_steps[1][0])

    def test_install_stops_before_packages_if_python_uses_an_external_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "ComfyUI"
            observed = []
            with self.assertRaisesRegex(engine.SetupError, "Python does not use"):
                self.fake_source_install(
                    workspace,
                    Path.mkdir,
                    observed=observed,
                    prefix=root / "external",
                )
            self.assertEqual(
                [stage for _, _, stage in observed],
                [
                    "source",
                    "source",
                    "python",
                    "python",
                ],
            )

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

                def clone(repo_dir):
                    called.append(repo_dir)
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

            def clone(repo_dir):
                self.assertEqual(repo_dir, part)
                self.assertFalse(part.exists())
                part.mkdir()
                (part / "main.py").touch()

            self.fake_source_install(workspace, clone)
            self.assertTrue((workspace / "main.py").exists())
            self.assertFalse(holder.exists())

    def test_staged_clone_can_resume_after_interruption_at_each_phase(self):
        for phase in ("clone", "checkout", "rename"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                workspace = root / "ComfyUI"
                holder = root / "ComfyUI.telechant-download"
                interrupted = True

                def clone(part):
                    self.assertFalse(workspace.exists())
                    self.assertEqual(part, holder / "repo")
                    part.mkdir()
                    (part / "main.py").write_text("fixture", encoding="ascii")
                    if interrupted and phase == "clone":
                        raise KeyboardInterrupt

                with self.assertRaises(KeyboardInterrupt):
                    self.fake_source_install(workspace, clone, stop_at=phase)
                self.assertTrue((holder / engine.DOWNLOAD_MARK).is_file())
                self.assertFalse(workspace.exists())
                interrupted = False
                self.fake_source_install(workspace, clone)
                self.assertEqual((workspace / "main.py").read_text(), "fixture")
                self.assertFalse(holder.exists())

    def test_source_publication_preserves_target_created_after_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "nested" / "ComfyUI"

            def clone(part):
                part.mkdir()
                (part / ".git").mkdir()

            with self.assertRaises(FileExistsError):
                self.fake_source_install(workspace, clone, before_publish=Path.mkdir)
            self.assertEqual(list(workspace.iterdir()), [])
            holder = workspace.with_name("ComfyUI.telechant-download")
            self.assertTrue((holder / engine.DOWNLOAD_MARK).exists())

    def test_stopped_source_download_can_clone_again_and_publish_the_pinned_commit(
        self,
    ):
        with (
            tempfile.TemporaryDirectory() as directory,
            self.local_checkout(Path(directory).resolve()) as (
                source,
                workspace,
                _,
                env,
                git,
                commit,
            ),
        ):
            root = workspace.parent
            part = root / (workspace.name + ".telechant-download") / "repo"
            ready = root / "source-ready"
            hold = True
            selected = workspace / ".venv"
            wait = engine.wait_for_install

            def run(command, cwd, env, output, stage, *args, **kwargs):
                if stage == "python":
                    python = selected / (
                        "Scripts/python.exe" if os.name == "nt" else "bin/python"
                    )
                    if "venv" in command:
                        python.parent.mkdir(parents=True)
                        python.touch()
                    return
                if stage != "source":
                    return
                wait(command, cwd, env, output, stage, *args, **kwargs)
                if hold and command[1] == "clone":
                    wait(
                        [
                            sys.executable,
                            "-I",
                            "-c",
                            "from pathlib import Path; import time; Path('source-ready').touch(); time.sleep(60)",
                        ],
                        cwd,
                        env,
                        output,
                        stage,
                        *args,
                        **kwargs,
                    )

            def python_find(command, **kwargs):
                if command[1:5] == ["-I", "-X", "utf8", "-c"]:
                    return SimpleNamespace(stdout=str(selected))
                if "find" in command:
                    managed = workspace / ".uv-python" / "python"
                    managed.parent.mkdir()
                    managed.touch()
                    return SimpleNamespace(stdout=str(managed))
                return capture(command, **kwargs)

            # Use Git transport so the staging objects are independent of the fixture repo.
            source_url = source.as_uri()
            capture = engine.run_install_command
            with (
                patch.object(engine, "COMFY_COMMIT", commit),
                patch.object(engine, "COMFY_SOURCE", source_url),
                patch.object(engine, "installer_output", return_value=nullcontext({})),
                patch.object(engine, "wait_for_install", side_effect=run),
                patch.object(engine, "run_install_command", side_effect=python_find),
                ThreadPoolExecutor(1) as worker,
            ):
                job = worker.submit(engine.install_comfy, workspace, "cpu", selected)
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
                self.assertTrue((part / ".git").is_dir())
                self.assertFalse(workspace.exists())
                hold = False
                engine.install_comfy(workspace, "cpu", selected)
                self.assertEqual(git(workspace, "rev-parse", "HEAD"), commit)
                self.assertEqual((workspace / "main.py").read_text(), "pinned")
                self.assertFalse(part.exists())

    def test_host_lock_uses_the_existing_os_lock_and_preserves_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "telechant-host-setup.lock"
            lock.write_bytes(b"existing")
            code = """
import os, sys
with open(sys.argv[1], 'r+b') as lock:
    if os.name == 'nt':
        import msvcrt
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print('locked', flush=True)
    sys.stdin.readline()
"""
            with subprocess.Popen(
                [sys.executable, "-I", "-c", code, str(lock)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            ) as previous:
                try:
                    self.assertEqual(previous.stdout.readline().strip(), "locked")
                    with (
                        self.assertRaises(TimeoutError),
                        setup_host.file_lock(lock, timeout=0),
                    ):
                        self.fail("the previous process's lock was ignored")
                finally:
                    previous.stdin.close()
            with setup_host.file_lock(lock, timeout=0):
                pass
            self.assertEqual(lock.read_bytes(), b"existing")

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
            scratch = root / "downloads"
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
                    [], root, {}, {}, "torch", scratch, progress, lambda: None
                )
            updates = [call.args for call in progress.call_args_list]
            self.assertIn(("torch", 4), updates)
            self.assertEqual(updates[-1], ("torch", 4))
            stop.assert_called_once_with(process, set())

    def test_install_download_activity_requires_a_new_peak(self):
        from app.setup import install_progress

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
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
            ]

            def poll_tick(child, deadline):
                nonlocal clock
                report = tracker.current
                observed.append((report.step, report.downloaded, report.activity))
                if len(observed) == len(sizes):
                    process.returncode = 0
                    return True
                clock += 2
                return False

            with (
                patch.object(engine, "temporary_size", side_effect=sizes),
                patch.object(engine, "installer_children", return_value=()),
                patch.object(engine, "poll_installer", side_effect=poll_tick),
                patch.object(engine, "monotonic", lambda: clock),
                patch.object(install_progress, "monotonic", lambda: clock),
            ):
                tracker.update("torch")
                engine.watch_installer(
                    process, "torch", root, tracker.update, tracker.warn, set()
                )

            self.assertEqual(
                observed,
                [
                    ("torch", None, 10),
                    ("torch", 0, 10),
                    ("torch", 1_000_000_000, 14),
                    *[("torch", 1_000_000_000, 14)] * 6,
                    ("torch", 1_100_000_000, 28),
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
            scratch = root / "downloads"
            pack.mkdir(parents=True)
            scratch.mkdir()
            tracker = install_progress.Installation()
            process = MagicMock(returncode=None)
            clock = 10
            observed = []

            def poll_tick(child, deadline):
                nonlocal clock
                report = tracker.current
                observed.append((report.step, report.downloaded, report.activity))
                if len(observed) % 2:
                    folder = pack if report.step == "source" else uv
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / "download").write_bytes(b"download")
                else:
                    child.returncode = 0
                clock += 2
                return child.returncode is not None

            with (
                patch.object(engine, "status", SimpleNamespace(installation=tracker)),
                patch.object(engine, "installer_children", return_value=()),
                patch.object(engine.InstallerCPU, "observe"),
                patch.object(engine, "poll_installer", side_effect=poll_tick),
                patch.object(engine, "monotonic", lambda: clock),
                patch.object(install_progress, "monotonic", lambda: clock),
            ):
                for stage, folder in (("source", pack), ("python", uv)):
                    tracker.update(stage)
                    process.returncode = None
                    engine.watch_installer(
                        process,
                        stage,
                        scratch,
                        tracker.update,
                        tracker.warn,
                        set(),
                        work_folder=folder,
                    )
            self.assertEqual(
                observed,
                [
                    ("source", 0, 10),
                    ("source", 0, 12),
                    ("python", 0, 14),
                    ("python", 0, 16),
                ],
            )

    def test_installer_stall_uses_cpu_but_ignores_retry_logs_and_disk_pressure(self):
        from app.setup import install_progress

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scratch = root / "downloads"
            scratch.mkdir()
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
                    tracker.update("torch")
                    engine.wait_for_install(
                        [sys.executable, "-I", "-c", workload],
                        root,
                        os.environ,
                        {},
                        "torch",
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
        real = subprocess.Popen

        def python(command, *args, **kwargs):
            """Run the reporting code instead of the program."""
            return real([sys.executable, "-c", code + "print('{}')"], *args, **kwargs)

        starts = {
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
                    patch.object(subprocess, "Popen", python),
                    patch.object(engine, "find_program", return_value=sys.executable),
                ):
                    start()
                    lines = set(report.read_text().splitlines())
                    self.assertEqual(lines, {"False True False"})


if __name__ == "__main__":
    unittest.main()
