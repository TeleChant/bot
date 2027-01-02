"""Restarting ComfyUI, so that it loads the image tagger."""

import json
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from tests.test_setup_choice import ChoiceCase, Later
from tests.test_telegram_setup import INSTALLED, plan
from app.chat import updates
from app.comfy import api as comfy_api
from app.comfy import process as comfy_process
from app.comfy import state
from app.comfy.comfy_launch import LaunchError, LaunchPlan, launch_fingerprint
from app.setup.telegram_setup import restarts

READY = plan(upscaler=INSTALLED, tagger=INSTALLED)
TAGGER_ONLY = plan(upscaler=INSTALLED)


class World:
    """A host with one ComfyUI. It records on whose behalf something stopped it."""

    def __init__(self, test):
        self.test = test
        self.state = "idle"
        self.owned = True
        self.loaded = False
        self.launch_error = None
        self.changed = False
        self.stop_error = self.start_error = None
        self.loads = True
        self.stops = []
        self.starts = 0
        self.slow = lambda step: None  # What happens during a slow step.

    def tagger_loaded(self):
        return self.loaded if self.state in ("idle", "busy") else None

    def ownership_record(self):
        if self.owned and self.state != "off":
            return {"pid": 12, "settings": "saved"}
        return None

    def select_launch(self, *args, **kwargs):
        self.slow("probe")
        if self.launch_error:
            raise LaunchError(self.launch_error)

    def restart_target(self):
        if saved := self.ownership_record():
            return saved, (), (((saved["pid"], 1.0),), ())
        return None

    def stop_owned(self, saved, targets, *, require_listener):
        self.test.assertEqual(self.state, "idle")
        self.test.assertEqual(saved, self.ownership_record())
        self.test.assertTrue(self.owned)
        self.stops.append("own")
        if self.stop_error:
            raise comfy_api.ComfyError(self.stop_error)
        self.state = "off"
        return True

    def ensure_comfy(self, plan=None):
        self.slow("start")
        self.starts += 1
        if self.start_error:
            raise comfy_api.ComfyError(self.start_error)
        self.state, self.owned, self.loaded = "idle", True, self.loads


