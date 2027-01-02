import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import tests

from app import cli
from app.paths import PROJECT
from app.setup import releases, update
from tests.terminal import TerminalCase

FAKE_UV = """
import os, pathlib, shlex, sys

args = sys.argv[1:]
managed = {
    'UV_PYTHON_PREFERENCE': 'only-managed',
    'UV_PYTHON_INSTALL_BIN': '0',
    'UV_PYTHON_INSTALL_REGISTRY': '0',
}
with open(os.environ['TEST_UV_LOG'], 'a', encoding='utf-8') as log:
    log.write(' '.join(args) + '\\n')
if args == ['tool', 'update-shell']:
    home = pathlib.Path(os.environ['TELECHANT_HOME'])
    current = (home / 'current').read_text().strip()
    assert (home / 'versions' / current / '.complete').is_file()
    bin_dir = pathlib.Path(os.environ['UV_TOOL_BIN_DIR'])
    assert bin_dir == pathlib.Path.home() / '.local/bin'
    assert not any(name.startswith('UV_') and name not in ('UV_CACHE_DIR', 'UV_TOOL_BIN_DIR') for name in os.environ)
    if os.environ.get('TEST_PATH_FAIL'):
        sys.exit(2)
    if path_file := os.environ.get('TEST_PATH_FILE'):
        pathlib.Path(path_file).write_text(str(bin_dir))
elif args[:2] == ['python', 'install']:
    assert args[2:] == ['--no-config', '3.13']
    assert all(os.environ.get(name) == value for name, value in managed.items())
    assert not any(name.startswith('UV_') and name not in ('UV_CACHE_DIR', 'UV_NO_CONFIG', *managed) for name in os.environ)
    assert not any(name in os.environ for name in ('VIRTUAL_ENV', 'CONDA_PREFIX', 'PYTHONHOME', 'PYTHONPATH'))
elif args[:2] == ['python', 'find']:
    assert args[2:] == ['--no-config', '--no-project', '--system', '3.13']
    assert all(os.environ.get(name) == value for name, value in managed.items())
    sys.stdout.reconfigure(encoding='utf-8')
    print(sys.executable)
elif args == ['sync', '--locked', '--no-dev', '--python', sys.executable]:
    assert all(os.environ.get(name) == value for name, value in managed.items())
    assert not any(name.startswith('UV_') and name not in ('UV_CACHE_DIR', 'UV_NO_CONFIG', *managed) for name in os.environ)
    assert not any(name in os.environ for name in ('VIRTUAL_ENV', 'CONDA_PREFIX', 'PYTHONHOME', 'PYTHONPATH'))
    assert pathlib.Path.cwd().parent.name == 'versions'
    print('simulated uv progress', file=sys.stderr, flush=True)
    if os.environ.get('TEST_BLOCK') == 'sync':
        import signal, time
        signal.signal(signal.SIGINT, lambda *_: sys.exit(130))
        pathlib.Path(os.environ['TEST_CHECKPOINT']).write_text(str(os.getpid()))
        time.sleep(60)
    if os.environ.get('TEST_SYNC_FAIL'):
        sys.exit('simulated sync error')
    if pathlib.Path('.venv/incomplete').exists():
        sys.exit('incomplete environment')
    python = pathlib.Path('.venv/bin/python')
    python.parent.mkdir(parents=True, exist_ok=True)
    if pathlib.Path('.venv/stale.dist-info').exists() or os.environ.get('TEST_VERIFY_FAIL'):
        python.write_text('#!/bin/sh\\necho missing-package >&2\\nexit 1\\n')
    else:
        fixture_probe = (
            'import sys; from pathlib import Path; '
            'sys.path.insert(0, str(Path(sys.argv[1]).parents[1] / "site-packages")); '
            'exec(sys.argv[2])'
        )
        executable = shlex.quote(sys.executable)
        python.write_text(
            '#!/bin/sh\\nif [ "$1" = -I ]; then\\n'
            'exec ' + executable + ' -I -B -S -c ' + shlex.quote(fixture_probe)
            + ' "$0" "$4"\\nfi\\nexec ' + executable + ' "$@"\\n'
        )
    python.chmod(0o755)
    if fixture := os.environ.get('TEST_DIST'):
        name, module = fixture.split(':')
        site = pathlib.Path('.venv/site-packages')
        metadata = site / (name.replace('-', '_') + '-1.dist-info')
        if not metadata.exists():
            metadata.mkdir(parents=True)
            (metadata / 'METADATA').write_text(f'Name: {name}\\nVersion: 1\\n')
            file = site / module
            content = b'raise ImportError("broken binary")\\n' if os.environ.get('TEST_IMPORT_FAIL') else b'# fake package\\n'
            (metadata / 'RECORD').write_text(f'{module},,{len(content)}\\n__pycache__/optional.pyc,,\\n')
            if not os.environ.get('TEST_RECORD_FAIL'):
                file.parent.mkdir(parents=True)
                file.write_bytes(content)
    pathlib.Path('.venv/package').touch()
else:
    sys.exit('unexpected uv arguments')
"""

ARGV_FIXTURE = b"""
import json
import sys
import os
if os.environ.get("TEST_BLOCK") == "verify":
    import time
    from pathlib import Path
    Path(os.environ["TEST_CHECKPOINT"]).write_text(str(os.getpid()))
    time.sleep(60)
if sys.argv[1:2] == ["--fixture"]:
    print(json.dumps(sys.argv[2:]))
    sys.exit(37)
"""


def entry(tag, **values):
    return {"tag_name": tag, **values}


