import hashlib
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import tests

from app.comfy.comfy_launch import launch_environment
from app.paths import command
from app.setup import (
    comfy_screen,
    engine,
    gpus,
    portable_git as git,
    releases,
    setup_host,
)
from app.setup.releases import InstallError
from app.setup.telegram_setup import host_run
from app.translations import translate


class GitTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()

    @unittest.skipIf(os.name == "nt", "The Apple Git stub lookup is specific to macOS.")
    def test_system_git_and_macos_stub(self):
        developer = self.home / "Developer"
        with (
            patch.object(git.platform, "system", return_value="Darwin"),
            patch.object(git, "find_program", return_value="/usr/bin/git"),
            patch.object(git.subprocess, "run") as run,
            patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-secret"}),
        ):
            run.return_value.stdout = str(developer)
            self.assertIsNone(git.system_git())
            self.assertEqual(run.call_args.args[0], ["/usr/bin/xcode-select", "-p"])
            (developer / "usr/bin").mkdir(parents=True)
            (developer / "usr/bin/git").touch()
            run.side_effect = [
                subprocess.CompletedProcess([], 0, str(developer)),
                subprocess.CompletedProcess([], 0, b"git version 2.50\n"),
            ]
            self.assertEqual(git.system_git(), "/usr/bin/git")
            self.assertEqual(run.call_args.args[0], ["/usr/bin/git", "--version"])
            for call in run.call_args_list:
                self.assertNotIn("TELEGRAM_BOT_TOKEN", call.kwargs["env"])
        with (
            patch.object(git, "find_program", return_value="/custom/git"),
            patch.object(git, "git_works", return_value=True) as works,
        ):
            self.assertIsNone(git.check_git(self.home))
            works.assert_called_once_with("/custom/git")

    def test_system_git_searches_only_absolute_path_entries(self):
        absolute = self.home / "absolute path"
        absolute.mkdir()
        filename = "git.exe" if os.name == "nt" else "git"
        trusted = absolute / filename
        trusted.touch(mode=0o755)
        with (
            patch.object(
                os, "get_exec_path", return_value=["", ".", "bin", str(absolute)]
            ),
            patch.object(git.shutil, "which", side_effect=AssertionError),
            patch.object(git, "git_works", return_value=True) as check,
        ):
            self.assertEqual(git.system_git(), str(trusted))
        check.assert_called_once_with(str(trusted))

    def test_comfy_cli_checks_child_path_without_probing_git(self):
        folder = self.home / "bin"
        folder.mkdir()
        env = {
            "PATH": os.pathsep.join((".", "", str(folder))),
            "VIRTUAL_ENV": str(self.home),
        }
        with (
            patch.object(git.platform, "system", return_value="Linux"),
            patch.object(
                git.subprocess, "run", side_effect=AssertionError("Git must not run")
            ),
        ):
            prepared = git.comfy_cli_environment(env, self.home)
            missing = Path(prepared["GIT_PYTHON_GIT_EXECUTABLE"])
            self.assertEqual(prepared["GIT_PYTHON_REFRESH"], "quiet")
            self.assertTrue(missing.is_absolute())
            self.assertFalse(missing.exists())
            self.assertEqual({key: prepared[key] for key in env}, env)
            self.assertNotIn("GIT_PYTHON_REFRESH", env)
            executable = folder / ("git.exe" if os.name == "nt" else "git")
            executable.touch(mode=0o755)
            self.assertIs(git.comfy_cli_environment(env, self.home), env)
            system_env = {"PATH": str(folder)}
            self.assertIs(git.comfy_cli_environment(system_env, self.home), system_env)
            package = git.package_for("Darwin", "arm64")
            portable = package.environment({"PATH": ""}, package.destination(self.home))
            self.assertIs(git.comfy_cli_environment(portable, self.home), portable)
            configured = {"PATH": "", "GIT_PYTHON_GIT_EXECUTABLE": "/configured/git"}
            self.assertIs(git.comfy_cli_environment(configured, self.home), configured)

    @unittest.skipIf(
        os.name == "nt" or os.geteuid() == 0, "Requires POSIX directory permissions."
    )
    def test_program_lookups_skip_an_inaccessible_path_entry(self):
        blocked = self.home / "blocked"
        hidden_bin = blocked / "bin"
        hidden_bin.mkdir(parents=True)
        trusted_bin = self.home / "trusted"
        trusted_bin.mkdir()
        active = self.home / "active"
        active.mkdir()
        for folder in (hidden_bin, trusted_bin):
            for name in ("uv", "git"):
                (folder / name).touch(mode=0o755)
        env = {
            "PATH": os.pathsep.join((str(hidden_bin), str(trusted_bin))),
            "VIRTUAL_ENV": str(active),
        }
        mode = blocked.stat().st_mode & 0o777
        blocked.chmod(0)
        try:
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(
                    git.subprocess,
                    "run",
                    side_effect=AssertionError("Git must not run"),
                ),
            ):
                self.assertEqual(releases.find_program("git"), str(trusted_bin / "git"))
                self.assertEqual(releases.find_uv(), trusted_bin / "uv")
                self.assertIs(git.comfy_cli_environment(env, self.home), env)
        finally:
            blocked.chmod(mode)

    @unittest.skipIf(
        os.name == "nt", "The Apple Git stub uses a POSIX executable path."
    )
    def test_comfy_cli_disables_gitpython_for_the_macos_stub(self):
        env = {"PATH": str(self.home)}
        with (
            patch.object(git.platform, "system", return_value="Darwin"),
            patch.object(os, "get_exec_path", return_value=["/usr/bin"]),
            patch.object(os.path, "isfile", return_value=True),
            patch.object(os, "access", return_value=True),
            patch.object(
                git.subprocess,
                "run",
                side_effect=subprocess.CalledProcessError(1, "xcode-select"),
            ) as run,
        ):
            self.assertEqual(
                git.comfy_cli_environment(env, self.home)["GIT_PYTHON_REFRESH"], "quiet"
            )
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["/usr/bin/xcode-select", "-p"])

    def test_install_still_requires_git(self):
        with (
            patch.object(git, "system_git", return_value=None),
            patch.object(git, "package_for", return_value=None),
            self.assertRaises(git.GitRequired),
        ):
            git.check_git(self.home)

    def test_portable_git_path_omits_an_empty_inherited_path(self):
        for system, paths in (
            ("Darwin", ("bin",)),
            ("Windows", ("cmd", "ucrt64/bin", "usr/bin")),
        ):
            with self.subTest(system=system):
                package = git.package_for(system, "x64")
                folder = package.destination(self.home)
                expected = os.pathsep.join(str(folder / path) for path in paths)
                self.assertEqual(
                    package.environment({"PATH": ""}, folder)["PATH"], expected
                )
                inherited = os.pathsep.join(("first", "", "last", ""))
                self.assertEqual(
                    package.environment({"PATH": inherited}, folder)["PATH"],
                    expected + os.pathsep + inherited,
                )
                self.assertEqual(
                    package.environment({}, folder)["PATH"],
                    expected + os.pathsep + os.defpath,
                )

    def test_packages_and_environment(self):
        for system, machine, size, prefix in (
            ("Darwin", "aarch64", 63505301, ""),
            ("Darwin", "x86_64", 67474483, ""),
            ("Windows", "AMD64", 52686313, "ucrt64"),
            ("Windows", "ARM64", 50605000, "clangarm64"),
        ):
            with self.subTest(system=system, machine=machine):
                package = git.package_for(system, machine)
                self.assertEqual(package.size, size)
                self.assertEqual(len(package.sha256), 64)
                folder = package.destination(self.home)
                ca = folder / "ssl/cacert.pem"
                if system == "Darwin":
                    ca.parent.mkdir(parents=True, exist_ok=True)
                    ca.touch()
                env = {"PATH": "/system", "GIT_CONFIG_GLOBAL": "existing"}
                prepared = package.environment(env, folder)
                self.assertEqual(
                    prepared["PATH"].split(os.pathsep)[0],
                    str(package.executable(folder).parent),
                )
                self.assertEqual(
                    prepared["GIT_EXEC_PATH"], str(folder / prefix / "libexec/git-core")
                )
                self.assertEqual(
                    prepared["GIT_TEMPLATE_DIR"],
                    str(folder / prefix / "share/git-core/templates"),
                )
                if system == "Windows":
                    self.assertNotIn("GIT_SSL_CAINFO", prepared)
                    inherited = package.environment(
                        {**env, "GIT_SSL_CAINFO": "custom.pem"}, folder
                    )
                    self.assertEqual(inherited["GIT_SSL_CAINFO"], "custom.pem")
                else:
                    self.assertEqual(prepared["GIT_SSL_CAINFO"], str(ca))
                self.assertEqual(prepared["GIT_CONFIG_NOSYSTEM"], "1")
                self.assertEqual(prepared["GIT_CONFIG_GLOBAL"], "existing")
                self.assertEqual(env["PATH"], "/system")
        self.assertIsNone(git.package_for("Darwin", "i686"))
        self.assertIsNone(git.package_for("Linux", "amd64"))
        self.assertEqual(
            launch_environment({"PATH": "/system"}, workspace=self.home),
            {"PATH": "/system"},
        )

    def test_linux_commands(self):
        path = self.home / "os-release"
        for fixture, expected in (
            ('ID=mint\nID_LIKE="ubuntu debian"', "apt install git"),
            ("ID=fedora", "dnf install git"),
            ("ID=arch", "pacman -S git"),
            ("ID=opensuse-tumbleweed", "zypper install git"),
            ("ID=alpine", "apk add git"),
            ("ID=unknown", None),
        ):
            path.write_text(fixture, encoding="utf-8")
            self.assertEqual(
                git.linux_install_command(path),
                f"sudo {expected}" if expected else None,
            )

    def test_install_and_workspace_pass_portable_git_to_children(self):
        package = git.package_for("Darwin", "arm64")
        folder = package.destination(self.home)
        workspace = self.home / "ComfyUI"
        workspace.mkdir()
        (workspace / ".git").mkdir()
        selected = workspace / ".venv"
        python = selected / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir(parents=True)
        python.touch()
        executable = str(package.executable(folder))
        with (
            patch.object(engine, "version", return_value=engine.CLI_VERSION),
            patch.object(engine, "installer_output", return_value=nullcontext({})),
            patch.object(engine, "wait_for_install") as install,
            patch.object(
                engine,
                "run_install_command",
                return_value=SimpleNamespace(stdout=str(selected)),
            ),
            patch.object(
                engine,
                "install_git_value",
                side_effect=[
                    engine.COMFY_SOURCE,
                    engine.COMFY_COMMIT,
                    engine.COMFY_SOURCE,
                    engine.COMFY_COMMIT,
                ],
            ) as verify,
        ):
            engine.install_comfy(
                workspace, "cpu", selected, restore=True, git=(package, self.home)
            )
        self.assertEqual(install.call_count, 2)
        environments = [call.args[2] for call in install.call_args_list]
        environments.extend(call.args[1] for call in verify.call_args_list)
        for env in environments:
            self.assertEqual(env["GIT_PYTHON_GIT_EXECUTABLE"], executable)
            self.assertNotIn("GIT_PYTHON_REFRESH", env)
        binary = Path(executable)
        binary.parent.mkdir(parents=True)
        binary.touch()
        with (
            patch.object(git, "package_for", return_value=package),
            patch.object(git, "system_git", side_effect=AssertionError),
        ):
            environment = git.workspace_environment(
                {"PATH": "/system"}, workspace, self.home
            )
        self.assertEqual(environment["GIT_PYTHON_GIT_EXECUTABLE"], executable)

    def test_workspace_prefers_pinned_git_and_falls_back_by_layout(self):
        workspace = self.home / "ComfyUI"
        workspace.mkdir()
        (workspace / git.WORKSPACE_MARKER).touch()
        env = {"PATH": "/system"}

        def create(folder, package, prefix):
            binary = package.executable(folder)
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.touch()
            if prefix:
                native = folder / prefix / "bin/git.exe"
                native.parent.mkdir(parents=True)
                native.touch()
            return binary

        for system, machine, old_prefix in (
            ("Darwin", "arm64", ""),
            ("Windows", "x64", "mingw64"),
            ("Windows", "arm64", "clangarm64"),
        ):
            with (
                self.subTest(system=system, machine=machine),
                patch.object(git, "system_git", side_effect=AssertionError),
                patch.object(git, "git_works", side_effect=AssertionError),
            ):
                home = self.home / machine / system
                package = git.package_for(system, machine)
                pinned = package.destination(home)
                old = pinned.with_name("2.50.0")
                with patch.object(git, "package_for", return_value=package):
                    self.assertIs(git.workspace_environment(env, workspace, home), env)
                    pinned.mkdir(parents=True)
                    self.assertIs(git.workspace_environment(env, workspace, home), env)
                    old_binary = create(old, package, old_prefix)
                    fallback = git.workspace_environment(env, workspace, home)
                    self.assertEqual(
                        fallback["GIT_PYTHON_GIT_EXECUTABLE"], str(old_binary)
                    )
                    self.assertEqual(
                        fallback["GIT_EXEC_PATH"],
                        str(old / old_prefix / "libexec/git-core"),
                    )
                    self.assertEqual(
                        fallback["GIT_TEMPLATE_DIR"],
                        str(old / old_prefix / "share/git-core/templates"),
                    )
                    self.assertEqual(
                        fallback["PATH"].split(os.pathsep)[0], str(old_binary.parent)
                    )
                    current_binary = create(pinned, package, package.prefix)
                    current = git.workspace_environment(env, workspace, home)
                    self.assertEqual(
                        current["GIT_PYTHON_GIT_EXECUTABLE"], str(current_binary)
                    )

    def test_unsafe_and_windows_archive_paths(self):
        archive = self.home / "git.zip"
        destination = self.home / "extract"
        destination.mkdir()
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr("cmd/git.exe", b"git")
        git.unzip(archive, destination, lambda: None)
        self.assertEqual((destination / "cmd/git.exe").read_bytes(), b"git")
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr("../outside", b"escape")
        with self.assertRaises(InstallError):
            git.unzip(archive, destination, lambda: None)
        self.assertFalse((self.home / "outside").exists())

    def archive(self, link="../../bin/git"):
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as tar:
            for name, target, kind in (
                ("./bin/linked", "./bin/git", tarfile.LNKTYPE),
                ("./libexec/git-core/git", link, tarfile.SYMTYPE),
            ):
                item = tarfile.TarInfo(name)
                item.type, item.linkname = kind, target
                tar.addfile(item)
            item = tarfile.TarInfo("./bin/git")
            item.mode = 0o755
            item.size = 3
            tar.addfile(item, io.BytesIO(b"git"))
        return output.getvalue()

    def test_download_validation_cancellation_and_retry(self):
        data = self.archive(link="../../bin/git")
        package = replace(
            git.package_for("Darwin", "arm64"),
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )
        destination = package.destination(self.home)
        with (
            patch.object(git, "build_opener") as build,
            patch.object(git, "git_works", return_value=True),
        ):
            build.return_value.open.side_effect = lambda *a, **k: io.BytesIO(data)
            with self.assertRaises(git.GitChecksumError):
                git.download(
                    replace(package, sha256="0" * 64), destination, lambda _: None
                )

            def cancel(size):
                if size:
                    raise git.GitCancelled

            with self.assertRaises(git.GitCancelled):
                git.download(package, destination, cancel)
            with self.assertRaises(KeyboardInterrupt):
                git.download(
                    package,
                    destination,
                    lambda _: (_ for _ in ()).throw(KeyboardInterrupt),
                )
            self.assertFalse(destination.exists())
            self.assertEqual(list(destination.parent.iterdir()), [])
            git.download(package, destination, lambda _: None)
        original = destination / "bin/git"
        self.assertEqual(
            (destination / "bin/linked").stat().st_ino, original.stat().st_ino
        )
        self.assertEqual((destination / "libexec/git-core/git").resolve(), original)

    def test_four_language_prompt_and_back(self):
        package = git.package_for("Darwin", "arm64")
        inventory = gpus.GPUResult((gpus.GPU("nvidia", "NVIDIA fixture"),))
        for language in ("en", "zh-Hant", "zh-Hans", "ja"):
            with self.subTest(language=language):
                answers = iter(("new", "yes", "back", ""))

                def page(screen, _keys, **kwargs):
                    if screen.pending is not None:
                        return screen.pending.result(timeout=2)
                    answer = next(answers)
                    if answer == "back":
                        screen.refresh_options()
                        text = "\n".join(screen.text_frame(95, 25, plain=True))
                        self.assertIn(translate(language, "host_git_download"), text)
                        self.assertIn(translate(language, "host_setup_back"), text)
                        self.assertIn("64 MB", text)
                        self.assertEqual(screen.index, 0)
                        self.assertIn(
                            "".join(str(package.destination(self.home)).split()),
                            "".join(text.split()),
                        )
                    return answer

                with (
                    io.TextIOWrapper(io.BytesIO(), encoding="utf-8") as console,
                    patch.object(sys, "stdout", console),
                    patch.object(comfy_screen, "run_page", side_effect=page),
                    patch.object(comfy_screen, "page_can_draw", return_value=False),
                    patch.object(comfy_screen, "say"),
                    patch.object(comfy_screen, "running_workspaces"),
                    patch.object(comfy_screen, "picker_command", return_value=None),
                    patch.object(comfy_screen, "occupied", return_value=False),
                    patch.object(gpus, "query_gpus", return_value=inventory),
                    patch.object(git, "check_git", side_effect=git.GitRequired),
                    patch.object(git, "package_for", return_value=package),
                    patch.object(git, "download") as download,
                ):
                    self.assertIs(
                        comfy_screen.choose_comfy(
                            self.home,
                            self.home / "ComfyUI",
                            "8188",
                            language,
                            (None, None),
                            None,
                            setup=True,
                            external=False,
                            revisit=False,
                            stop=None,
                            owns_port=None,
                        ),
                        False,
                    )
                    download.assert_not_called()

    def test_progress_esc_and_telegram_preflight(self):
        package = git.package_for("Darwin", "arm64")
        tr = lambda key, **values: translate("en", key, **values)
        with patch.object(
            git, "download", side_effect=lambda package, dest, progress: progress(0)
        ):
            for key in (comfy_screen.ESC, "\x03"):
                self.assertEqual(
                    comfy_screen.download_git(package, self.home, lambda _: [key], tr),
                    tr("host_git_cancelled"),
                )

        with (
            patch.dict(os.environ, {"COMFYUI_DIR": ""}),
            patch.object(host_run.state, "COMFY_CLI", "comfy"),
            patch.object(host_run, "file_lock", return_value=nullcontext()),
            patch.object(git, "check_git", side_effect=git.GitRequired),
            patch.object(setup_host, "install_comfy") as install,
            self.assertRaises(git.GitRequired) as error,
        ):
            host_run.host_setup(self.home, plan=object())
        install.assert_not_called()
        self.assertFalse((self.home / "ComfyUI").exists())
        self.assertEqual(
            host_run.failure_reason(error.exception),
            ("setup_needs_git", {"command": command("setup")}),
        )
