import os
import platform
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

import psutil

from tests.bot_env import without_environment
from tests.bot_files import bot_files
from tests.fake_telegram import FakeTransport
from app.chat import updates
from app.chat.bot import Bot
from app.chat.panels import STATUS
from app.comfy import comfy_launch, state
from app.comfy.idle import IdleTimer
from app.comfy import process as comfy_process
from app.messaging import telegram_api
from app.setup.owner import OwnerRegistration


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
            patch.object(
                state, "COMFY_STARTED", self.root / "comfy-process.local.json"
            ),
            patch.object(state, "COMFY_DIRECT_PROCESS", None),
            patch.object(state, "COMFY_PROFILE", self.profile),
            patch.object(comfy_process, "select_launch", return_value=plan),
            patch.object(
                comfy_process, "comfy_queue", side_effect=[None, None, False, False]
            ),
            patch.object(time, "sleep") as sleep,
            patch.object(subprocess, "DETACHED_PROCESS", 8, create=True),
            patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True),
            patch.object(subprocess, "Popen", return_value=process) as popen,
            patch.object(psutil, "Process", return_value=process),
            patch.object(psutil, "wait_procs", return_value=([process], [])),
            patch.object(comfy_process, "forget_background"),
            patch.object(comfy_process, "answers_from", return_value=True),
            patch.object(
                comfy_process, "answering_processes", side_effect=[[process], []]
            ),
            patch.object(comfy_process, "comfy") as cli,
        ):
            comfy_process.ensure_comfy()
            sleep.assert_called_once_with(1)
            self.assertEqual(popen.call_args.args[0][0], str(embedded))
            self.assertEqual(popen.call_args.kwargs["cwd"], self.root)
            comfy_process.stop_comfy()
            process.terminate.assert_called_once()
            cli.assert_not_called()

    def test_direct_windows_launch_logs_unicode_paths(self):
        workspace = self.root / "中文-日本語"
        workspace.mkdir()
        script = workspace / "main.py"
        script.write_text("print(__file__)\n", encoding="utf-8")
        popen = subprocess.Popen

        def narrow_system(command, **options):
            if requested is not None:
                self.assertEqual(options["env"].get("PYTHONIOENCODING"), requested)
            options["env"].setdefault("PYTHONIOENCODING", "cp1252")
            if os.name != "nt":
                options.pop("creationflags")
            return popen(command, **options)

        def finish(process):
            try:
                code = process.wait(timeout=10)
                self.assertEqual(code, 0, log.read_bytes())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

        log = self.root / "comfyui-launch.log"
        for portable, requested in ((True, None), (False, "utf-8:replace")):
            log.unlink(missing_ok=True)
            plan = comfy_launch.LaunchPlan(
                workspace, Path(sys.executable), None, portable, ()
            )
            with (
                self.subTest(portable=portable, requested=requested),
                bot_files(self.root),
                patch.object(comfy_launch.platform, "system", return_value="Windows"),
                patch.dict(os.environ),
                patch.object(state, "COMFY_DIR", workspace),
                patch.object(state, "COMFY_PROFILE", self.profile),
                patch.object(state, "COMFY_DIRECT_PROCESS", None),
                patch.object(subprocess, "DETACHED_PROCESS", 8, create=True),
                patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True),
                patch.object(subprocess, "Popen", side_effect=narrow_system),
                patch.object(comfy_process, "select_launch", return_value=plan),
                patch.object(comfy_process, "active_process_record", return_value=None),
                patch.object(comfy_process, "comfy_settings"),
                patch.object(comfy_process, "comfy_queue", return_value=None),
                patch.object(comfy_process, "remember_process"),
                patch.object(comfy_process, "wait_for_comfy", side_effect=finish),
            ):
                if requested:
                    os.environ["PYTHONIOENCODING"] = requested
                else:
                    os.environ.pop("PYTHONIOENCODING", None)
                comfy_process.ensure_comfy()
                self.assertEqual(os.environ.get("PYTHONIOENCODING"), requested)
                self.assertIn(str(script), log.read_text(encoding="utf-8"))

    def test_launch_gpu_entry_is_only_available_on_local_windows_and_linux(self):
        for system, external in (
            ("Darwin", False),
            ("Windows", True),
            ("Linux", True),
            ("Windows", False),
            ("Linux", False),
        ):
            with (
                self.subTest(system=system, external=external),
                patch.object(platform, "system", return_value=system),
                patch.object(state, "EXTERNAL_COMFY", external),
                patch.object(state, "ROOMS_FILE", self.root / "rooms.json"),
                patch.object(state, "COMFY_PROFILE", self.profile),
            ):
                group = Bot("api", -10, None, None, SimpleQueue())
                _, keyboard = group.launch_view()
                self.assertEqual(
                    any(
                        entry["callback_data"].startswith("launch-gpu:")
                        for row in keyboard
                        for entry in row
                    ),
                    system in {"Windows", "Linux"} and not external,
                )

    def test_started_profile_requires_group_admin_and_power_requires_bot_owner(self):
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
            patch.object(state, "ROOMS_FILE", rooms),
            patch.object(state, "COMFY_PROFILE", self.profile),
            patch.object(telegram_api, "_active_transport", FakeTransport(network)),
            patch.object(platform, "system", return_value="Linux"),
            patch.object(Bot, "handle_power") as power,
        ):
            group = Bot(api, chat, None, None, SimpleQueue(), is_owner=lambda u: u == 2)
            group.initialized = True

            def dispatch(**update):
                updates.handle_update(
                    update, {chat: group}, None, api, "TestBot", bot_id
                )

            for user in (2, 1):
                dispatch(
                    message={
                        "message_id": user,
                        "chat": {"id": chat, "type": "supergroup", "is_forum": True},
                        "message_thread_id": 42,
                        "text": "/start",
                        "from": {"id": user},
                    }
                )
            self.assertNotIn("reply_markup", messages[100])

            def click(data, user, panel=None):
                dispatch(
                    callback_query={
                        "id": "click",
                        "from": {"id": user},
                        "message": panel or messages[101],
                        "data": data,
                    }
                )

            click(f"started:launch:{chat:x}:menu", 2)
            self.assertFalse(self.profile.exists())
            click(f"started:launch:{chat:x}:menu", 1)
            keyboard = messages[101]["reply_markup"]["inline_keyboard"]
            self.assertEqual(
                {entry["callback_data"] for row in keyboard for entry in row},
                {
                    f"started:launch:{chat:x}:auto",
                    f"started:launch:{chat:x}:amd",
                    f"started:launch:{chat:x}:nvidia",
                    f"launch-gpu:{chat:x}:open",
                    "started:power:on",
                },
            )
            spoof = {
                **messages[101],
                "reply_markup": {
                    "inline_keyboard": [
                        [{"callback_data": f"started:launch:{chat:x}:arbitrary"}]
                    ]
                },
            }
            click(f"started:launch:{chat:x}:arbitrary", 1, spoof)
            click(f"started:launch:{chat:x}:nvidia", 2)
            self.assertFalse(self.profile.exists())
            click(f"started:launch:{chat:x}:nvidia", 1)
            self.assertEqual(comfy_launch.load_profile(self.profile), "nvidia")
            click("started:power:on", 1)
            power.assert_not_called()
            click("started:power:on", 2)
            power.assert_called_once_with("on")
            click(f"started:launch:{chat:x}:auto", 1)
            self.assertEqual(comfy_launch.load_profile(self.profile), "auto")

    def test_manual_power_callbacks_require_a_registered_owner(self):
        api = "https://telegram.test"
        chat, thread, owner = -1000000000100, 42, 1
        owner_file = self.root / "owner.local.json"
        roles = {owner: "member", 2: "administrator", 3: "creator", 4: "member"}
        answers = []

        def network(url, fields, **kwargs):
            method = url.rsplit("/", 1)[-1]
            if method == "getChatMember":
                return {"result": {"status": roles[fields["user_id"]]}}
            self.assertEqual(method, "answerCallbackQuery")
            self.assertFalse(group.status_lock._is_owned())
            answers.append(fields)
            return {"result": True}

        denials = {
            "en": "Only the Bot owner can start or stop ComfyUI.",
            "zh-Hant": "只有 Bot 主人可以啟動或停止 ComfyUI。",
            "zh-Hans": "只有 Bot 主人可以启动或停止 ComfyUI。",
            "ja": "ComfyUI を起動・停止できるのは Bot のオーナーだけです。",
        }
        with (
            patch.object(state, "ROOMS_FILE", self.root / "rooms.json"),
            patch.object(state, "COMFY_PROFILE", self.profile),
            patch.object(telegram_api, "_active_transport", FakeTransport(network)),
            patch("app.chat.bot.panels.comfy_queue", return_value=None),
            patch.object(Bot, "handle_power") as power,
        ):
            absent = OwnerRegistration(api, telegram_api.request, owner_file)
            owner_file.write_text('{"owner_id": 1}', encoding="utf-8")
            registered = OwnerRegistration(api, telegram_api.request, owner_file)
            group = Bot(
                api,
                chat,
                IdleTimer(10),
                None,
                SimpleQueue(),
                is_owner=registered.is_owner,
            )
            group.initialized = True
            group.rooms[STATUS] = {"thread": thread, "panel": 100}
            group.panel_messages[(thread, "status")] = (100,)
            group.panel_messages[(thread, "started")] = (102,)
            _, status = group.status_view()
            _, launch = group.launch_view()
            _, started = group.launch_view(prefix="started:")

            def press(message_id, keyboard, data, actor, expected=None, notice=None):
                answers.clear()
                power.reset_mock()
                updates.handle_update(
                    {
                        "callback_query": {
                            "id": "press",
                            "data": data,
                            **actor,
                            "message": {
                                "chat": {
                                    "id": chat,
                                    "type": "supergroup",
                                    "is_forum": True,
                                },
                                "message_thread_id": thread,
                                "message_id": message_id,
                                "from": {"id": owner},
                                "reply_markup": {"inline_keyboard": keyboard},
                            },
                        }
                    },
                    {chat: group},
                    None,
                    api,
                    "TestBot",
                    99,
                )
                answer = {"callback_query_id": "press"}
                if notice is not None:
                    answer["text"] = notice
                self.assertEqual(answers, [answer])
                if expected is None:
                    power.assert_not_called()
                else:
                    power.assert_called_once_with(expected)

            owner_actor = {"from": {"id": owner}}
            invalid_actors = (
                {},
                {"from": None},
                {"from": "invalid"},
                {"from": {}},
                {"from": {"id": True}},
                {"from": {"id": 1.0}},
                {"from": {"id": "1"}},
                {"from": {"id": owner, "is_bot": True}},
            )
            for message_id, keyboard, actions in (
                (100, status, ("power:on", "power:off")),
                (104, status, ("power:on", "power:off")),
                (101, launch, ("power:on",)),
                (102, started, ("started:power:on",)),
            ):
                if message_id == 104:
                    group.panel_messages.pop((thread, "status"))
                    group.rooms[STATUS]["panel"] = message_id
                for data in actions:
                    with self.subTest(data=data, message_id=message_id):
                        group.is_owner = registered.is_owner
                        press(
                            message_id,
                            keyboard,
                            data,
                            owner_actor,
                            data.rsplit(":", 1)[-1],
                        )
                        for actor in (
                            *(
                                {"from": {"id": user}}
                                for user in roles
                                if user != owner
                            ),
                            *invalid_actors,
                        ):
                            with self.subTest(actor=actor):
                                press(
                                    message_id,
                                    keyboard,
                                    data,
                                    actor,
                                    notice=denials[group.language],
                                )
                        group.is_owner = absent.is_owner
                        for language, denial in denials.items():
                            group.language = language
                            press(
                                message_id, keyboard, data, owner_actor, notice=denial
                            )

            press(104, status, "power:refresh", {"from": {"id": 4}}, "refresh")
            group.is_owner = registered.is_owner
            for message_id, keyboard, data in (
                (103, status, "power:on"),
                (103, started, "started:power:on"),
                (100, status, "started:power:on"),
            ):
                press(message_id, keyboard, data, owner_actor)
            group.topic_sessions.sessions[thread] = Mock(source_image=None)
            press(104, status, "power:on", owner_actor)