class ReleaseTest(unittest.TestCase):
    def test_comfy_version_uses_the_release_executable_and_a_private_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            bin_path = Path(directory) / ("Scripts" if os.name == "nt" else "bin")
            bin_path.mkdir()
            python = bin_path / ("python.exe" if os.name == "nt" else "python")
            comfy = python.with_name("comfy.exe" if os.name == "nt" else "comfy")
            inherited = {"HOME": directory, "PATH": "foreign", "BOT_TOKEN": "fixture"}
            with self.assertRaisesRegex(releases.InstallError, "executable missing"):
                releases.check_comfy_version(python, "1.33.0", inherited)
            comfy.touch()
            with patch.object(releases, "run", return_value="1.33.0") as run:
                releases.check_comfy_version(python, "1.33.0", inherited)
            self.assertEqual(run.call_args.args[0], [comfy, "--no-json", "--version"])
            env = run.call_args.kwargs["env"]
            self.assertNotEqual(env["HOME"], directory)
            self.assertEqual(env["USERPROFILE"], env["HOME"])
            self.assertNotIn("BOT_TOKEN", env)
            self.assertNotIn("PATH", env)
            with (
                patch.object(releases, "run", return_value="1.0.0"),
                self.assertRaisesRegex(
                    releases.InstallError, "executable version differs"
                ),
            ):
                releases.check_comfy_version(python, "1.33.0", inherited)

    def test_select_release(self):
        betas = [
            entry("v9.0.0-beta.2"),
            entry("v9.0.0-beta.10"),
            entry("v1.0.0-beta.99"),
        ]
        self.assertEqual(releases.select_release(betas).version, "9.0.0b10")
        candidates = betas + [
            entry("v0.10.0"),
            entry("v0.9.1"),
            entry("v2.1.0", draft=True),
            entry("v2.0.0", prerelease=True),
            entry("v99.0.0-rc.1"),
            entry("release-3"),
        ]
        self.assertEqual(releases.select_release(candidates).tag, "v0.10.0")
        self.assertIsNone(releases.select_release([entry("v1.0.0", draft=True)]))
        self.assertIsNone(releases.select_release([]))

    def test_pages_and_network_errors(self):
        requested = []

        @contextmanager
        def github(url):
            requested.append(url)
            data = (
                [entry("v0.1.0-beta.2")]
                if len(requested) == 1
                else [entry("v0.1.0-beta.10")]
            )
            response = io.BytesIO(json.dumps(data).encode())
            response.headers = (
                {"Link": '<https://example.invalid/ignored>; rel="next"'}
                if len(requested) == 1
                else {}
            )
            yield response

        with patch.object(releases, "github", github):
            self.assertEqual(
                releases.select_release(releases.github_releases()).version, "0.1.0b10"
            )
        self.assertEqual(
            requested,
            [f"{releases.RELEASES}?per_page=100&page={page}" for page in (1, 2)],
        )

        for failure, detail in (
            (HTTPError(releases.RELEASES, 429, "", {}, None), "rate limit"),
            (URLError("offline"), "Could not reach GitHub"),
        ):
            with (
                patch.dict(os.environ, {"LC_ALL": "en"}),
                patch("urllib.request.OpenerDirector.open", side_effect=failure),
                self.assertRaisesRegex(releases.InstallError, detail),
                releases.github(releases.RELEASES),
            ):
                pass

    def test_version_text(self):
        for language in ("en", "ja", "zh-Hant", "zh-Hans"):
            self.assertEqual(cli.version_text("0.2.0b1", language), "0.2.0 beta 1")
            self.assertEqual(cli.version_text("0.2.0", language), "0.2.0")

    def test_occupied_home_guidance(self):
        for language, wording in (
            ("en", "Move it"),
            ("zh-TW", "移走它"),
            ("zh-CN", "移走它"),
            ("ja", "移動する"),
        ):
            with patch.dict(os.environ, {"LC_ALL": language}):
                text = releases.message("home_occupied", path="/fixture")
                self.assertIn(wording, text)
                self.assertIn("/fixture", text)
                self.assertIn("TELECHANT_HOME", text)

    def test_windows_launcher(self):
        default = releases.WINDOWS_LAUNCHER.format(home=r"%USERPROFILE%\TeleChant")
        custom = releases.WINDOWS_LAUNCHER.format(home=r"%~dp0.telechant-home-fixture")
        for text in (default, custom):
            self.assertTrue(text.isascii())
            self.assertIn("DisableDelayedExpansion", text)
            self.assertIn("python.exe", text)
            self.assertIn("goto #_undefined_# 2>NUL", text)
            self.assertIn('bot.py" %*', text)
            self.assertIn("Reinstall TeleChant.", text)


needs_installer = unittest.skipUnless(
    sys.version_info >= (3, 13),
    "The installer targets Python 3.13 and uses newer filesystem APIs.",
)


