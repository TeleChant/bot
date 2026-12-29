import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

import bot
from tests.bot_files import bot_files
import telegram_api
from tests.fake_telegram import FakeTransport
import comfy_launch
from tests.bot_env import without_environment


class LaunchTest(unittest.TestCase):
    def setUp(self):
        environment = without_environment()
        environment.start()
        self.addCleanup(environment.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "ComfyUI"
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.profile = self.root / "launch-profile.local.json"

    def executable(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def select(self, profile, system, machine, backend, **env):
        with patch.object(comfy_launch, "probe_backend", return_value=backend) as probe:
            plan = comfy_launch.select_launch(
                self.workspace,
                profile,
                ["--listen", "127.0.0.1"],
                "8188",
                system=system,
                machine=machine,
                env=env,
            )
        return plan, probe.call_args.args

    def test_five_host_choices_use_workspace_python_in_auto_and_fixed_mode(self):
        for system, machine, backend in (
            ("Darwin", "arm64", "mac"),
            ("Linux", "x86_64", "amd"),
            ("Linux", "x86_64", "nvidia"),
            ("Windows", "AMD64", "amd"),
            ("Windows", "AMD64", "nvidia"),
        ):
            with self.subTest(system=system, backend=backend):
                binary = "Scripts/python.exe" if system == "Windows" else "bin/python"
                expected = self.executable(self.workspace / ".venv" / binary)
                for profile in ("auto", backend):
                    plan, checked = self.select(
                        profile,
                        system,
                        machine,
                        backend,
                        VIRTUAL_ENV=str(self.root / "TeleChant" / ".venv"),
                        TELEGRAM_BOT_TOKEN="test-placeholder",
                    )
                    self.assertEqual(plan.python, expected)
                    self.assertEqual(plan.environment, self.workspace / ".venv")
                    self.assertEqual(
                        plan.args, ("--listen", "127.0.0.1", "--port", "8188")
                    )
                    self.assertEqual(checked[0], expected)
                    self.assertEqual(checked[-1]["VIRTUAL_ENV"], str(plan.environment))
                    self.assertNotIn("TELEGRAM_BOT_TOKEN", checked[-1])

    def test_legacy_active_environment_and_explicit_cpu_are_supported(self):
        root = self.root / "legacy"
        python = self.executable(root / "bin/python")
        with (
            patch.object(sys, "prefix", str(root)),
            patch.object(comfy_launch, "probe_backend", return_value=None) as probe,
        ):
            plan = comfy_launch.select_launch(
                self.workspace,
                "auto",
                ["--cpu"],
                "8188",
                system="Linux",
                env={"VIRTUAL_ENV": str(root)},
            )
        self.assertEqual(plan.python, python)
        self.assertEqual(plan.args, ("--cpu", "--port", "8188"))
        self.assertEqual(probe.call_args.args[0], python)
        with self.assertRaisesRegex(comfy_launch.LaunchError, "^launch_python$"):
            comfy_launch.interpreter(self.workspace, "Linux", {})

    def test_windows_flags_keep_backslashes_and_quoted_paths_as_single_arguments(self):
        windows = r'--extra-model-paths-config C:\models\paths.yaml "D:\Shared Models\paths.yaml" --output-directory "D:\Output Images\"'
        self.assertEqual(
            comfy_launch.parse_launch_args(windows, system="Windows"),
            [
                "--extra-model-paths-config",
                r"C:\models\paths.yaml",
                r"D:\Shared Models\paths.yaml",
                "--output-directory",
                "D:\\Output Images\\",
            ],
        )
        self.assertEqual(
            comfy_launch.parse_launch_args(
                r"--output-directory /tmp/test\ output", system="Linux"
            ),
            ["--output-directory", "/tmp/test output"],
        )

    def test_portable_windows_uses_bundled_python_with_vendor_specific_torch(self):
        embedded = self.executable(self.root / "python_embeded/python.exe")
        self.assertEqual(comfy_launch.workspace_path(self.root), self.workspace)
        self.executable(self.workspace / ".venv/Scripts/python.exe")
        for vendor in ("amd", "nvidia"):
            with self.subTest(vendor=vendor):
                plan, checked = self.select(vendor, "Windows", "AMD64", vendor)
                self.assertIsNone(plan.environment)
                self.assertEqual(checked[0], embedded)
                cwd, command = plan.direct_command()
                self.assertEqual(cwd, self.root)
                self.assertEqual(
                    command[:3], [str(embedded), "-s", str(self.workspace / "main.py")]
                )
                self.assertIn("--windows-standalone-build", command)
                self.assertIn("--disable-auto-launch", command)
        embedded.unlink()
        with self.assertRaisesRegex(
            comfy_launch.LaunchError, "^launch_portable_python$"
        ):
            self.select("auto", "Windows", "AMD64", "amd")

    def test_invalid_profile_missing_dependencies_and_unavailable_backend(self):
        self.executable(self.workspace / ".venv/bin/python")
        for profile, backend, error in (
            ("mac", "nvidia", "launch_profile_mismatch"),
            ("amd", "nvidia", "launch_profile_mismatch"),
            ("auto", None, "launch_backend"),
        ):
            with self.subTest(profile=profile, backend=backend):
                with self.assertRaisesRegex(comfy_launch.LaunchError, f"^{error}$"):
                    self.select(profile, "Linux", "x86_64", backend)
        with patch.object(
            subprocess, "run", side_effect=subprocess.CalledProcessError(1, [])
        ):
            with self.assertRaisesRegex(
                comfy_launch.LaunchError, "^launch_dependencies$"
            ):
                comfy_launch.select_launch(
                    self.workspace, "auto", [], "8188", system="Linux", env={}
                )

    def test_profile_persists_and_failed_replace_preserves_previous_choice(self):
        self.assertEqual(comfy_launch.load_profile(self.profile), "auto")
        comfy_launch.save_profile(self.profile, "nvidia")
        with patch.object(Path, "replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                comfy_launch.save_profile(self.profile, "auto")
        self.assertEqual(comfy_launch.load_profile(self.profile), "nvidia")
        self.assertEqual(set(self.root.iterdir()), {self.workspace, self.profile})
        comfy_launch.save_profile(self.profile, "auto")
        self.assertEqual(comfy_launch.load_profile(self.profile), "auto")
        self.profile.write_text(json.dumps({"command": "custom"}))
        with self.assertRaisesRegex(
            comfy_launch.LaunchError, "^launch_profile_invalid$"
        ):
            comfy_launch.load_profile(self.profile)

    def test_warm_server_skips_profile_validation_and_cold_server_waits_for_api(self):
        root = self.workspace / ".venv"
        plan = comfy_launch.LaunchPlan(
            self.workspace, root / "bin/python", root, False, ("--port", "8188")
        )
        with (
            patch.object(bot, "COMFY_PROFILE", self.profile),
            patch.object(bot, "select_launch", return_value=plan) as select,
            patch.object(bot, "comfy", return_value={"ok": True}) as cli,
            patch.object(bot, "comfy_queue", side_effect=[False, None, None, False]),
            patch.object(bot, "use_comfy_folders") as folders,
            patch.object(bot.time, "sleep") as sleep,
        ):
            bot.ensure_comfy()
            select.assert_not_called()
            folders.assert_called_once_with()
            bot.ensure_comfy()
            select.assert_called_once()
            sleep.assert_called_once_with(1)
            cli.assert_called_once_with(
                "--json",
                "launch",
                "--background",
                "--",
                "--port",
                "8188",
                timeout=300,
                environment=root,
            )

    def test_portable_process_waits_for_api_and_stops_owned_process(self):
        embedded = self.root / "python_embeded/python.exe"
        plan = comfy_launch.LaunchPlan(
            self.workspace, embedded, None, True, ("--windows-standalone-build",)
        )
        process = Mock(pid=11)
        process.poll.return_value = None
        process.create_time.return_value = 5.0
        process.children.return_value = []
        with (
            bot_files(self.root),
            patch.object(bot, "COMFY_STARTED", self.root / "comfy-process.local.json"),
            patch.object(bot, "COMFY_DIRECT_PROCESS", None),
            patch.object(bot, "COMFY_PROFILE", self.profile),
            patch.object(bot, "select_launch", return_value=plan),
            patch.object(bot, "comfy_queue", side_effect=[None, None, False, False]),
            patch.object(bot.time, "sleep") as sleep,
            patch.object(subprocess, "DETACHED_PROCESS", 8, create=True),
            patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True),
            patch.object(subprocess, "Popen", return_value=process) as popen,
            patch.object(bot.psutil, "Process", return_value=process),
            patch.object(bot.psutil, "wait_procs", return_value=([process], [])),
            patch.object(bot, "forget_background"),
            patch.object(bot, "answers_from", return_value=True),
            patch.object(bot, "answering_processes", side_effect=[[process], []]),
            patch.object(bot, "comfy") as cli,
        ):
            bot.ensure_comfy()
            sleep.assert_called_once_with(1)
            self.assertEqual(popen.call_args.args[0][0], str(embedded))
            self.assertEqual(popen.call_args.kwargs["cwd"], self.root)
            bot.stop_comfy()
            process.terminate.assert_called_once()
            cli.assert_not_called()

    def test_manual_up_retries_health_checks_and_reports_timeout_without_relaunching(
        self,
    ):
        root = self.workspace / ".venv"
        plan = comfy_launch.LaunchPlan(
            self.workspace, root / "bin/python", root, False, ()
        )
        healthy = {"queue_running": [], "queue_pending": []}
        for responses, times, message in (
            (
                [ConnectionRefusedError, TimeoutError, healthy, OSError],
                [0, 1],
                "launch_ready",
            ),
            ([ConnectionRefusedError, TimeoutError], [0, 21], "launch_timeout"),
        ):
            with self.subTest(message=message):
                group = Mock()
                with (
                    patch.object(bot, "COMFY_PROFILE", self.profile),
                    patch.object(bot, "select_launch", return_value=plan),
                    patch.object(bot, "comfy", return_value={"ok": True}) as cli,
                    patch.object(bot, "request_json", side_effect=responses),
                    patch.object(bot.time, "monotonic", side_effect=times),
                    patch.object(bot.time, "sleep"),
                ):
                    bot.Bot.boot(group)
                cli.assert_called_once()
                group.tr.assert_called_once_with(message)

    def test_manual_up_and_workflow_use_the_same_readiness_boundary(self):
        group = Mock()
        progress = Mock()
        with (
            patch.object(bot, "ensure_comfy") as start,
            patch.object(bot, "comfy_queue", return_value=None),
            patch.object(bot, "watch_history"),
            patch.object(bot, "post_comfy"),
            patch.object(bot, "comfy", return_value={"ok": True, "data": {}}),
        ):
            bot.Bot.boot(group)
            bot.run_workflow({}, progress)
            self.assertEqual(start.call_count, 2)
        with patch.object(
            bot, "ensure_comfy", side_effect=bot.ComfyError("launch_backend")
        ):
            group.reset_mock()
            bot.Bot.boot(group)
            group.tr.assert_called_once_with("launch_backend")

    def test_start_and_profile_callbacks_share_up_permissions_and_scope(self):
        api = "https://telegram.test"
        chat = -1000000000100
        rooms = self.root / "rooms.json"
        messages = {}
        bot_id = 99

        def network(url, fields, **kwargs):
            method = url.rsplit("/", 1)[-1]
            if method == "getChatMember":
                return {
                    "result": {
                        "status": (
                            "administrator" if fields["user_id"] == 1 else "member"
                        )
                    }
                }
            if method in ("sendMessage", "editMessageText"):
                fields = dict(fields)
                message = {
                    "chat": {"id": chat, "type": "supergroup", "is_forum": True},
                    "message_thread_id": 42,
                    "message_id": fields.get("message_id", 100 + len(messages)),
                    "from": {"id": bot_id, "is_bot": True},
                    **fields,
                }
                messages[message["message_id"]] = message
                return {"result": message}
            return {"result": True}

        with (
            patch.object(bot, "ROOMS_FILE", rooms),
            patch.object(bot, "COMFY_PROFILE", self.profile),
            patch.object(telegram_api, "_active_transport", FakeTransport(network)),
            patch.object(bot.platform, "system", return_value="Linux"),
            patch.object(bot.Bot, "handle_power") as power,
        ):
            group = bot.Bot(api, chat, None, None, SimpleQueue())
            group.initialized = True

            def dispatch(**update):
                bot.handle_update(update, {chat: group}, None, api, "TestBot", bot_id)

            for user in (1, 2):
                dispatch(
                    message={
                        "message_id": user,
                        "chat": {"id": chat, "type": "supergroup", "is_forum": True},
                        "message_thread_id": 42,
                        "text": "/start",
                        "from": {"id": user},
                    }
                )
            self.assertNotIn("reply_markup", messages[101])

            def click(data, user, panel=None):
                dispatch(
                    callback_query={
                        "id": "click",
                        "from": {"id": user},
                        "message": panel or messages[100],
                        "data": data,
                    }
                )

            click(f"launch:{chat:x}:menu", 2)
            self.assertFalse(self.profile.exists())
            click(f"launch:{chat:x}:menu", 1)
            keyboard = messages[100]["reply_markup"]["inline_keyboard"]
            self.assertEqual(
                {entry["callback_data"] for row in keyboard for entry in row},
                {
                    f"launch:{chat:x}:auto",
                    f"launch:{chat:x}:amd",
                    f"launch:{chat:x}:nvidia",
                    "power:on",
                },
            )
            spoof = {
                **messages[100],
                "reply_markup": {
                    "inline_keyboard": [
                        [{"callback_data": f"launch:{chat:x}:arbitrary"}]
                    ]
                },
            }
            click(f"launch:{chat:x}:arbitrary", 1, spoof)
            click(f"launch:{chat:x}:nvidia", 2)
            self.assertFalse(self.profile.exists())
            click(f"launch:{chat:x}:nvidia", 1)
            self.assertEqual(comfy_launch.load_profile(self.profile), "nvidia")
            click("power:on", 2)
            power.assert_not_called()
            click("power:on", 1)
            power.assert_called_once_with("on")
            click(f"launch:{chat:x}:auto", 1)
            self.assertEqual(comfy_launch.load_profile(self.profile), "auto")