class RestartCase(ChoiceCase):
    def setUp(self):
        super().setUp()
        self.world = World(self)
        self.renderer = Later()
        self.route.idle = self.idle = Mock()
        self.route.submit_restart = lambda work: self.renderer.submit(
            lambda: work(comfy_process.restart_comfy)
        )
        self.route.tagger_waits = lambda: self.world.tagger_loaded() is False
        self.route.restart_blocker = comfy_process.restart_blocker
        for patcher in (
            patch.object(comfy_process, "engine_state", lambda: self.world.state),
            patch.object(comfy_process, "tagger_loaded", self.world.tagger_loaded),
            patch.object(comfy_process, "select_launch", self.world.select_launch),
            patch.object(comfy_process, "own_comfy", self.world.ownership_record),
            patch.object(
                comfy_process, "owned_restart_target", self.world.restart_target
            ),
            patch.object(comfy_process, "can_listen_again", return_value=True),
            patch.object(
                comfy_process,
                "restart_settings_match",
                side_effect=lambda saved, **kwargs: not self.world.changed,
            ),
            patch.object(comfy_process, "owned_stop_targets", return_value=[Mock()]),
            patch.object(comfy_process, "stop_comfy_processes", self.world.stop_owned),
            patch.object(comfy_process, "ensure_comfy", self.world.ensure_comfy),
            patch.object(time, "sleep", lambda seconds: None),
            patch.object(restarts, "file_lock", lambda *a, **k: nullcontext()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fresh(self):
        """Forget the last case of a test."""
        self.calls.clear()
        self.route.panels.clear()
        self.route.offers.clear()
        self.route.restarting.clear()
        self.route.restart = None
        self.route.restart_due = 0
        self.renderer.jobs = []
        self.world.__init__(self)

    def turn(self):
        """The Bot's own images are done, so the next job of the queue runs."""
        self.route.tick()
        self.renderer.finish()
        self.route.tick()

    def install(self, chat=-101):
        """Install the image tagger, and return the message with the result."""
        self.activate_group(chat)
        self.ready = False
        self.plan, self.ready_plan = TAGGER_ONLY, READY
        with patch.object(updates, "comfy_configured", return_value=True):
            self.start(chat=chat)
        self.route.job[2].result(timeout=3)
        self.route.tick()
        number, shown = self.only(self.shown(chat))
        self.press(number, self.button(shown, "s2"), chat=chat)
        self.press(number, self.button(self.shown(chat)[number], "i"), chat=chat)
        self.finish()
        return self.panel(chat)

    def offer_again(self):
        """The owner sends /start and presses the button."""
        self.check(READY)
        self.assert_offers()
        number, shown = self.panel()
        self.press(number, self.button(shown, "b"))
        self.assert_waits()

    def panel(self, chat=-101):
        return self.only(self.shown(chat))

    def text(self, chat=-101):
        return self.panel(chat)[1]["text"]

    def later(self, seconds=5):
        self.clock += seconds
        self.route.tick()

    def assert_waits(self, chat=-101):
        _, shown = self.panel(chat)
        self.assertRegex(shown["text"], "restarts by itself|web page")
        self.assertIsNotNone(self.button(shown, "c"))
        self.assertIsNone(self.button(shown, "b"))

    def assert_offers(self, chat=-101):
        _, shown = self.panel(chat)
        self.assertIsNotNone(self.button(shown, "b"), shown)
        self.assertIsNone(self.button(shown, "c"))
        self.assertFalse(self.route.restarting)

    def assert_steps(self, chat=-101):
        """The user restarts it, and the Bot leaves it alone."""
        _, shown = self.panel(chat)
        self.assertIn("press Start", shown["text"])
        self.assertEqual(self.buttons(shown), [])
        self.assertNotIn((chat, "options"), self.route.restarting)
        for offer in self.route.offers.values():
            self.assertNotEqual(offer.start.group.chat_id, chat)

    def assert_ready(self, chat=-101):
        _, shown = self.panel(chat)
        self.assertIn("ready to use", shown["text"])
        self.assertEqual(self.buttons(shown), [])


class RestartTest(RestartCase):
    def test_the_bots_own_comfyui_restarts_after_its_images(self):
        self.install()
        self.assert_waits()
        for _ in range(3):
            self.later()  # Images are still in the queue.
        self.assertEqual((self.world.stops, len(self.renderer.jobs)), ([], 1))
        self.turn()
        self.assertEqual((self.world.stops, self.world.starts), (["own"], 1))
        self.assert_ready()
        self.assertIn("/settings", self.text())
        self.later()
        self.assertEqual(self.renderer.jobs, [])

    def test_jobs_from_the_web_page_are_never_interrupted(self):
        self.install()
        self.world.state = "busy"
        self.turn()
        self.assertIn("web page", self.text())
        edits = len(self.methods("editMessageText"))
        for _ in range(4):
            # Between two looks, nothing holds up the images of the Bot.
            self.assertEqual(self.renderer.jobs, [])
            self.later()
            self.turn()
        self.assertEqual(len(self.methods("editMessageText")), edits)
        self.assertEqual(self.world.stops, [])
        self.world.state = "idle"
        self.later()
        self.turn()
        self.assertEqual(self.world.stops, ["own"])
        self.assert_ready()

    def test_a_comfyui_of_the_user_is_left_alone(self):
        self.world.owned = False
        self.install()
        self.assert_steps()
        for _ in range(3):
            self.later(3600)
        self.assertEqual((self.renderer.jobs, self.world.stops), ([], []))

    def test_a_comfyui_that_changed_hands_is_not_stopped(self):
        for slow in (False, True):  # Before the checks, or during them.
            with self.subTest(slow=slow):
                self.fresh()
                self.install()
                self.world.launch_error = None if slow else "launch_backend"
                if slow:
                    self.world.slow = lambda step: setattr(self.world, "owned", False)
                else:
                    self.world.owned = False
                self.turn()
                self.assertEqual(self.world.stops, [])
                self.assert_steps()

    def test_each_failure_is_named_and_never_repeats_by_itself(self):
        cases = {
            "stop_error": ("stop_failed", "failed to stop", 0),
            "start_error": ("boot_failed", "failed to start", 1),
            "loads": (False, "still did not load", 1),
        }
        for name, (value, text, starts) in cases.items():
            with self.subTest(name):
                self.fresh()
                setattr(self.world, name, value)
                self.install()
                self.turn()
                self.assertIn(text, self.text())
                self.assertEqual(self.buttons(self.panel()[1]), [])
                self.assertEqual(self.world.starts, starts)
                self.later(60)
                self.assertEqual(self.renderer.jobs, [])
                if self.world.state == "off":  # The next image starts it.
                    continue
                setattr(self.world, name, World(self).__dict__[name])
                self.offer_again()
                self.turn()
                self.assert_ready()
                self.assertEqual(self.world.starts, starts + 1)

    def test_only_the_owner_can_use_the_buttons(self):
        number, shown = self.only(self.check(READY))
        for user in (8, 9, 1087968824):
            self.press(number, self.button(shown, "b"), user=user)
        self.assertFalse(self.route.restarting)
        self.assertEqual(self.panel(), (number, shown))
        self.press(number, self.button(shown, "b"))
        number, shown = self.panel()
        for user in (8, 9):
            self.press(number, self.button(shown, "c"), user=user)
            with patch.object(updates, "comfy_configured", return_value=True):
                self.start(user=user)
        self.assertEqual(self.panel(), (number, shown))
        self.assertTrue(self.route.restarting)

    def test_a_forged_button_does_nothing(self):
        for changed in (False, True):
            self.fresh()
            self.world.changed = changed
            found = plan(tagger=INSTALLED) if changed else plan()
            number, shown = self.only(self.check(found))
            data = self.button(shown, "s1")["callback_data"].rsplit(":", 1)[0]
            for action in ("b", "c"):
                answer = self.press(number, {"callback_data": f"{data}:{action}"})
                self.assertIn("expired", answer)
        self.assertFalse(self.route.restarting)

    def test_the_rights_are_checked_again_before_the_restart(self):
        self.install()
        group = self.groups[-101]
        with patch.object(group, "admin_status", return_value=None):
            self.turn()  # Telegram does not answer, so it tries again later.
        self.assertEqual(self.world.stops, [])
        self.assert_waits()
        self.admins.discard((-101, 7))
        self.later()
        self.turn()
        self.assertEqual((self.world.stops, self.route.restarting), ([], {}))
        self.assertIn("Only the Bot owner", self.text())


class EngineTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.record = Path(directory.name) / "process.json"
        for patcher in (
            patch.object(state, "COMFY_STARTED", self.record),
            patch.object(state, "COMFY_PROCESS", None),
            patch.object(state, "COMFY_DIRECT_PROCESS", None),
            patch.object(time, "sleep", lambda seconds: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_only_the_recorded_process_belongs_to_the_bot(self):
        cases = {
            "the same": (5.0, True, True),
            "another process answers": (5.0, False, False),
            "its ID was used again": (6.0, True, False),
            "it ended": (None, True, False),
        }
        with patch.object(comfy_process, "process_started", return_value=5.0):
            comfy_process.remember_process(11, "same")
        for name, (started, answers, expected) in cases.items():
            with (
                self.subTest(name),
                patch.object(comfy_process, "process_started", return_value=started),
                patch.object(comfy_process, "answers_from", return_value=answers),
                patch.object(comfy_process, "comfy") as cli,
            ):
                saved = comfy_process.own_comfy()
                self.assertEqual(saved and saved["pid"], 11 if expected else None)
                cli.assert_not_called()
        state.COMFY_PROCESS = None
        for text in ("", "[]", "{}", '{"pid": 11}', '{"pid": 11, "started": null}'):
            self.record.write_text(text)
            with (
                self.subTest(text=text),
                patch.object(comfy_process, "process_started", return_value=None),
                patch.object(comfy_process, "comfy") as cli,
            ):
                self.assertFalse(comfy_process.own_comfy())
                cli.assert_not_called()
        self.record.unlink()
        self.assertFalse(comfy_process.own_comfy())

    def test_manager_restart_rechecks_effective_flags_ownership_and_idle(self):
        root = self.record.parent.resolve()
        main = root / "main.py"
        main.touch()
        python = root / "venv" / "python"
        port = "49271"
        args = (
            "--listen",
            "127.0.0.1",
            "--cpu",
            "--disable-all-custom-nodes",
            "--port",
            port,
        )
        launch = LaunchPlan(root, python, python.parent, False, args)
        other = root / "other"
        other.mkdir()
        other_main = other / "main.py"
        other_main.touch()
        enable = ("--enable-manager",)
        headless = (*enable, "--disable-manager-ui")
        legacy_gui = (*enable, "--enable-manager-legacy-ui")

        with (
            patch.multiple(
                state, COMFY_PORT=port, COMFY_DIR=root, COMFY_ARGS=list(args)
            ),
            patch.object(comfy_process, "plan_launch", return_value=launch),
            patch.object(comfy_process, "select_launch", return_value=launch),
            patch.object(comfy_process, "load_profile", return_value="auto") as profile,
            patch.object(comfy_process, "comfy") as cli,
            patch.object(comfy_process, "active_process_record") as active,
            patch.object(comfy_process, "answering_processes") as targets,
            patch.object(
                comfy_process, "can_listen_again", return_value=True
            ) as address,
            patch.object(comfy_process, "engine_state") as engine,
            patch.object(comfy_process, "tagger_loaded") as tagger,
            patch.object(
                comfy_process, "stop_comfy_processes", return_value=True
            ) as stop,
            patch.object(comfy_process, "ensure_comfy") as start,
        ):
            cases = (
                ("enable-gui", "venv-package", [None, None, True], enable),
                ("enable-gui", "venv-package", ["enable-gui", None, True], enable),
                ("disable-gui", "venv-package", ["disable-gui", None, True], headless),
                (
                    "enable-legacy-gui",
                    "venv-package",
                    ["enable-legacy-gui", None, True],
                    legacy_gui,
                ),
                ("disable", "venv-package", ["disable", None, True], ()),
            )

            cases += (
                ("enable-gui", "venv-package", ("enable-gui", "venv-package"), enable),
                (
                    "disable-gui",
                    "venv-package",
                    ("disable-gui", "venv-package"),
                    headless,
                ),
                (
                    "enable-legacy-gui",
                    "venv-package",
                    ("enable-legacy-gui", "venv-package"),
                    legacy_gui,
                ),
                ("not-installed", "none", ("not-installed", "none"), ()),
                ("disable", "none", ("disable", "none"), ()),
                ("legacy", "legacy-clone", ("legacy", "legacy-clone"), ()),
            )

            def set_case(mode, detected, previous, manager_flags):
                cli.return_value = {
                    "ok": True,
                    "data": {
                        "workspace": {
                            "path": str(root),
                            "manager_mode": mode,
                            "manager_detected": detected,
                        }
                    },
                }
                active.return_value = {
                    "pid": 12,
                    "started": 5.0,
                    "port": port,
                    "settings": launch_fingerprint(launch, "auto", previous),
                }
                targets.return_value = [
                    Mock(
                        pid=11,
                        **{
                            "create_time.return_value": 4.0,
                            "cmdline.return_value": [
                                str(python),
                                str(main),
                                *args,
                                *(manager_flags * 2),
                            ],
                            "is_running.return_value": True,
                        },
                    ),
                    Mock(
                        pid=12,
                        **{
                            "create_time.return_value": 5.0,
                            "is_running.return_value": True,
                        },
                    ),
                ]
                profile.return_value = "auto"
                address.return_value = True
                stop.reset_mock()
                start.reset_mock()
                engine.side_effect = ["idle", "idle", "idle", "off"]
                tagger.side_effect = [False, False, False, True]

            for case in cases:
                with self.subTest(mode=case[0], detected=case[1], previous=case[2]):
                    set_case(*case)
                    self.assertEqual(
                        comfy_process.restart_comfy(lambda: True, lambda: True), "ready"
                    )
                    stop.assert_called_once_with(
                        active.return_value,
                        targets.return_value,
                        require_listener=True,
                    )
                    start.assert_called_once_with()

            def actual_args():
                return targets.return_value[0].cmdline.return_value

            for label, alter, expected in (
                (
                    "changed mode",
                    lambda: cli.return_value["data"]["workspace"].update(
                        manager_mode="enable-legacy-gui"
                    ),
                    "changed",
                ),
                (
                    "unknown mode",
                    lambda: cli.return_value["data"]["workspace"].update(
                        manager_mode="future"
                    ),
                    "changed",
                ),
                (
                    "changed detection",
                    lambda: cli.return_value["data"]["workspace"].update(
                        manager_detected="none"
                    ),
                    "changed",
                ),
                (
                    "changed profile",
                    lambda: setattr(profile, "return_value", "nvidia"),
                    "changed",
                ),
                (
                    "wrong owner PID",
                    lambda: setattr(targets.return_value[-1], "pid", 13),
                    "external",
                ),
                (
                    "reused owner PID",
                    lambda: setattr(
                        targets.return_value[-1].create_time, "return_value", 6.0
                    ),
                    "external",
                ),
                (
                    "wrong listener workspace",
                    lambda: actual_args().__setitem__(1, str(other_main)),
                    "changed",
                ),
                (
                    "appended option",
                    lambda: actual_args().append("--enable-manager-legacy-ui"),
                    "changed",
                ),
                ("one group missing", lambda: actual_args().pop(), "changed"),
                (
                    "other listener",
                    lambda: setattr(targets, "return_value", []),
                    "external",
                ),
                (
                    "address conflict",
                    lambda: setattr(address, "return_value", False),
                    "address",
                ),
                (
                    "busy initially",
                    lambda: setattr(engine, "side_effect", ["busy"]),
                    "busy",
                ),
                (
                    "busy before stop",
                    lambda: setattr(engine, "side_effect", ["idle", "busy"]),
                    "busy",
                ),
            ):
                for signature in (
                    ["disable-gui", None, True],
                    ("disable-gui", "venv-package"),
                ):
                    with self.subTest(label=label, signature=signature):
                        set_case("disable-gui", "venv-package", signature, headless)
                        alter()
                        self.assertEqual(
                            comfy_process.restart_comfy(lambda: True, lambda: True),
                            expected,
                        )
                        stop.assert_not_called()
                        start.assert_not_called()

            for manager in (
                ("unknown", "unknown"),
                ("future", "venv-package"),
                ("enable-gui", "none"),
                ("not-installed", "legacy-clone"),
            ):
                with self.subTest(manager=manager):
                    set_case(*manager, manager, ())
                    self.assertEqual(
                        comfy_process.restart_comfy(lambda: True, lambda: True),
                        "changed",
                    )
                    stop.assert_not_called()
                    start.assert_not_called()

    def test_removed_manager_clone_cannot_be_ruled_out_by_none_and_unchanged_argv(self):
        root = self.record.parent.resolve()
        port = "49271"
        with (
            patch.object(state, "COMFY_PORT", port),
            patch.object(
                comfy_process,
                "public_manager_state",
                return_value=("not-installed", "none"),
            ),
            patch.object(comfy_process, "load_profile", return_value="auto"),
            patch.object(comfy_process, "answering_processes") as targets,
        ):
            for restriction in (
                (),
                ("--disable-all-custom-nodes", "--whitelist-custom-n", "Manager"),
            ):
                with self.subTest(restriction=restriction):
                    args = ("--cpu", *restriction, "--port", port)
                    launch = LaunchPlan(
                        root, root / "venv/python", root / "venv", False, args
                    )
                    saved = {
                        "pid": 12,
                        "started": 5.0,
                        "port": port,
                        "settings": launch_fingerprint(
                            launch, "auto", [None, None, False]
                        ),
                    }
                    with patch.object(
                        comfy_process, "plan_launch", return_value=launch
                    ):
                        self.assertFalse(comfy_process.restart_settings_match(saved))
                    targets.assert_not_called()

    def test_automatic_restart_keeps_initial_owner_and_listener_until_signal(self):
        root = self.record.parent.resolve()
        port = "49271"
        saved = {"pid": 12, "started": 5.0, "port": port, "settings": "known"}
        owner = Mock(pid=12, **{"create_time.return_value": 5.0})
        child = Mock(
            pid=11,
            **{
                "create_time.return_value": 4.0,
                "cmdline.return_value": ["python", "main.py"],
            },
        )
        other_owner = Mock(pid=22, **{"create_time.return_value": 7.0})
        other_child = Mock(
            pid=21,
            **{
                "create_time.return_value": 6.0,
                "cmdline.return_value": ["python", "main.py"],
            },
        )
        reused_child = Mock(
            pid=11,
            **{
                "create_time.return_value": 6.0,
                "cmdline.return_value": ["python", "main.py"],
            },
        )

        with (
            patch.multiple(state, COMFY_PORT=port, COMFY_DIR=root),
            patch.object(comfy_process, "active_process_record") as record,
            patch.object(comfy_process, "answering_processes") as chain,
            patch.object(comfy_process, "restart_settings_match", return_value=True),
            patch.object(comfy_process, "can_listen_again", return_value=True),
            patch.object(comfy_process, "select_launch"),
            patch.object(comfy_process, "load_profile", return_value="auto"),
            patch.object(comfy_process, "engine_state", return_value="idle") as engine,
            patch.object(comfy_process, "tagger_loaded", return_value=False) as tagger,
            patch.object(comfy_process, "ensure_comfy") as launch,
        ):

            def swap_owner():
                record.return_value = saved | {"pid": 22, "started": 7.0}
                chain.return_value = [other_child, other_owner]

            def swap_child():
                chain.return_value = [reused_child, owner]

            def change_flags():
                child.cmdline.return_value.append("--cpu")

            def start_work():
                engine.return_value = "busy"

            def load_tagger():
                tagger.return_value = True

            for change, after_commit, outcome in (
                (swap_owner, False, "external"),
                (swap_child, False, "external"),
                (swap_owner, True, "external"),
                (swap_child, True, "external"),
                (change_flags, True, "external"),
                (start_work, True, "busy"),
                (load_tagger, True, "ready"),
            ):
                with self.subTest(change=change.__name__, after_commit=after_commit):
                    record.return_value = saved.copy()
                    chain.return_value = [child, owner]
                    child.cmdline.return_value = ["python", "main.py"]
                    engine.return_value = "idle"
                    tagger.return_value = False

                    def allowed():
                        if not after_commit:
                            change()
                        return True

                    def commit():
                        if after_commit:
                            change()
                        return True

                    self.assertEqual(
                        comfy_process.restart_comfy(allowed, commit), outcome
                    )
                    launch.assert_not_called()
                    for process in (
                        owner,
                        child,
                        other_owner,
                        other_child,
                        reused_child,
                    ):
                        process.terminate.assert_not_called()

    def test_automatic_restart_reads_queue_last_on_verified_targets(self):
        port = "49271"
        saved = {"pid": 12, "started": 5.0, "port": port, "settings": "known"}
        owner = Mock(pid=12, **{"create_time.return_value": 5.0})
        listener = Mock(pid=11, **{"create_time.return_value": 4.0})
        targets = [listener, owner]

        for event, outcome in (
            ("job during ownership lookup", "busy"),
            ("job during tagger lookup", "busy"),
            ("queue 503", "unknown"),
            ("tagger 503", "unknown"),
            ("tagger loaded", "ready"),
            ("listener gone", "external"),
            ("idle", "ready"),
        ):
            with self.subTest(event=event):
                committed = busy = launched = False
                final_steps = []

                def commit():
                    nonlocal committed
                    committed = True
                    return True

                def answering(pid):
                    nonlocal busy
                    if committed:
                        final_steps.append("identity")
                        busy = event == "job during ownership lookup"
                    return targets

                def command():
                    if committed:
                        final_steps.append("argv")
                    return ["python", "main.py"]

                def request(url, *, timeout):
                    nonlocal busy
                    if url.endswith("/queue"):
                        if owner.terminate.called:
                            raise ConnectionRefusedError
                        if committed:
                            final_steps.append("queue")
                            if event == "queue 503":
                                raise HTTPError(url, 503, "Unavailable", {}, None)
                        return {
                            "queue_running": [],
                            "queue_pending": [[1]] if busy else [],
                        }
                    self.assertTrue(url.endswith("/object_info/WDTagger"), url)
                    if committed and not launched:
                        final_steps.append("tagger")
                        if event == "job during tagger lookup":
                            busy = True
                        elif event == "tagger 503":
                            raise HTTPError(url, 503, "Unavailable", {}, None)
                        elif event == "tagger loaded":
                            return {"WDTagger": {}}
                    return {"WDTagger": {}} if launched else {}

                def signal_listener():
                    final_steps.append("signal")
                    if event == "listener gone":
                        raise comfy_process.psutil.NoSuchProcess(listener.pid)

                def ensure_comfy():
                    nonlocal launched
                    launched = True

                listener.cmdline.side_effect = command
                listener.terminate.reset_mock(side_effect=True)
                listener.terminate.side_effect = signal_listener
                owner.terminate.reset_mock()
                with (
                    patch.object(state, "COMFY_PORT", port),
                    patch.object(
                        comfy_process, "active_process_record", return_value=saved
                    ),
                    patch.object(
                        comfy_process, "answering_processes", side_effect=answering
                    ),
                    patch.object(comfy_process, "restart_blocker", return_value=None),
                    patch.object(comfy_process, "select_launch"),
                    patch.object(comfy_process, "request_json", side_effect=request),
                    patch.object(comfy_api, "request_json", side_effect=request),
                    patch.object(comfy_process, "process_started", return_value=None),
                    patch.object(
                        comfy_process.psutil, "wait_procs", return_value=(targets, [])
                    ),
                    patch.object(
                        comfy_process, "ensure_comfy", side_effect=ensure_comfy
                    ),
                ):
                    self.assertEqual(
                        comfy_process.restart_comfy(lambda: True, commit), outcome
                    )
                self.assertEqual(
                    final_steps[:4], ["identity", "argv", "tagger", "queue"]
                )
                if event in ("idle", "listener gone"):
                    self.assertEqual(final_steps[4:], ["signal"])
                    listener.terminate.assert_called_once_with()
                else:
                    self.assertEqual(final_steps[4:], [])
                    listener.terminate.assert_not_called()
                if event == "idle":
                    owner.terminate.assert_called_once_with()
                    self.assertTrue(launched)
                else:
                    owner.terminate.assert_not_called()
                    self.assertFalse(launched)

    def test_portable_restart_matches_its_direct_command_without_manager(self):
        root = self.record.parent.resolve()
        (root / "main.py").touch()
        port = "49271"
        python = root / "python_embeded" / "python.exe"
        plan = LaunchPlan(
            root, python, None, True, ("--windows-standalone-build", "--port", port)
        )
        _, command = plan.direct_command()
        saved = {
            "pid": 12,
            "started": 5.0,
            "port": port,
            "settings": launch_fingerprint(plan, "auto", None),
        }
        listener = Mock(pid=12)
        listener.create_time.return_value = 5.0
        listener.cmdline.return_value = command
        listener.is_running.return_value = True
        with (
            patch.object(state, "COMFY_PORT", port),
            patch.object(comfy_process, "plan_launch", return_value=plan),
            patch.object(comfy_process, "load_profile", return_value="auto"),
            patch.object(comfy_process, "public_manager_state") as manager,
            patch.object(comfy_process, "answering_processes", return_value=[listener]),
            patch.object(comfy_process, "can_listen_again", return_value=True),
        ):
            self.assertIsNone(comfy_process.restart_blocker(saved))
            command.remove("-s")
            self.assertEqual(comfy_process.restart_blocker(saved), "changed")
            manager.assert_not_called()

    def test_only_a_successful_start_is_recorded(self):
        folder = Path("/venv")
        launch = SimpleNamespace(environment=folder, args=(), gpu_environment={})
        for envelope, recorded in (
            ({"ok": True, "data": {"pid": 11}}, True),
            ({"ok": False, "error": {"code": "port_in_use"}}, False),
            ({"ok": False, "error": {"code": "server_already_running"}}, False),
        ):
            self.record.unlink(missing_ok=True)
            state.COMFY_PROCESS = None
            with (
                self.subTest(envelope=envelope),
                patch.object(comfy_process, "comfy_queue", side_effect=[None, False]),
                patch.object(comfy_process, "select_launch", return_value=launch),
                patch.object(comfy_process, "load_profile"),
                patch.object(comfy_process, "comfy", return_value=envelope),
                patch.object(
                    comfy_process,
                    "process_started",
                    side_effect=[5.0] if recorded else [],
                ),
                patch.object(comfy_process, "comfy_settings", return_value="same"),
            ):
                comfy_process.ensure_comfy()
                self.assertEqual(self.record.exists(), recorded)
                if recorded:
                    saved = json.loads(self.record.read_text())
                    self.assertEqual(
                        saved,
                        {
                            "pid": 11,
                            "started": 5.0,
                            "settings": "same",
                            "port": state.COMFY_PORT,
                        },
                    )


if __name__ == "__main__":
    unittest.main()