class BootstrapConfirmationTest(TerminalCase):
    prompt = "Continue with TeleChant installation? [y/N]"
    notices = (
        "https://github.com/TeleChant/telechant-bot/blob/main/THIRD_PARTY_LICENSES.md"
    )

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.calls = self.root / "calls"
        self.installed = self.root / "installed"
        self.command = (
            "/bin/sh",
            "-c",
            'unset TELECHANT_INSTALLER; cat "$1" | /bin/sh',
            "install",
            str(PROJECT / "install/install.sh"),
        )
        self.environment = {
            "HOME": str(self.root),
            "PATH": os.pathsep.join((str(self.root), os.defpath)),
            "TELECHANT_HOME": str(self.root / "install-target"),
            "TEST_CALLS": str(self.calls),
            "TEST_SCRATCH": str(self.root / "scratch"),
            "TEST_MANAGED_PYTHON": str(self.root / "managed-python"),
            "TEST_INSTALLED": str(self.installed),
        }
        tools = {
            "mktemp": (
                'printf "mktemp\n" >> "$TEST_CALLS"\n'
                'mkdir "$TEST_SCRATCH" && printf "%s\n" "$TEST_SCRATCH"\n'
            ),
            "curl": (
                'printf "curl %s\n" "$*" >> "$TEST_CALLS"\n'
                ': > "$TEST_SCRATCH/install.py"\n'
            ),
            "uv": (
                'printf "uv %s\n" "$*" >> "$TEST_CALLS"\n'
                'case "$2" in\n'
                "    install) exit 0 ;;\n"
                '    find) printf "%s\n" "$TEST_MANAGED_PYTHON" ;;\n'
                "    *) exit 99 ;;\n"
                "esac\n"
            ),
            "managed-python": (
                'printf "installer\n" >> "$TEST_CALLS"\n' ': > "$TEST_INSTALLED"\n'
            ),
        }
        for name, body in tools.items():
            tool = self.root / name
            tool.write_text("#!/bin/sh\n" + body, encoding="utf-8")
            tool.chmod(0o755)

    def confirm_terminal(self, answer, *, command=None):
        self.start(
            *(command or self.command), folder=self.root, environment=self.environment
        )
        self.read(self.prompt, seconds=4)
        self.assertIn(self.notices, self.output)
        self.assertIn("astral.sh", self.output)
        self.assertIn("telechant.com", self.output)
        self.assertFalse(self.calls.exists())
        self.type(answer)
        return self.ended(seconds=5)

    def assert_bootstrapped(self):
        mktemp, curl, install, find, installer = self.calls.read_text().splitlines()
        self.assertEqual(mktemp, "mktemp")
        self.assertIn("https://telechant.com/install.py", curl)
        self.assertEqual(install, "uv python install --no-config 3.13")
        self.assertEqual(find, "uv python find --no-config --no-project --system 3.13")
        self.assertEqual(installer, "installer")
        self.assertTrue(self.installed.is_file())

    def test_acceptance_reads_terminal_with_script_on_stdin(self):
        self.assertEqual(self.confirm_terminal(b"y\n"), 0)
        self.assert_bootstrapped()

    def test_declining_empty_and_eof_stop_before_side_effects(self):
        for answer in (b"n\n", b"\n", b"\x04"):
            with self.subTest(answer=answer):
                self.assertEqual(self.confirm_terminal(answer), 1)
                self.assertEqual(self.output.count(self.prompt), 1)
                self.assertFalse(self.calls.exists())
                self.assertFalse(self.installed.exists())

    def restrict_terminal_open(self, original, replacement):
        # Simulate a failed open without losing the real controlling terminal.
        source = Path(self.command[-1]).read_text(encoding="utf-8")
        self.assertEqual(source.count(original), 1)
        restricted = self.root / "restricted-install.sh"
        restricted.write_text(
            source.replace(original, replacement),
            encoding="utf-8",
        )
        return (*self.command[:-1], str(restricted))

    def test_readable_terminal_with_no_write_access_respects_decline_once(self):
        command = self.restrict_terminal_open(
            "show_install_confirmation >/dev/tty", "show_install_confirmation >/"
        )
        self.assertEqual(self.confirm_terminal(b"n\n", command=command), 1)
        self.assertEqual(self.output.count(self.prompt), 1)
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.installed.exists())

    def assert_terminal_failure_stops_installation(self, command, message):
        shell, flag, pipeline, name, script = command
        self.start(
            shell,
            flag,
            f'{pipeline} >"$TEST_CALLS.stdout" 2>"$TEST_CALLS.stderr"',
            name,
            script,
            folder=self.root,
            environment=self.environment,
        )
        self.assertEqual(self.ended(seconds=5), 1)
        self.assertIn(
            message,
            self.calls.with_suffix(".stderr").read_text(encoding="utf-8"),
        )
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.installed.exists())

    def test_readable_terminal_without_visible_output_stops_before_installing(self):
        command = self.restrict_terminal_open(
            "show_install_confirmation >/dev/tty", "show_install_confirmation >/"
        )
        self.assert_terminal_failure_stops_installation(
            command, "Could not display the installation prompt"
        )

    def test_attached_terminal_with_unreadable_input_stops_before_installing(self):
        command = self.restrict_terminal_open("3</dev/tty", "3</dev/null/no-terminal")
        self.assert_terminal_failure_stops_installation(
            command, "Could not read installation confirmation"
        )

    def test_no_controlling_terminal_installs_automatically(self):
        result = subprocess.run(
            self.command,
            env=self.environment,
            cwd=self.root,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(self.prompt, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assert_bootstrapped()


@unittest.skipIf(os.name == "nt", "The integration fixture uses a POSIX fake uv.")
class InstallTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "安裝 it's here"
        self.profile = self.root / "我的 profile"
        self.profile.mkdir()
        self.bin = self.profile / ".local/bin"
        self.launcher = self.bin / "telechant"
        self.log = self.root / "uv.log"
        self.uv = self.root / "uv"
        self.uv.write_text(f"#!{sys.executable} -I\n" + FAKE_UV)
        self.uv.chmod(0o755)
        self.tools = self.root / "tools"
        self.tools.mkdir()
        for name in (
            "sh",
            "uname",
            "mktemp",
            "rm",
            "env",
            "sed",
            "cat",
            "curl",
            "mkdir",
            "cp",
        ):
            executable = shutil.which(name)
            if executable:
                (self.tools / name).symlink_to(executable)
        self.source = self.archive("initial")
        self.env = {
            **os.environ,
            "LC_ALL": "en",
            "HOME": str(self.profile),
            "XDG_BIN_HOME": str(self.root / "xdg-bin"),
            "XDG_DATA_HOME": str(self.root / "xdg-data"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "TELECHANT_HOME": str(self.home),
            "TELECHANT_SOURCE": str(self.source),
            "TELECHANT_INSTALLER": str(Path(releases.__file__).resolve()),
            "UV": str(self.uv),
            "UV_PYTHON": "2.7",
            "UV_PROJECT_ENVIRONMENT": str(self.root / "wrong"),
            "VIRTUAL_ENV": str(self.root / "wrong"),
            "UV_TOOL_BIN_DIR": str(self.root / "uv-bin"),
            "TEST_UV_LOG": str(self.log),
            "PATH": os.pathsep.join((str(self.root), str(self.tools))),
        }

    def archive(self, name, extra=None, version=None, *, full=False, data_format=1):
        path = self.root / f"{name}.tar.gz"
        files = [
            "bot.py",
            "pyproject.toml",
            "app/cli.py",
            "app/paths.py",
            "app/translations.py",
            "app/storage/files.py",
            "app/storage/data_files.py",
            *(
                file.relative_to(PROJECT).as_posix()
                for file in (PROJECT / "app/locales").glob("*.json")
            ),
        ]
        if full:
            files += sorted(
                path.relative_to(PROJECT).as_posix()
                for path in (PROJECT / "app").rglob("*")
                if path.is_file() and "__pycache__" not in path.parts
            )
        with tarfile.open(path, "w:gz") as tar:
            for file in dict.fromkeys(files):
                contents = (PROJECT / file).read_bytes()
                if file == "bot.py":
                    contents = ARGV_FIXTURE + contents
                if file == "pyproject.toml" and version:
                    contents = f'[project]\nversion = "{version}"\n'.encode()
                if file == "app/storage/data_files.py" and data_format != 1:
                    contents = contents.replace(
                        b"DATA_FORMAT = 1", f"DATA_FORMAT = {data_format}".encode()
                    )
                self.add_file(tar, f"project/{file}", contents)
            self.add_file(tar, "project/fixture.txt", name.encode())
            self.add_file(tar, "project/__pycache__/ignored.pyc", b"ignore")
            if extra is not None:
                tar.addfile(extra, io.BytesIO(b""))
        return path

    @staticmethod
    def add_file(tar, name, contents):
        info = tarfile.TarInfo(name)
        info.size = len(contents)
        tar.addfile(info, io.BytesIO(contents))

    def execute(self, command, *, cwd=None, **overrides):
        return subprocess.run(
            command,
            env={**self.env, **overrides},
            cwd=cwd or self.root,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            encoding="utf-8",
            capture_output=True,
            timeout=30,
        )

    def run_install(self, **overrides):
        result = self.execute([sys.executable, releases.__file__], **overrides)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def assert_installed(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Enter telechant to get started.", result.stdout)
        current = (self.home / "current").read_text().strip()
        return self.home / "versions" / current

    @needs_installer
    def test_first_install_rerun_and_launcher(self):
        first = self.run_install()
        directory = self.assert_installed(first)
        self.assertIn("simulated uv progress", first.stderr)
        self.assertIn("Installing required packages", first.stdout)
        self.assertIn("Checking that TeleChant can start", first.stdout)
        self.assertIn("If telechant isn't found, run:", first.stdout)
        self.assertIn(str(self.launcher), first.stdout)
        for name in ("XDG_BIN_HOME", "XDG_DATA_HOME", "UV_TOOL_BIN_DIR"):
            self.assertFalse(Path(self.env[name]).exists())
        self.assertNotIn("tool dir --bin", self.log.read_text())
        manifest = json.loads((directory / ".complete").read_text())
        self.assertEqual(manifest["version"], directory.name)
        self.assertIsNone(manifest["tag"])
        self.assertNotIn("__pycache__/ignored.pyc", manifest["files"])
        self.assertIn("bot.py", manifest["files"])
        self.assertEqual(
            releases.file_hashes(directory)["bot.py"], manifest["files"]["bot.py"]
        )
        for folder in ("data", "ComfyUI"):
            (self.home / folder).mkdir()
            (self.home / folder / "keep").write_text("keep")
        (self.home / ".env").write_text("keep")
        (directory / "fixture.txt").write_text("modified by user")

        rerun = self.run_install()
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertIn("already up to date", rerun.stdout)
        self.assertEqual((self.home / "current").read_text().strip(), directory.name)
        self.assertEqual(self.log.read_text().count("sync --locked"), 2)
        self.assertIn("tool update-shell", self.log.read_text())
        self.assertEqual((directory / "fixture.txt").read_text(), "modified by user")
        for fixture in ("data/keep", "ComfyUI/keep", ".env"):
            self.assertEqual((self.home / fixture).read_text(), "keep")

        args = ["", "quoted ' phrase", "中文", "$HOME", "a b"]
        launched = self.execute([self.launcher, "--fixture", *args])
        self.assertEqual(launched.returncode, 37, launched.stderr)
        self.assertEqual(json.loads(launched.stdout), args)
        env = self.env.pop("TELECHANT_HOME")
        self.addCleanup(self.env.update, TELECHANT_HOME=env)
        self.assertEqual(
            self.execute([self.launcher, "--version"]).stdout,
            f"{directory.name} (test version)\n",
        )
        for invalid in ("../bad", f"{directory.name}\nextra", "name with spaces"):
            (self.home / "current").write_text(invalid)
            failed = self.execute([self.launcher, "--version"])
            self.assertEqual(failed.returncode, 1)
            self.assertIn("Reinstall TeleChant", failed.stderr)

    @needs_installer
    def test_repair_missing_python_and_rebuild_stale_environment(self):
        directory = self.assert_installed(self.run_install())
        settings = self.home / ".env"
        settings.write_text("keep")
        fixture = directory / "fixture.txt"
        fixture.write_text("modified")
        venv = directory / ".venv"
        python = venv / "bin/python"
        python.unlink()
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(python.is_file())
        self.assertEqual(self.log.read_text().count("sync --locked"), 2)

        stale = venv / "stale.dist-info"
        stale.mkdir()
        python.write_text("#!/bin/sh\nexit 1\n")
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(stale.exists())
        self.assertEqual(self.log.read_text().count("sync --locked"), 4)
        self.assertEqual(self.execute([self.launcher, "--version"]).returncode, 0)

        python.unlink()
        failed = self.run_install(TEST_VERIFY_FAIL="1")
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn("missing-package", failed.stderr)
        self.assertEqual(self.log.read_text().count("sync --locked"), 6)
        self.assertEqual((self.home / "current").read_text().strip(), directory.name)
        self.assertEqual(fixture.read_text(), "modified")
        self.assertEqual(settings.read_text(), "keep")

    @needs_installer
    def test_repair_rebuilds_after_sync_failure_in_existing_environment(self):
        directory = self.assert_installed(self.run_install())
        incomplete = directory / ".venv/incomplete"
        incomplete.touch()
        self.assert_installed(self.run_install())
        self.assertFalse(incomplete.exists())
        self.assertEqual(self.log.read_text().count("sync --locked"), 3)

    @needs_installer
    def test_reinstall_syncs_even_when_version_can_start(self):
        directory = self.assert_installed(self.run_install())
        package = directory / ".venv/package"
        package.unlink()
        self.assertEqual(self.execute([self.launcher, "--version"]).returncode, 0)
        self.assert_installed(self.run_install())
        self.assertTrue(package.is_file())

    @needs_installer
    def test_repair_rebuilds_packages_whose_records_survived(self):
        for index, (name, module, wrong_size) in enumerate(
            (
                ("pillow", "PIL/Image.py", False),
                ("psutil", "psutil/__init__.py", False),
                ("python-telegram-bot", "telegram/__init__.py", False),
                ("pillow", "PIL/Image.py", True),
                ("future-runtime", "future_runtime/data.txt", False),
            )
        ):
            with self.subTest(name=name, wrong_size=wrong_size):
                env = {
                    "TELECHANT_SOURCE": str(self.archive(f"record-{index}")),
                    "TEST_DIST": f"{name}:{module}",
                }
                directory = self.assert_installed(self.run_install(**env))
                site = directory / ".venv/site-packages"
                file = site / module
                expected = file.read_bytes()
                unrecorded = site / "future_package-1.dist-info"
                unrecorded.mkdir()
                (unrecorded / "METADATA").write_text(
                    "Name: future-package\nVersion: 1\n"
                )
                if index == 0:
                    self.assert_installed(self.run_install(**env))
                    self.assertTrue(unrecorded.is_dir())
                if wrong_size:
                    file.write_bytes(b"short")
                else:
                    shutil.rmtree(file.parent)
                self.assertEqual(
                    self.execute([self.launcher, "--version"]).returncode, 0
                )
                before = self.log.read_text().count("sync --locked")
                self.assertEqual(
                    self.assert_installed(self.run_install(**env)), directory
                )
                self.assertEqual(
                    self.log.read_text().count("sync --locked"), before + 2
                )
                self.assertEqual(file.read_bytes(), expected)
                self.assertFalse(unrecorded.exists())

    @needs_installer
    def test_update_rejects_unusable_environment_without_affecting_user_data(self):
        old = self.install_update_fixture()
        kept = [self.home / item for item in ("data/settings", ".env", "ComfyUI/keep")]
        for file in kept:
            file.parent.mkdir(exist_ok=True)
            file.write_bytes(file.name.encode())
        env = {
            "TELECHANT_SOURCE": str(self.archive("recorded-update", full=True)),
            "TEST_DIST": "pillow:PIL/Image.py",
        }
        command = [self.launcher, "update"]
        for failure, detail in (
            ("TEST_RECORD_FAIL", "pillow: missing PIL/Image.py"),
            (
                "TEST_IMPORT_FAIL",
                "pillow: could not import PIL.Image: ImportError: broken binary",
            ),
        ):
            with self.subTest(failure=failure):
                before = self.log.read_text().count("sync --locked")
                result = self.execute(command, **env, **{failure: "1"})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(detail, result.stderr)
                self.assertEqual(
                    self.log.read_text().count("sync --locked"), before + 2
                )
                self.assertEqual(releases.current_version(self.home), old.name)
                self.assertEqual(
                    list((self.home / "versions").glob("*/.complete")),
                    [old / ".complete"],
                )
                self.assertEqual(
                    self.execute([self.launcher, "--version"]).returncode, 0
                )
        self.assertNotEqual(self.assert_installed(self.execute(command, **env)), old)
        self.assertEqual(
            [file.read_bytes() for file in kept], [file.name.encode() for file in kept]
        )

    @needs_installer
    def test_reinstall_finishes_path_setup_and_restores_launcher_permissions(self):
        profile = self.root / "profile"
        self.env["TEST_PATH_FILE"] = str(profile)
        self.assert_installed(self.run_install())
        profile.unlink()
        self.launcher.chmod(0o644)
        rerun = self.run_install()
        self.assert_installed(rerun)
        self.assertEqual(profile.read_text(), str(self.bin))
        self.assertIn("If telechant isn't found, run:", rerun.stdout)
        self.assertIn(str(self.launcher), rerun.stdout)
        self.assertEqual(self.execute([self.launcher, "--version"]).returncode, 0)

    @needs_installer
    def test_path_update_is_best_effort(self):
        for on_path, fail in ((True, False), (False, False), (False, True)):
            with self.subTest(on_path=on_path, fail=fail):
                updates = (
                    self.log.read_text().count("tool update-shell")
                    if self.log.exists()
                    else 0
                )
                source = self.archive(f"path-{on_path}-{fail}")
                path = self.env["PATH"]
                if on_path:
                    path = os.pathsep.join((str(self.bin), path))
                result = self.run_install(
                    TELECHANT_SOURCE=str(source),
                    TEST_PATH_FAIL="1" if fail else "",
                    PATH=path,
                )
                self.assert_installed(result)
                self.assertEqual(
                    self.log.read_text().count("tool update-shell"),
                    updates + (not on_path),
                )
                self.assertNotIn("Reopen your terminal", result.stdout)
                self.assertIn("If telechant isn't found, run:", result.stdout)
                self.assertEqual(
                    "add this directory to PATH" in result.stdout,
                    fail,
                )
                self.assertIn(str(self.launcher), result.stdout)

    @needs_installer
    def test_signals_cancel_each_stage_and_allow_retry(self):
        extract = """
import os, sys, time
from pathlib import Path
from app.setup import releases

def pause(_source, _output, _length=0):
    Path(os.environ["TEST_CHECKPOINT"]).write_text(str(os.getpid()))
    time.sleep(60)

releases.shutil.copyfileobj = pause
sys.exit(releases.main())
"""
        previous = self.install_update_fixture()
        current = self.home / "current"
        checkpoint = self.root / "checkpoint"
        for stage in ("extract", "sync", "verify"):
            for sig in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(stage=stage, signal=sig.name):
                    checkpoint.unlink(missing_ok=True)
                    source = self.archive(f"{stage}-{sig.name}", full=True)
                    env = {
                        **self.env,
                        "TELECHANT_SOURCE": str(source),
                        "TEST_BLOCK": stage,
                        "TEST_CHECKPOINT": str(checkpoint),
                        "PYTHONPATH": str(PROJECT),
                    }
                    if stage == "extract":
                        command = [sys.executable, "-c", extract]
                    elif stage == "sync" and sig == signal.SIGTERM:
                        command = [
                            shutil.which("dash") or "/bin/sh",
                            PROJECT / "install/install.sh",
                        ]
                    elif stage == "sync":
                        command = [self.launcher, "update"]
                    else:
                        command = [sys.executable, releases.__file__]
                    updates = self.log.read_text().count("tool update-shell")
                    with subprocess.Popen(
                        command,
                        env=env,
                        cwd=self.root,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        start_new_session=True,
                        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
                    ) as process:
                        try:
                            for _ in range(500):
                                if (
                                    checkpoint.exists() and checkpoint.stat().st_size
                                ) or process.poll() is not None:
                                    break
                                time.sleep(0.02)
                            self.assertTrue(checkpoint.exists(), stage)
                            child = int(checkpoint.read_text())
                            os.killpg(process.pid, sig)
                            _, stderr = process.communicate(timeout=10)
                            expected = (
                                (128 + sig, -sig) if stage == "sync" else (128 + sig,)
                            )
                            self.assertIn(process.returncode, expected, stderr)
                            self.assertIn("Installation interrupted", stderr)
                            self.assertNotIn("Traceback", stderr)
                            with self.assertRaises(ProcessLookupError):
                                os.kill(child, 0)
                        finally:
                            if process.poll() is None:
                                os.killpg(process.pid, signal.SIGKILL)
                    self.assertEqual(current.read_text().strip(), previous.name)
                    self.assertEqual(
                        self.log.read_text().count("tool update-shell"), updates
                    )
                    digest = hashlib.sha256(source.read_bytes()).hexdigest()[:12]
                    pending = self.home / "versions" / f"test-{digest}"
                    self.assertFalse((pending / ".complete").exists())
                    (pending / "partial").touch()
                    previous = self.assert_installed(
                        self.run_install(TELECHANT_SOURCE=str(source))
                    )
                    self.assertFalse((previous / "partial").exists())

    @needs_installer
    def test_sync_failure_preserves_old_version(self):
        previous = self.assert_installed(self.run_install())
        source = self.archive("another")
        result = self.run_install(TELECHANT_SOURCE=str(source), TEST_SYNC_FAIL="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("simulated sync error", result.stderr)
        self.assertEqual((self.home / "current").read_text().strip(), previous.name)
        self.assertEqual(
            list(self.home.glob("versions/*/.complete")), [previous / ".complete"]
        )
        self.assertEqual(self.execute([self.launcher, "--version"]).returncode, 0)

    @needs_installer
    def test_switch_failure_rolls_back(self):
        previous = self.assert_installed(self.run_install())
        source = self.archive("another")
        before = self.launcher.read_bytes()
        updates = self.log.read_text().count("tool update-shell")
        write = releases.atomic_write

        def fail_launcher(path, *args):
            if path == self.launcher:
                raise OSError("simulated launcher write error")
            return write(path, *args)

        with (
            patch.dict(
                os.environ,
                {**self.env, "TELECHANT_SOURCE": str(source), "LC_ALL": "ja"},
            ),
            patch.object(releases, "atomic_write", fail_launcher),
        ):
            self.assertEqual(releases.main(), 1)
        self.assertEqual((self.home / "current").read_text().strip(), previous.name)
        self.assertEqual(self.launcher.read_bytes(), before)
        self.assertEqual(self.log.read_text().count("tool update-shell"), updates)
        self.assertEqual(
            list(self.home.glob("versions/*/.complete")), [previous / ".complete"]
        )

    def install_update_fixture(self):
        self.env["TELECHANT_SOURCE"] = str(self.archive("update-base", full=True))
        return self.assert_installed(self.run_install())

    def test_update_checkout(self):
        result = self.execute(
            [sys.executable, PROJECT / "bot.py", "--update"],
            LC_ALL="zh-TW",
            PYTHONIOENCODING="cp1252",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("請用 git pull", result.stdout)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.home.exists())

    @needs_installer
    def test_redirected_output_with_legacy_encoding(self):
        self.env["PYTHONIOENCODING"] = "cp1252"
        original = self.install_update_fixture()
        source = self.archive("encoded-update", full=True)
        updated = self.execute([self.launcher, "update"], TELECHANT_SOURCE=str(source))
        self.assert_installed(updated)
        self.assertIn(str(self.home), updated.stdout)
        occupied = self.root / "已使用"
        occupied.mkdir()
        (occupied / "other").touch()
        failure = self.run_install(TELECHANT_HOME=str(occupied))
        self.assertEqual(failure.returncode, 1, failure.stderr)
        self.assertIn(str(occupied), failure.stderr)
        self.assertTrue(original.exists())

    @needs_installer
    def test_update_preserves_modified_versions(self):
        original = self.install_update_fixture()
        (original / "fixture.txt").write_text("edited")
        second_source = self.archive("update-second", full=True)
        second = self.assert_installed(
            self.execute([self.launcher, "update"], TELECHANT_SOURCE=str(second_source))
        )
        self.assertIn("update", self.execute([self.launcher, "--help"]).stdout)
        latest = self.execute(
            [self.launcher, "--update"], TELECHANT_SOURCE=str(second_source)
        )
        self.assertEqual(latest.returncode, 0, latest.stderr)
        self.assertIn("already up to date", latest.stdout)
        self.assertFalse((self.home / "backups").exists())

        self.assert_installed(
            self.execute(
                [self.launcher, "update"],
                TELECHANT_SOURCE=str(self.archive("update-third", full=True)),
            )
        )
        partial = self.home / "versions/test-0123456789ab"
        partial.mkdir()
        os.utime(partial, (1, 1))
        result = self.execute(
            [self.launcher, "update"],
            TELECHANT_SOURCE=str(self.archive("update-fourth", full=True)),
        )
        self.assert_installed(result)
        self.assertIn(str(original), result.stdout)
        self.assertTrue(original.exists())
        self.assertFalse(second.exists())
        self.assertFalse(partial.exists())
        self.assertEqual(len(list((self.home / "versions").iterdir())), 3)

    @needs_installer
    def test_update_running_keeps_old_versions_and_lock(self):
        from app.setup.first_start import runtime_lock

        original = self.install_update_fixture()
        newer = self.archive("update-second", full=True)
        self.assert_installed(
            self.execute([self.launcher, "update"], TELECHANT_SOURCE=str(newer))
        )
        data = self.home / "data"
        lock_file = data / "bot.lock"
        self.assertFalse(lock_file.exists())
        with runtime_lock(data) as held:
            self.assertTrue(held)
            lock_stat = lock_file.stat()
            result = self.execute(
                [self.launcher, "update"],
                TELECHANT_SOURCE=str(self.archive("update-running", full=True)),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Restart the Bot", result.stdout)
            self.assertEqual(lock_file.stat().st_ino, lock_stat.st_ino)
            self.assertEqual(lock_file.stat().st_mtime_ns, lock_stat.st_mtime_ns)
            with runtime_lock(data) as still_running:
                self.assertFalse(still_running)
        self.assertFalse(update.bot_running(data))
        self.assertTrue(original.exists())

    @needs_installer
    def test_update_selects_public_release_without_downgrading(self):
        original = self.install_update_fixture()
        stable = self.archive("public", version="0.2.0", full=True)
        output = io.StringIO()
        with patch.dict(os.environ, self.env), redirect_stdout(output):
            del os.environ["TELECHANT_SOURCE"]
            with (
                patch.object(
                    releases, "github_releases", return_value=[entry("v0.2.0")]
                ),
                patch.object(
                    releases, "github", return_value=io.BytesIO(stable.read_bytes())
                ),
            ):
                self.assertEqual(releases.run_installer(update.update, self.home), 0)
            with (
                patch.object(
                    releases, "github_releases", return_value=[entry("v0.1.0")]
                ),
                patch.object(releases, "github") as download,
            ):
                self.assertEqual(releases.run_installer(update.update, self.home), 0)
                download.assert_not_called()
        self.assertTrue(original.exists())
        self.assertIn("0.2.0 is newer than 0.1.0", output.getvalue())
        self.assertEqual((self.home / "current").read_text().strip(), "0.2.0")

    @needs_installer
    def test_update_backup_and_sync_failure(self):
        original = self.install_update_fixture()
        source = str(self.archive("update-format", full=True, data_format=2))
        data = self.home / "data"
        data.mkdir()
        (data / "format.local").write_text("1\n")
        (data / "settings.json").write_text("private fixture")
        (data / "picture.png").touch()
        (data / "bot.lock").touch()
        (data / "outside").symlink_to(self.uv)
        env = self.home / ".env"
        env.write_text("TOKEN=private fixture\n")
        current = self.home / "current"
        failed = self.execute(
            [self.launcher, "update"], TELECHANT_SOURCE=source, TEST_SYNC_FAIL="1"
        )
        self.assertEqual(failed.returncode, 1)
        self.assertIn("simulated sync error", failed.stderr)
        self.assertEqual(current.read_text().strip(), original.name)
        backup_root = self.home / "backups"
        backup_root.symlink_to(self.root, target_is_directory=True)
        failed = self.execute([self.launcher, "update"], TELECHANT_SOURCE=source)
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn("Could not back up", failed.stderr)
        self.assertEqual(current.read_text().strip(), original.name)
        self.assertEqual(
            list((self.home / "versions").glob("*/.complete")), [original / ".complete"]
        )
        backup_root.unlink()
        success = self.execute([self.launcher, "update"], TELECHANT_SOURCE=source)
        self.assert_installed(success)
        self.assertNotIn("private fixture", success.stdout + success.stderr)
        (saved,) = backup_root.iterdir()
        self.assertEqual((saved / ".env").read_bytes(), env.read_bytes())
        self.assertEqual(
            (saved / "data/settings.json").read_bytes(),
            (data / "settings.json").read_bytes(),
        )
        self.assertTrue((saved / "data/picture.png").is_file())
        self.assertFalse((saved / "data/bot.lock").exists())
        self.assertFalse((saved / "data/outside").exists())
        for path in (saved, saved / "data", saved / ".env"):
            self.assertEqual(path.stat().st_mode & 0o077, 0)

    @needs_installer
    def test_reinstall_upgrade_uses_shared_backup_without_cleaning_old_versions(self):
        first = self.assert_installed(self.run_install())
        second = self.assert_installed(
            self.run_install(TELECHANT_SOURCE=str(self.archive("second")))
        )
        (second / "fixture.txt").write_text("local change")
        data = self.home / "data"
        data.mkdir()
        (data / "settings").write_text("keep")
        source = str(self.archive("raised-format", data_format=2))
        backups = self.home / "backups"
        backups.symlink_to(self.root)
        failed = self.run_install(TELECHANT_SOURCE=source)
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn("Could not back up", failed.stderr)
        self.assertEqual((self.home / "current").read_text().strip(), second.name)
        backups.unlink()
        success = self.run_install(TELECHANT_SOURCE=source)
        self.assert_installed(success)
        self.assertIn(f"Kept the modified version at {second}", success.stdout)
        (saved,) = backups.iterdir()
        self.assertEqual((saved / "data/settings").read_text(), "keep")
        self.assertTrue(first.exists())
        self.assertEqual((second / "fixture.txt").read_text(), "local change")

    @needs_installer
    def test_no_release_or_commit_archive(self):
        commit = "0123456789abcdef" * 2 + "01234567"
        with (
            patch.dict(os.environ, self.env),
            patch.object(releases, "github_releases", return_value=[]),
        ):
            del os.environ["TELECHANT_SOURCE"]
            self.assertEqual(releases.main(), 0)
            self.assertFalse((self.home / "current").exists())

            os.environ["TELECHANT_SOURCE"] = commit
            with (
                patch.object(
                    releases,
                    "github",
                    return_value=io.BytesIO(self.source.read_bytes()),
                ) as github,
                patch.object(releases, "github_releases") as list_releases,
            ):
                self.assertEqual(releases.main(), 0)
            github.assert_called_once_with(f"{releases.ARCHIVES}/{commit}")
            list_releases.assert_not_called()
        self.assertEqual(
            (self.home / "current").read_text().strip(), f"test-{commit[:12]}"
        )

    @needs_installer
    def test_beta_display_and_downgrade_prevention(self):
        with patch.dict(os.environ, self.env):
            del os.environ["TELECHANT_SOURCE"]
            beta = self.archive("beta", version="0.3.0b1")
            output = io.StringIO()
            with (
                patch.object(
                    releases, "github_releases", return_value=[entry("v0.3.0-beta.1")]
                ),
                patch.object(
                    releases, "github", return_value=io.BytesIO(beta.read_bytes())
                ),
                redirect_stdout(output),
            ):
                self.assertEqual(releases.main(), 0)
            self.assertIn("Install TeleChant 0.3.0 beta 1", output.getvalue())
            self.assertIn("Downloading TeleChant", output.getvalue())
            output = io.StringIO()
            with (
                patch.object(
                    releases, "github_releases", return_value=[entry("v0.2.0")]
                ),
                patch.object(releases, "github") as github,
                redirect_stdout(output),
            ):
                self.assertEqual(releases.main(), 0)
                github.assert_not_called()
            self.assertIn("0.3.0 beta 1 is newer than 0.2.0", output.getvalue())
            self.assertEqual((self.home / "current").read_text(), "0.3.0b1\n")
        self.assertGreater(
            releases.version_key("0.2.0"), releases.version_key("0.2.0b10")
        )
        self.assertGreater(
            releases.version_key("0.2.0b10"), releases.version_key("0.2.0b2")
        )

    @needs_installer
    def test_test_version_can_switch_to_stable(self):
        self.assert_installed(self.run_install())
        stable = self.archive("stable", version="0.2.0")
        with (
            patch.dict(os.environ, self.env),
            patch.object(releases, "github_releases", return_value=[entry("v0.2.0")]),
            patch.object(
                releases, "github", return_value=io.BytesIO(stable.read_bytes())
            ),
            redirect_stdout(io.StringIO()),
        ):
            del os.environ["TELECHANT_SOURCE"]
            self.assertEqual(releases.main(), 0)
        self.assertEqual((self.home / "current").read_text(), "0.2.0\n")

    @needs_installer
    def test_unsafe_archive_entries(self):
        for name, kind, target in (
            ("/absolute", tarfile.REGTYPE, ""),
            ("project/../escape", tarfile.REGTYPE, ""),
            ("project/jump", tarfile.SYMTYPE, "../../escape"),
            ("project/hard", tarfile.LNKTYPE, "outside/files"),
            ("project/pipe", tarfile.FIFOTYPE, ""),
        ):
            with self.subTest(name=name):
                info = tarfile.TarInfo(name)
                info.type, info.linkname = kind, target
                result = self.run_install(
                    TELECHANT_SOURCE=str(self.archive("unsafe", info))
                )
                self.assertEqual(result.returncode, 1, result.stdout)
        self.assertFalse((self.home / "current").exists())
        self.assertFalse(list(self.home.glob("versions/*/.complete")))
        self.assertFalse((self.home / "escape").exists())

    def test_occupied_home_and_launcher(self):
        self.home.mkdir()
        (self.home / ".git").mkdir()
        occupied = self.run_install()
        self.assertIn("location is already occupied", occupied.stderr)
        self.assertEqual(list(self.home.iterdir()), [self.home / ".git"])
        self.bin.mkdir(parents=True)
        self.launcher.write_text("foreign launcher")
        other_home = self.root / "other home"
        collision = self.run_install(TELECHANT_HOME=str(other_home))
        self.assertIn("Another launcher already exists", collision.stderr)
        self.assertEqual(self.launcher.read_text(), "foreign launcher")
        self.assertFalse((other_home / "current").exists())

    def test_second_install_stops_at_lock(self):
        with patch.dict(os.environ, self.env):
            home = releases.install_home()
            stale = home / ".telechant-tmp-1234abcd"
            stale.mkdir()
            with releases.install_lock(home):
                result = self.run_install()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Another TeleChant installation is running", result.stderr)
        self.assertFalse(self.log.exists())
        self.assertTrue(stale.is_dir())

    def test_empty_home_and_cleanup_of_owned_temp_directories(self):
        self.home.mkdir()
        with patch.dict(os.environ, self.env):
            self.assertEqual(releases.install_home(), self.home)
            stale = self.home / ".telechant-tmp-ab_23456"
            unrelated = self.home / ".telechant-personal-notes"
            stale.mkdir()
            unrelated.mkdir()
            nested = unrelated / ".telechant-tmp-12345678"
            nested.mkdir()
            same_name_file = self.home / ".telechant-tmp-file1234"
            same_name_file.touch()
            alias = self.home / ".telechant-tmp-link1234"
            alias.symlink_to(unrelated, target_is_directory=True)
            self.assertEqual(releases.run_installer(lambda home, uv: None), 0)
        self.assertFalse(stale.exists())
        self.assertTrue(nested.is_dir())
        self.assertTrue(same_name_file.is_file())
        self.assertTrue(alias.is_symlink())

    def test_interrupted_empty_install_marker_can_be_recovered(self):
        self.home.mkdir()
        marker = self.home / releases.HOME_MARKER
        marker.touch()
        with patch.dict(os.environ, self.env):
            self.assertEqual(releases.install_home(), self.home)
        self.assertEqual(marker.read_text(), releases.MARKER)

    @needs_installer
    def test_uv_search_and_bootstrap_ignore_relative_path(self):
        absolute = self.root / "absolute bin"
        absolute.mkdir()
        trusted = absolute / "uv"
        shutil.copy2(self.uv, trusted)
        self.uv.write_text("#!/bin/sh\nexit 99\n")
        local = self.root / "relative"
        local.mkdir()
        shutil.copy2(self.uv, local / "uv")
        path = os.pathsep.join(("", ".", "relative", str(absolute), str(self.tools)))
        with patch.dict(os.environ, {**self.env, "UV": "./uv", "PATH": path}):
            self.assertEqual(releases.find_uv(), trusted)
        sh = shutil.which("dash") or shutil.which("sh")
        result = self.execute(
            [sh, PROJECT / "install/install.sh"], PATH=path, UV="./uv"
        )
        self.assert_installed(result)

    @needs_installer
    def test_uv_lookup_skips_active_virtualenv_and_conda(self):
        active = self.root / "active .venv"
        conda = self.root / "conda"
        for root in (active, conda):
            folder = root / "bin"
            folder.mkdir(parents=True)
            uv = folder / "uv"
            uv.write_text("#!/bin/sh\nexit 99\n")
            uv.chmod(0o755)
        env = {
            "VIRTUAL_ENV": str(active) + "/",
            "CONDA_PREFIX": str(conda),
            "UV": str(active / "bin/uv"),
            "PATH": os.pathsep.join(
                (str(active / "bin"), str(conda / "bin"), self.env["PATH"])
            ),
        }
        with patch.dict(os.environ, {**self.env, **env}):
            self.assertEqual(releases.find_uv(), self.uv)
        self.assert_installed(
            self.execute(["/bin/sh", PROJECT / "install/install.sh"], **env)
        )

    @needs_installer
    def test_install_rerun_start_and_update_never_execute_project_or_path_tools(self):
        parent = self.root / "project"
        cwd = parent / "sub"
        cwd.mkdir(parents=True)
        traps = self.root / "untrusted path"
        traps.mkdir()
        calls = self.root / "unexpected calls"
        for directory in (parent, cwd, traps):
            targets = [directory]
            if directory != traps:
                targets.append(directory / ".venv/bin")
            for target in targets:
                target.mkdir(parents=True, exist_ok=True)
                for name in ("python", "python3", "python3.13", "git", "uv"):
                    if target == traps and name == "uv":
                        continue
                    executable = target / name
                    executable.write_text(
                        '#!/bin/sh\nprintf "%s\\n" "$0" >>"$TEST_CALLS"\nexit 99\n'
                    )
                    executable.chmod(0o755)
        environment = {
            "PATH": os.pathsep.join((str(traps), self.env["PATH"])),
            "TEST_CALLS": str(calls),
            "CONDA_PREFIX": str(cwd / ".venv"),
            "VIRTUAL_ENV": str(parent / ".venv"),
            "PYTHONHOME": str(parent / ".venv"),
            "PYTHONPATH": str(parent),
            "UV_PYTHON": str(traps / "python"),
            "UV_NO_MANAGED_PYTHON": "1",
            "UV_PYTHON_INSTALL_DIR": str(parent / ".venv"),
        }
        self.env["TELECHANT_SOURCE"] = str(self.archive("probe-original", full=True))
        bootstrap = ["/bin/sh", PROJECT / "install/install.sh"]
        self.assert_installed(self.execute(bootstrap, cwd=cwd, **environment))
        self.assert_installed(self.execute(bootstrap, cwd=cwd, **environment))
        version = self.execute([self.launcher, "--version"], cwd=cwd, **environment)
        self.assertEqual(version.returncode, 0, version.stderr)
        newer = self.archive("probe-update", full=True)
        self.assert_installed(
            self.execute(
                [self.launcher, "update"],
                cwd=cwd,
                TELECHANT_SOURCE=str(newer),
                **environment,
            )
        )
        self.assertFalse(calls.exists())

    @needs_installer
    def test_bootstrap_dash(self):
        sh = shutil.which("dash") or shutil.which("sh")
        script = PROJECT / "install/install.sh"
        self.assertEqual(self.execute([sh, "-n", script]).returncode, 0)
        self.assertEqual(
            self.execute(
                [sh, script], TELECHANT_INSTALLER="https://example.invalid/install.py"
            ).returncode,
            1,
        )
        self.assert_installed(self.execute([sh, script]))
        self.assertIn("python install --no-config 3.13", self.log.read_text())
        self.assertIn(
            "python find --no-config --no-project --system 3.13",
            self.log.read_text(),
        )
        failed = self.execute(
            [sh, script],
            TELECHANT_SOURCE=str(self.archive("sync-failure")),
            TEST_SYNC_FAIL="1",
        )
        self.assertEqual(failed.returncode, 1)
        self.assertIn("simulated sync error", failed.stderr)
        self.assertNotIn("Could not run the TeleChant installer", failed.stderr)

    @needs_installer
    def test_bootstrap_pipeline_only_exports_path_on_success(self):
        sh = shutil.which("dash") or shutil.which("sh")
        command = [
            sh,
            "-c",
            'cat "$1" | sh && export PATH="$HOME/.local/bin:$PATH" && telechant --version',
            "install",
            PROJECT / "install/install.sh",
        ]
        failed = self.execute(command, TEST_SYNC_FAIL="1")
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertNotIn("telechant: not found", failed.stderr)
        self.assertNotIn("tool update-shell", self.log.read_text())
        result = self.execute(command)
        current = self.assert_installed(result)
        self.assertIn(current.name, result.stdout.splitlines()[-1])

    def test_bootstrap_failure_messages(self):
        fake_bin = self.root / "commands"
        fake_bin.mkdir()
        curl = fake_bin / "curl"
        curl.write_text("""#!/bin/sh
while [ "$#" -gt 2 ]; do
    case "$1" in https://*) url=$1 ;; esac
    shift
done
case "$url" in
    https://astral.sh/*)
        [ "$FAIL_STEP" != uv_download ] || exit 1
        printf '%s\n' '[ "$FAIL_STEP" != uv_install ] || exit 1' \\
            '[ "$UV_INSTALL_DIR" = "$HOME/.local/bin" ] || exit 1' \\
            '[ "${UV_UNMANAGED_INSTALL+x}" != x ] || exit 1' \\
            '[ "$UV_NO_MODIFY_PATH" = 1 ] || exit 1' \\
            'mkdir -p "$UV_INSTALL_DIR"' 'cp "$FAKE_UV" "$UV_INSTALL_DIR/uv"' > "$2"
        ;;
    https://telechant.com/*)
        [ "$FAIL_STEP" != installer_download ] || exit 1
        : > "$2"
        ;;
    *) exit 99 ;;
esac
""")
        curl.chmod(0o755)
        self.uv.write_text("""#!/bin/sh
case "$2" in
    install) [ "$FAIL_STEP" != python_install ]; exit $? ;;
    find) [ "$FAIL_STEP" != python_find ] || exit 1; printf '%s\\n' "$FAKE_PYTHON" ;;
esac
""")
        fake_python = self.root / "managed-python"
        fake_python.write_text("""#!/bin/sh
if [ "$FAIL_STEP" = explained ]; then
    printf 'Shared installer explained the failure.\n' >&2
    : > "$TELECHANT_INSTALL_STATUS"
fi
[ "$FAIL_STEP" != success ] || exit 0
exit 17
""")
        fake_python.chmod(0o755)
        self.env.pop("TELECHANT_INSTALLER")
        sh = shutil.which("dash") or shutil.which("sh")
        script = PROJECT / "install/install.sh"
        for step, line in (
            ("uv_download", "Could not download uv from astral.sh."),
            ("uv_install", "Could not install uv."),
            (
                "installer_download",
                "Could not download the TeleChant installer from telechant.com.",
            ),
            ("python_install", "Could not install Python 3.13 with uv."),
            ("python_find", "Could not locate uv-managed Python 3.13."),
            (
                "installer_run",
                "Could not run the TeleChant installer with Python 3.13.",
            ),
            ("explained", "Shared installer explained the failure."),
            ("success", ""),
        ):
            with self.subTest(step=step):
                result = self.execute(
                    [sh, script],
                    PATH=os.pathsep.join((str(fake_bin), str(self.tools))),
                    FAKE_UV=str(self.uv),
                    FAKE_PYTHON=str(fake_python),
                    FAIL_STEP=step,
                    UV_INSTALL_DIR=str(self.root / "uv-install"),
                    UV_UNMANAGED_INSTALL=str(self.root / "uv-unmanaged"),
                )
                if step == "success":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertTrue((self.bin / "uv").is_file())
                    continue
                self.assertEqual(
                    result.returncode,
                    17 if step in ("installer_run", "explained") else 1,
                )
                self.assertTrue(result.stderr.startswith(line), result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1)
                if step in ("python_install", "python_find"):
                    self.assertIn("update uv", result.stderr.lower())
                elif step != "explained":
                    self.assertIn("run the same command again", result.stderr.lower())

    def test_checkout_and_installed_paths(self):
        checkout = self.root / "checkout" / "versions" / "test-checkout"
        (checkout / "app").mkdir(parents=True)
        shutil.copy(PROJECT / "app/paths.py", checkout / "app/paths.py")
        probe = "from app.paths import HOME, COMMAND; print(HOME); print(COMMAND)"
        environment = {
            key: value
            for key, value in self.env.items()
            if key not in ("TELECHANT_HOME", "TELECHANT_COMMAND")
        }
        environment["PYTHONPATH"] = str(checkout)

        def inspect(env):
            result = subprocess.run(
                [sys.executable, "-B", "-c", probe],
                env=env,
                cwd=self.root,
                encoding="utf-8",
                capture_output=True,
                check=True,
                timeout=10,
            )
            return result.stdout.splitlines()

        self.assertEqual(inspect(environment), [str(checkout), "None"])
        (checkout / ".complete").touch()
        self.assertEqual(
            inspect(environment), [str(checkout.parent.parent), "telechant"]
        )
        explicit = {
            **environment,
            "TELECHANT_HOME": str(self.home),
            "TELECHANT_COMMAND": "other",
        }
        self.assertEqual(inspect(explicit), [str(self.home), "None"])
