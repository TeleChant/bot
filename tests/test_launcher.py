import io
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import tests
from tests.test_data_files import program

from app import cli, main, paths
from app.comfy import state
from app.paths import HOME, PROJECT
from app.setup import setup_host, watch
from app.translations import translate

# Configure the fixture after the guard has cleared launch variables.
LAUNCH = """
import os, runpy, sys
from pathlib import Path
import tests
root, command, version, mode, *args = sys.argv[1:]
os.environ.update(TELECHANT_HOME=root, TELECHANT_COMMAND=command)
if version:
    os.environ["TELECHANT_VERSION"] = version
if mode in ("no-settings", "report-only"):
    allowed = "format.local" if mode == "no-settings" else "install-report.local.json"
    def audit(event, args):
        if event == "open" and isinstance(args[0], (str, bytes)):
            path = Path(os.fsdecode(args[0]))
            if path.is_relative_to(root) and path.name != allowed:
                raise AssertionError("Opened settings before the format check")
    sys.addaudithook(audit)
elif mode == "watch":
    from app.setup import watch
    watch.main = lambda: print("watch")
sys.argv = ["bot.py", *args]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class LauncherTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def launch(self, *args, command="", version="", mode="", language="en"):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                LAUNCH,
                str(self.root),
                command,
                version,
                mode,
                *args,
            ],
            cwd=PROJECT,
            env={**os.environ, "LC_ALL": language, "PYTHONIOENCODING": "utf-8"},
            capture_output=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertNotIn("Traceback", result.stderr)
        return result

    def test_report_can_run_without_settings_or_bot_lock(self):
        data = self.root / "data"
        data.mkdir()
        (data / "bot.lock").touch()
        (self.root / ".env").write_text("TELEGRAM_BOT_TOKEN=private")
        for args, command in ((("--report",), ""), (("report",), "telechant")):
            for language, lang in (
                ("en", "en"),
                ("zh_TW", "zh-Hant"),
                ("zh_CN", "zh-Hans"),
                ("ja_JP", "ja"),
            ):
                result = self.launch(
                    *args, command=command, language=language, mode="report-only"
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout.strip(), translate(lang, "report_missing")
                )
                self.assertEqual(result.stderr, "")

    def test_separate_home(self):
        self.assertEqual(HOME, PROJECT)
        checkout = program(self.root / "version")
        home = self.root / "home"
        home.mkdir()
        before = {path.relative_to(checkout) for path in checkout.rglob("*")}
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(PROJECT / "tests/data_flow.py"),
                str(checkout),
                str(home),
            ],
            cwd=self.root,
            env={**os.environ, "PYTHONPATH": str(PROJECT)},
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            {path.name for path in home.iterdir()}, {".env", "data", "ComfyUI"}
        )
        self.assertEqual(
            {path.relative_to(checkout) for path in checkout.rglob("*")}, before
        )

        self.root = self.root / "missing"
        result = self.launch("watch", mode="watch")
        self.assertEqual(result.returncode, 1)
        self.assertIn("TELECHANT_HOME", result.stderr)
        self.assertFalse(self.root.exists())
        self.root.touch()
        self.assertEqual(self.launch("watch", mode="watch").returncode, 1)
        self.root = Path("relative")
        self.assertEqual(self.launch("watch", mode="watch").returncode, 1)

    def test_command_text_and_busy_language(self):
        originals = {
            "en": (
                "Start the Bot with {}",
                "To change the language, run {}",
                "Start the bot as usual with {}",
                "Image tagging is not set up. Run {} --tagger on the host, or add your own tagger.local.json.",
            ),
            "ja": (
                "Bot の起動コマンドは {} です。",
                "言語を変更するには {} を実行してください。",
                "通常どおり {} で起動してください。",
                "画像タグ付けは設定されていません。ホストで {} --tagger を実行するか、独自の tagger.local.json を用意してください。",
            ),
            "zh-Hant": (
                "請用 {} 啟動 Bot。",
                "要更改語言，請執行 {}",
                "請照常用 {} 啟動 Bot。",
                "圖片標籤功能尚未啟用。請在主機執行 {} --tagger，或放入自備的 tagger.local.json。",
            ),
            "zh-Hans": (
                "请用 {} 启动 Bot。",
                "要更改语言，请运行 {}",
                "请照常用 {} 启动 Bot。",
                "图片标签功能尚未启用。请在主机执行 {} --tagger，或放入自备的 tagger.local.json。",
            ),
        }
        start = "uv run --locked --no-dev bot.py"
        keys = (
            "host_watch_start",
            "host_setup_hint",
            "host_setup_done",
            "tagger_disabled",
        )
        for value in (None, "other", "telechant"):
            with (
                patch.object(paths, "COMMAND", value),
                patch.object(state, "DATA", self.root),
            ):
                commands = {
                    "": start,
                    "setup": start + " --setup",
                    "install": "bot.py --install",
                }
                watch_command = start + " --watch"
                if value == "telechant":
                    commands = {
                        "": "telechant",
                        "setup": "telechant setup",
                        "install": "telechant install",
                    }
                    watch_command = "telechant watch"
                for language, expected in originals.items():
                    with self.subTest(value=value, language=language):
                        actual = [
                            translate(language, key, command=paths.command(action))
                            for key, action in zip(keys, ("", "setup", "", "install"))
                        ]
                        self.assertEqual(
                            actual,
                            [
                                template.format(commands[action])
                                for template, action in zip(
                                    expected, ("", "setup", "", "install")
                                )
                            ],
                        )
                        (self.root / "host-language.local.json").write_text(
                            '{"language": "%s"}' % language, encoding="utf-8"
                        )
                        self.assertEqual(
                            main.bot_busy(),
                            translate(language, "host_bot_busy", command=watch_command),
                        )
                (self.root / "host-language.local.json").unlink()
                with patch.dict(os.environ, {"LC_ALL": "ja"}):
                    self.assertEqual(
                        main.bot_busy(),
                        translate("ja", "host_bot_busy", command=watch_command),
                    )

    def test_aliases_and_unknown_arguments(self):
        with (
            patch.object(watch, "main") as view,
            patch.object(main, "setup_host") as setup,
            patch.object(sys, "dont_write_bytecode"),
        ):
            for args in (["watch"], ["--watch"], ["setup"], ["--setup"]):
                with patch.object(sys, "argv", ["bot.py", *args]):
                    runpy.run_path("bot.py", run_name="__main__")
            self.assertEqual(view.call_count, 2)
            self.assertEqual(setup.call_count, 2)
        for args in (["install", "--help"], ["--install", "--help"]):
            result = self.launch(*args, command="telechant")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("usage: telechant install", result.stdout)
        with (
            patch.object(setup_host, "HOME", self.root),
            patch.object(setup_host, "file_lock", return_value=nullcontext()),
            patch.object(
                setup_host, "setup", return_value=SimpleNamespace(failures={})
            ) as install,
        ):
            cli.cli(["install", "--tagger"])
            cli.cli(["--install", "--tagger"])
            self.assertEqual(install.call_count, 2)
            for args, kwargs in install.call_args_list:
                self.assertTrue(args[0].tagger)
                self.assertEqual(args[1:], (self.root,))
                self.assertEqual(kwargs, {})
            (self.root / "data").rmdir()
        for args in ([], ["setup"], ["install"], ["install", "--backend"], ["watch"]):
            secret = "123456:fixture-secret"
            result = self.launch(*args, secret)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(secret, result.stdout + result.stderr)
            self.assertEqual(list(self.root.iterdir()), [])

    def test_version_and_startup_notice(self):
        result = self.launch("--version", mode="no-settings")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "0.3.0 beta 1\n")
        result = self.launch("--version", version="release-fixture", mode="no-settings")
        self.assertEqual(result.stdout, "release-fixture\n")
        self.assertEqual(list(self.root.iterdir()), [])
        for language, label in (
            ("en", "test version"),
            ("ja", "テスト版"),
            ("zh-Hant", "測試版"),
            ("zh-Hans", "测试版"),
        ):
            number = "test-fixture"
            result = self.launch(
                "--version", version=number, language=language, mode="no-settings"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(label, result.stdout)
            with (
                patch.object(state, "DATA", self.root / "data"),
                patch.object(main, "TEST_VERSION", number),
                patch.object(main, "run_bot") as run,
                patch.dict(os.environ, {"LC_ALL": language}),
                redirect_stdout(io.StringIO()) as output,
            ):
                main.main()
            run.assert_called_once()
            self.assertEqual(output.getvalue(), result.stdout)

    def test_format_checked_before_other_settings(self):
        data = self.root / "data"
        data.mkdir()
        marker = data / "format.local"
        (self.root / ".env").write_text("# An unread fixture\n", encoding="utf-8")

        for contents in (
            None,
            b"1\n",
            b"2\n",
            b"0\n",
            b"-1\n",
            b"+1\n",
            b"1\n1\n",
            b"\xff",
        ):
            with self.subTest(contents=contents):
                if contents is not None:
                    marker.write_bytes(contents)
                if contents in (None, b"1\n"):
                    with (
                        patch.object(cli, "DATA", data),
                        patch.object(main, "main") as run,
                        patch.object(main, "setup_host") as setup,
                    ):
                        cli.cli([])
                        cli.cli(["setup"])
                    run.assert_called_once()
                    setup.assert_called_once()
                else:
                    for args in ([], ["setup"], ["install"]):
                        result = self.launch(*args, mode="no-settings")
                        self.assertEqual(result.returncode, 1)
                        self.assertEqual(
                            result.stderr.strip(),
                            translate("en", "host_data_format_update"),
                        )
                    self.assertEqual(
                        self.launch("watch", mode="watch").stdout, "watch\n"
                    )
                self.assertEqual(
                    set(data.iterdir()), {marker} if contents is not None else set()
                )
