import errno
import hashlib
import io
import itertools
import json
import os
import platform
import shutil
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from queue import SimpleQueue
from subprocess import CompletedProcess
from unittest.mock import Mock, patch
from urllib.error import URLError

from dotenv import dotenv_values, load_dotenv

import bot
import setup_host
from tests.workflows import filled_example
from upgrade import REMOVED, upgrade_settings
from workflow_defaults import CHECKPOINT_PLACEHOLDER, fill_models

ASSETS = (setup_host.CHECKPOINT, setup_host.UPSCALER, *setup_host.TAGGER_ASSETS)


@unittest.skipIf(os.name == "nt", "Windows already publishes with rename")
class AtomicNewTest(unittest.TestCase):
    def test_existing_target_and_io_errors_skip_reservation(self):
        with (
            tempfile.TemporaryDirectory() as root,
            patch("setup_host.os.open", wraps=os.open) as reserve,
        ):
            target = Path(root) / "record"
            for code in (errno.EEXIST, errno.EIO):
                with self.subTest(code=code):
                    error = OSError(code, os.strerror(code))

                    def link(*_):
                        reserve.reset_mock()
                        raise error

                    with (
                        patch("os.link", side_effect=link),
                        self.assertRaises(type(error)) as raised,
                    ):
                        setup_host.atomic_new(target, lambda file: file.write(b"new"))
                    self.assertIs(raised.exception, error)
                    reserve.assert_not_called()
                    self.assertFalse(target.exists())

    def test_fallback_excludes_existing_files_and_cleans_up_failed_replace(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "record"
            target.write_bytes(b"original")
            write = lambda file: file.write(b"new")
            with patch("os.link", side_effect=OSError(errno.ENOTSUP, "unsupported")):
                with self.assertRaises(FileExistsError):
                    setup_host.atomic_new(target, write)
                self.assertEqual(target.read_bytes(), b"original")
                target.unlink()
                error = OSError(errno.ENOSPC, "disk full")

                def fail_replace(source, destination):
                    self.assertEqual(source.read_bytes(), b"new")
                    self.assertEqual(destination.read_bytes(), b"")
                    raise error

                with patch("os.replace", side_effect=fail_replace):
                    with self.assertRaises(OSError) as raised:
                        setup_host.atomic_new(target, write)
                self.assertIs(raised.exception, error)
                self.assertEqual(list(Path(root).iterdir()), [])

    def test_supported_filesystems_and_failed_reservations_do_not_replace(self):
        with tempfile.TemporaryDirectory() as root, patch("os.replace") as replace:
            target = Path(root) / "record"
            write = lambda file: file.write(b"new")
            setup_host.atomic_new(target, write)
            self.assertEqual(target.read_bytes(), b"new")
            missing = target.with_name("missing")
            denied = PermissionError(errno.EPERM, "link denied")
            with self.subTest("EPERM on a filesystem with permissions"):
                with (
                    patch("os.link", side_effect=denied),
                    patch("data_files.fstat", return_value=Mock(st_mode=0o600)),
                    self.assertRaises(PermissionError) as raised,
                ):
                    setup_host.atomic_new(missing, write)
                self.assertIs(raised.exception, denied)
                self.assertFalse(missing.exists())
            for code in (errno.EPERM, errno.EACCES, errno.ENOSPC, errno.EROFS):
                error = OSError(code, "link failed")

                def fail_link(*_):
                    raise OSError(errno.EPERM, "hard links unsupported")

                original_open = os.open

                def open_file(path, *args, **kwargs):
                    if path == missing:
                        raise error
                    return original_open(path, *args, **kwargs)

                with (
                    patch("os.link", side_effect=fail_link),
                    patch("data_files.fstat", return_value=Mock(st_mode=0o700)),
                    patch("os.open", side_effect=open_file),
                ):
                    with self.assertRaises(OSError) as raised:
                        setup_host.atomic_new(missing, write)
                    self.assertIs(raised.exception, error)
            replace.assert_not_called()
            self.assertEqual(list(Path(root).iterdir()), [target])


class HostSetupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "TeleChant"
        self.project.mkdir()
        shutil.copytree(setup_host.ROOT / "examples", self.project / "examples")
        self.workspace = self.root / "ComfyUI"
        self.config = self.project / ".env"
        self.workflow = self.project / "workflow.local.json"
        self.catalog = {
            "models": str(self.root / "shared" / "models"),
            "input": str(self.root / "shared" / "input"),
            "output": str(self.root / "shared" / "output"),
            "custom_nodes": [str(self.workspace / "custom_nodes")],
            "disabled_nodes": False,
            "whitelist": [],
            "loaders": {"checkpoints": {}, "upscale_models": {}},
        }
        self.args = Namespace(
            workspace=str(self.workspace),
            yes=True,
            backend="cpu",
            checkpoint=None,
            tagger=False,
            upscale=False,
            files=self.project,
        )
        # Tests must not depend on the disk of the computer that runs them.
        self.free = 10**12
        disk = patch.object(
            setup_host.shutil, "disk_usage", side_effect=lambda _: Mock(free=self.free)
        )
        disk.start()
        self.addCleanup(disk.stop)

    def apply(self, args=None, *, preview=False):
        with patch.dict(os.environ, clear=True):
            return setup_host.setup(
                args or self.args, root=self.project, preview=preview
            )

    def existing_workspace(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        return self.existing_checkpoint()

    def add_upscaler(self, name, data=b"\x80model"):
        path = self.root / name
        path.write_bytes(data)
        self.catalog["loaders"]["upscale_models"][name] = str(path)
        return path

    def add_node(self, name, text):
        path = self.workspace / "custom_nodes" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    @contextmanager
    def inspected(self):
        with (
            patch.object(
                setup_host,
                "inspect_workspace",
                side_effect=lambda *_: self.inspection(),
            ),
            patch("builtins.print"),
        ):
            yield

    def inspection(self):
        return self.workspace / ".venv/bin/python", self.workspace, {}, self.catalog

    def existing_checkpoint(self):
        model = self.root / "shared.safetensors"
        count = 320 * 4 * 3 * 3
        header = json.dumps(
            {
                "model.diffusion_model.input_blocks.0.0.weight": {
                    "shape": [320, 4, 3, 3],
                    "dtype": "F16",
                    "data_offsets": [0, count * 2],
                },
                "conditioner.embedders.0.sample": {
                    "shape": [1],
                    "dtype": "U8",
                    "data_offsets": [count * 2, count * 2 + 1],
                },
                "first_stage_model.sample": {
                    "shape": [1],
                    "dtype": "U8",
                    "data_offsets": [count * 2 + 1, count * 2 + 2],
                },
            }
        ).encode()
        model.write_bytes(
            len(header).to_bytes(8, "little") + header + bytes(count * 2 + 2)
        )
        self.catalog["loaders"]["checkpoints"] = {
            "library/shared.safetensors": str(model)
        }
        return "library/shared.safetensors"

    def test_existing_workspace_uses_shared_loader_and_preserves_workflow_and_token(
        self,
    ):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        chosen = self.existing_checkpoint()
        self.config.write_text(
            "# deployment note\nTELEGRAM_BOT_TOKEN=fake-local-token\n"
        )
        custom = self.project / "examples" / "text-to-image-hires.json"
        shutil.copyfile(custom, self.workflow)

        with (
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ),
            patch.object(setup_host, "install_asset") as download,
            patch.object(setup_host, "install_comfy") as install,
            patch("builtins.print") as console,
        ):
            self.apply()
            self.apply()
        download.assert_not_called()
        install.assert_not_called()
        # Only the example's placeholder changes, in both places that name a model.
        expected = bot.load_workflow(custom)
        loader = bot.find_node(expected, "CheckpointLoaderSimple")
        loader["widgets_values"] = [chosen]
        loader["widgets_values_named"]["ckpt_name"] = chosen
        self.assertEqual(bot.load_workflow(self.workflow), expected)
        config = dotenv_values(self.config)
        self.assertEqual(set(config), {"TELEGRAM_BOT_TOKEN", "COMFYUI_DIR"})
        self.assertEqual(config["TELEGRAM_BOT_TOKEN"], "fake-local-token")
        self.assertNotIn("fake-local-token", str(console.call_args_list))

    def test_fresh_install_can_prepare_first_workflow_without_hires(self):
        def install(workspace, backend, environment, *, restore):
            self.assertEqual(workspace, self.workspace)
            self.assertEqual(backend, "cpu")
            self.assertFalse(restore)
            workspace.mkdir()
            (workspace / "main.py").touch()

        def download(asset, path):
            self.assertEqual(asset, setup_host.CHECKPOINT)
            self.assertEqual(
                path, Path(self.catalog["models"]) / "checkpoints" / asset.name
            )

        with (
            patch.object(setup_host, "install_comfy", side_effect=install),
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ) as inspect,
            patch.object(setup_host, "install_asset", side_effect=download) as assets,
            patch("builtins.print"),
        ):
            self.apply()
        assets.assert_called_once()
        self.assertIn("--cpu", inspect.call_args.args[1])
        config = dotenv_values(self.config)
        self.assertIn("--cpu", config["COMFY_LAUNCH_ARGS"])
        workflow = bot.load_workflow(self.workflow)
        self.assertIsNone(bot.hires_node(workflow, bot.HIRES_SWITCH))
        self.assertEqual(
            bot.get_widget(
                bot.find_node(workflow, "CheckpointLoaderSimple"), "ckpt_name"
            ),
            setup_host.CHECKPOINT.name,
        )
        image_link = bot.find_node(workflow, "ImageScale")["inputs"][0]["link"]
        self.assertEqual(
            next(link for link in workflow["links"] if link[0] == image_link)[1], 8
        )

    def test_declining_host_install_does_not_create_workspace_config_or_marker(self):
        self.args.yes = False
        with (
            patch("builtins.print"),
            patch("builtins.input", return_value="n"),
            patch.object(setup_host, "install_comfy") as install,
        ):
            with self.assertRaisesRegex(setup_host.SetupError, "unchanged"):
                self.apply()
        install.assert_not_called()
        self.assertFalse(self.workspace.exists())
        self.assertFalse(self.config.exists())
        self.assertEqual(list(self.root.iterdir()), [self.project])

    def test_failed_download_can_retry_without_exposing_or_replacing_weights(self):
        data = b"safetensors fixture"
        asset = replace(
            setup_host.CHECKPOINT,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )
        target = self.root / asset.name
        with patch.object(setup_host, "urlopen", return_value=io.BytesIO(data[:-1])):
            with self.assertRaisesRegex(setup_host.SetupError, "verification failed"):
                setup_host.install_asset(asset, target)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.root.iterdir()), [self.project])
        name = "model.csv"
        target = self.root / name
        with patch.object(
            setup_host, "urlopen", return_value=io.BytesIO(data)
        ) as download:
            setup_host.install_asset(asset, target)
            setup_host.install_asset(asset, target)
        self.assertEqual(target.read_bytes(), data)
        download.assert_called_once()
        with self.assertRaises(FileExistsError):
            setup_host.atomic_new(target, lambda file: file.write(b"different"))
        self.assertEqual(target.read_bytes(), data)

    def test_group_and_topic_choices_override_the_workflow(self):
        workflow = filled_example(self.root)
        canvas = bot.load_workflow(workflow)
        fill_models(canvas, checkpoint="host.safetensors")
        workflow.write_text(json.dumps(canvas))
        with (
            patch.object(bot, "ROOMS_FILE", self.project / "rooms.json"),
            patch.object(bot, "WORKFLOW", workflow),
        ):
            a = bot.Bot("", -101, None, None, SimpleQueue())
            b = bot.Bot("", -102, None, None, SimpleQueue())
            a.save_generation_settings(ckpt_name="saved-a.safetensors")
            b.save_generation_settings(ckpt_name=CHECKPOINT_PLACEHOLDER)
            a.save_topic_settings(42, {"ckpt_name": "topic-a.safetensors"})
            b.save_topic_settings(42, {"ckpt_name": CHECKPOINT_PLACEHOLDER})
            for group, thread, expected in (
                (a, 42, "topic-a.safetensors"),
                (a, 43, "saved-a.safetensors"),
                (b, 42, "host.safetensors"),
                (b, 43, "host.safetensors"),
            ):
                active = group.generation_workflow(thread)
                loader = bot.find_node(active, "CheckpointLoaderSimple")
                self.assertEqual(bot.get_widget(loader, "ckpt_name"), expected)
                self.assertEqual(bot.upscale_names(active), ("upscale.pth",))
            self.assertEqual(b.topic_overrides(42)["ckpt_name"], CHECKPOINT_PLACEHOLDER)

    def test_a_workflow_without_an_upscaler_runs_without_hires(self):
        example = self.project / "examples" / "text-to-image-hires.json"
        with (
            patch.object(bot, "ROOMS_FILE", self.project / "rooms.json"),
            patch.object(bot, "WORKFLOW", example),
        ):
            group = bot.Bot("", -101, None, None, SimpleQueue())
            active = group.generation_workflow(42)
            self.assertIsNone(bot.hires_node(active, bot.HIRES_SWITCH))
            group.save_generation_settings(upscale_model="chosen.pth")
            active = group.generation_workflow(42)
            self.assertEqual(bot.upscale_names(active), ("chosen.pth",))

    def test_a_missing_model_in_the_workflow_is_replaced_by_setup(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        intact = self.existing_checkpoint()
        bad = self.root / "short.safetensors"
        bad.write_bytes((self.root / "shared.safetensors").read_bytes()[:-40])
        self.catalog["loaders"]["checkpoints"]["a-short.safetensors"] = str(bad)
        self.add_upscaler("own.pth")
        workflow = bot.load_workflow(filled_example(self.root, "own.pth"))
        loader = bot.find_node(workflow, "CheckpointLoaderSimple")
        bot.set_widget(loader, "ckpt_name", "old.safetensors")
        self.workflow.write_text(json.dumps(workflow))
        self.args.upscale = True
        with (
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ),
            patch.object(setup_host, "install_asset") as download,
            patch("builtins.print"),
            patch.dict(os.environ, clear=True),
        ):
            plan = setup_host.setup(self.args, root=self.project, preview=True)
            self.assertEqual(
                plan.items,
                (
                    "workflow.local.json checkpoint: old.safetensors -> shared.safetensors",
                ),
            )
            self.apply()
            plan = setup_host.setup(self.args, root=self.project, preview=True)
            self.assertEqual(plan.items, ())
        download.assert_not_called()
        kept = self.project / "workflow.old-1.local.json"
        self.assertEqual(bot.load_workflow(kept), workflow)
        self.assertFalse((self.project / "workflow.old-2.local.json").exists())
        # Everything else stays, such as an upscaler that the host chose.
        bot.set_widget(loader, "ckpt_name", intact)
        self.assertEqual(bot.load_workflow(self.workflow), workflow)

    def test_an_edit_of_the_workflow_during_setup_is_kept(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.existing_checkpoint()
        shutil.copyfile(
            self.project / "examples/text-to-image-hires.json", self.workflow
        )
        self.args.upscale = True
        with (
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ),
            patch.object(
                setup_host,
                "install_asset",
                side_effect=lambda *_: self.workflow.write_text("{}"),
            ),
            patch("builtins.print"),
        ):
            failures = self.apply().failures
        self.assertIn("changed during setup", str(failures["Upscaler"]))
        self.assertEqual(self.workflow.read_text(), "{}")
        self.assertFalse(list(self.project.glob(".telechant-*")))
        self.assertEqual(len(list(self.project.glob("workflow.old-*"))), 1)

    @unittest.skipIf(os.name == "nt", "Needs links and permissions")
    def test_links_and_read_only_files_are_respected(self):
        real = self.root / "real.json"
        real.write_text("{}")
        self.workflow.symlink_to(real)
        setup_host.replace_workflow(self.workflow, {"a": 1}, b"{}")
        self.assertTrue(self.workflow.is_symlink())
        self.assertEqual(json.loads(real.read_text()), {"a": 1})
        real.chmod(0o400)
        before = real.read_bytes()
        with self.assertRaisesRegex(setup_host.SetupError, "read-only"):
            setup_host.replace_workflow(self.workflow, {}, real.read_bytes())
        self.assertEqual(real.read_bytes(), before)

    def test_the_old_workflow_is_never_deleted(self):
        real = setup_host.json_replace
        for changed in (False, True):
            with self.subTest(changed=changed):
                for path in self.project.glob("workflow.*"):
                    path.unlink()
                self.workflow.write_text("old")

                def fail(*args):
                    if changed:
                        real(*args)
                    raise OSError("disk error")

                for _ in range(3):
                    with (
                        patch.object(setup_host, "json_replace", fail),
                        self.assertRaises(OSError),
                    ):
                        setup_host.replace_workflow(self.workflow, {}, b"old")
                    self.workflow.write_text("old")
                kept = list(self.project.glob("workflow.old-*"))
                self.assertEqual([path.read_bytes() for path in kept], [b"old"])

    def test_setup_stops_while_an_upgrade_is_unfinished(self):
        """The saved workflow would replace the model that setup chooses now."""
        state = self.project / "upgrade.local.json"
        content = {"nodes": [], "links": []}
        state.write_text(json.dumps({"workflow.local.json": content}))
        for preview in (True, False):
            with self.assertRaisesRegex(setup_host.SetupError, "not finished"):
                setup_host.setup(self.args, root=self.project, preview=preview)
        self.assertFalse(self.workflow.exists())

    def test_setup_waits_for_old_files_that_could_not_be_read(self):
        """After a repair, the next start would replace what setup chooses now."""
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.existing_checkpoint()
        gone = str(self.root / "gone.json")

        def start_and_install(env):
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(
                    setup_host, "inspect_workspace", return_value=self.inspection()
                ),
                patch.object(setup_host, "install_tagger"),
                patch("builtins.print"),
            ):
                upgrade_settings(self.project, dict(os.environ), self.project)
                return setup_host.setup(self.args, root=self.project).failures

        with self.assertRaisesRegex(setup_host.SetupError, "not finished"):
            start_and_install({"COMFY_WORKFLOW": gone})
        self.assertFalse(self.workflow.exists())
        # Without the setting, there is nothing left to wait for.
        start_and_install({})
        self.assertTrue(self.workflow.exists())

        # A broken tagger only holds back an installation of the tagger.
        (self.project / "upgrade.local.json").unlink()
        start_and_install({"COMFY_TAG_WORKFLOW": gone})
        self.args.tagger = True
        failures = start_and_install({"COMFY_TAG_WORKFLOW": gone})
        self.assertIn("not finished", str(failures["WDTagger"]))
        self.assertFalse((self.project / setup_host.TAGGER_WORKFLOW).exists())

        # An old tagger with the name of the new workflow would read that one later.
        self.args.tagger = False
        self.workflow.unlink()
        (self.project / "upgrade.local.json").unlink()
        with self.assertRaisesRegex(setup_host.SetupError, "not finished"):
            start_and_install({"COMFY_TAG_WORKFLOW": str(self.workflow)})
        self.assertFalse(self.workflow.exists())

    def test_a_custom_workflow_needs_an_upscaler_that_is_chosen(self):
        """Only the usual switch lets generation leave out an unset upscaler."""
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.existing_checkpoint()
        example = self.project / "examples/text-to-image-hires.json"
        workflow = json.loads(example.read_bytes())
        with (
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ),
            patch("builtins.print"),
        ):
            self.workflow.write_text(json.dumps(workflow))
            self.apply()
            bot.hires_node(workflow, bot.HIRES_SWITCH)["type"] = "OtherSwitch"
            content = json.dumps(workflow)
            self.workflow.write_text(content)
            with self.assertRaisesRegex(setup_host.SetupError, "needs an upscaler"):
                self.apply()
            self.assertEqual(self.workflow.read_text(), content)

            # A preview of the hires pass keeps that pass, also with the usual switch.
            workflow = json.loads(example.read_bytes())
            preview = {
                "id": 300,
                "type": "PreviewImage",
                "inputs": [{"name": "images", "link": 900}],
                "widgets_values": [],
            }
            workflow["nodes"].append(preview)
            workflow["links"].append([900, 107, 0, 300, 0, "IMAGE"])
            self.workflow.write_text(json.dumps(workflow))
            with self.assertRaisesRegex(setup_host.SetupError, "needs an upscaler"):
                self.apply()

    def test_a_workflow_that_the_bot_cannot_read_stops_setup(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.existing_checkpoint()
        text = filled_example(self.root, "here.pth").read_text(encoding="utf-8")
        self.add_upscaler("here.pth")
        with (
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ),
            patch("builtins.print"),
        ):
            for encoding in ("utf-8-sig", "utf-16"):
                with self.subTest(encoding=encoding):
                    data = text.encode(encoding)
                    self.workflow.write_bytes(data)
                    with self.assertRaisesRegex(setup_host.SetupError, "UTF-8"):
                        self.apply()
                    self.assertEqual(self.workflow.read_bytes(), data)
            self.workflow.write_text(text, encoding="utf-8")
            self.apply()

    def test_the_installer_reads_settings_like_the_bot(self):
        self.config.write_text("BASE=/file\nCOMFYUI_DIR=${BASE}/ComfyUI\n")
        with patch.dict(os.environ, {"BASE": "/process"}, clear=True):
            settings = setup_host.read_settings(self.config)
            load_dotenv(self.config)
            self.assertEqual(settings, dict(os.environ))

    def test_a_missing_upscaler_is_not_reported_as_prepared(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.existing_checkpoint()
        content = filled_example(self.root, "gone.pth").read_bytes()
        self.workflow.write_bytes(content)
        with (
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ),
            patch("builtins.print"),
        ):
            for self.args.upscale in (True, False):
                with self.assertRaisesRegex(
                    setup_host.SetupError, "incomplete: gone.pth"
                ):
                    self.apply()
                self.assertEqual(self.workflow.read_bytes(), content)

    def test_missing_upscalers_are_named_without_their_folders(self):
        error = setup_host.MissingUpscalerError(
            {"b.pth", "folder/a.pth", "C:\\secret\\c.pth", "/secret/d.pth"}
        )
        self.assertEqual(error.models, "a.pth, b.pth, c.pth, d.pth")
        self.assertIn(error.models, str(error))
        self.assertNotIn("secret", str(error))
        long = setup_host.MissingUpscalerError({"x" * 5000})
        self.assertLessEqual(len(long.models), 500)

    def test_every_upscaler_of_a_custom_workflow_is_checked(self):
        """Generation checks all of them too, also without the usual hires switch."""
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.existing_checkpoint()
        workflow = json.loads(filled_example(self.root, "here.pth").read_bytes())
        switch = bot.hires_node(workflow, bot.HIRES_SWITCH)
        on_true = next(s["link"] for s in switch["inputs"] if s["name"] == "on_true")
        source = next(link[1:3] for link in workflow["links"] if link[0] == on_true)
        # The picture comes straight from the second pass, without the switch.
        for link in workflow["links"]:
            if link[1] == switch["id"]:
                link[1:3] = source
        workflow["nodes"].remove(switch)
        first = bot.hires_node(workflow, 101)
        second = {**deepcopy(first), "id": 202}
        bot.set_widget(second, "model_name", "gone.pth")
        workflow["nodes"].append(second)
        [*_, link] = [link for link in workflow["links"] if link[1] == first["id"]]
        link[1] = second["id"]
        self.assertEqual(set(bot.upscale_names(workflow)), {"here.pth", "gone.pth"})
        self.workflow.write_text(json.dumps(workflow))
        self.add_upscaler("here.pth")
        with (
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ),
            patch("builtins.print"),
        ):
            with self.assertRaisesRegex(setup_host.SetupError, "incomplete: gone.pth"):
                self.apply()
            self.add_upscaler("gone.pth")
            self.apply()

    def test_removed_settings_do_not_change_what_setup_does(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.existing_checkpoint()
        results = []
        removed = {name: "/nowhere" for name in REMOVED}
        finished = {"workflow.local.json": None, "tagger.local.json": None}
        (self.project / "upgrade.local.json").write_text(json.dumps(finished))
        for env in ({}, removed):
            for path in (self.workflow, self.config):
                path.unlink(missing_ok=True)
            with (
                patch.object(
                    setup_host, "inspect_workspace", return_value=self.inspection()
                ),
                patch.dict(os.environ, env, clear=True),
                patch("builtins.print"),
            ):
                updates = setup_host.setup(self.args, root=self.project)
            results.append(
                (updates, self.workflow.read_bytes(), self.config.read_bytes())
            )
        self.assertEqual(*results)

    def test_hires_uses_connected_loader_with_a_nonstandard_id(self):
        example = self.project / "examples" / "text-to-image-hires.json"
        canvas = bot.load_workflow(example)
        bot.hires_node(canvas, 101)["id"] = 201
        for link in canvas["links"]:
            if link[1] == 101:
                link[1] = 201
        canvas["nodes"].append({"id": 101, "type": "PreviewImage", "inputs": []})
        self.workflow.write_text(json.dumps(canvas))
        with (
            patch.object(bot, "WORKFLOW", self.workflow),
            patch.object(bot, "ROOMS_FILE", self.project / "rooms.json"),
        ):
            group = bot.Bot("", -101, None, None, SimpleQueue())
            group.save_generation_settings(
                upscale_model="selected-upscaler.safetensors"
            )
            active = group.generation_workflow(42)
        self.assertEqual(bot.hires_node(active, 101)["type"], "PreviewImage")
        [loader] = setup_host.upscale_loaders(active)
        self.assertEqual(loader["id"], 201)
        self.assertEqual(
            bot.get_widget(loader, "model_name"), "selected-upscaler.safetensors"
        )

    def test_optional_assets_are_independent_of_first_image(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.existing_checkpoint()
        self.args.upscale = self.args.tagger = True
        with (
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ),
            patch.object(setup_host, "install_asset") as download,
            patch.object(setup_host, "install_tagger") as tagger,
            patch("builtins.print"),
        ):
            self.apply()
        self.assertEqual(download.call_args.args[0], setup_host.UPSCALER)
        self.assertEqual(
            [asset for asset, _ in tagger.call_args.args[1]],
            list(setup_host.TAGGER_ASSETS),
        )
        self.assertEqual(set(dotenv_values(self.config)), {"COMFYUI_DIR"})
        self.assertTrue((self.project / setup_host.TAGGER_WORKFLOW).is_file())
        workflow = bot.load_workflow(self.workflow)
        self.assertEqual(
            bot.get_widget(bot.hires_node(workflow, 101), "model_name"),
            setup_host.UPSCALER.name,
        )

    def test_tagger_setup_verifies_existing_assets_and_preserves_custom_configuration(
        self,
    ):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.existing_checkpoint()
        self.args.tagger = True
        shutil.copytree(setup_host.ROOT / "custom_nodes", self.project / "custom_nodes")
        custom_tagger = self.project / setup_host.TAGGER_WORKFLOW
        custom_tagger.write_text('{"existing": true}')
        self.config.write_text("TELEGRAM_BOT_TOKEN=synthetic-local-token\n")
        data = (b"pinned upstream weights", b"name,category\nexample,0\n")
        local_weights = b"compatible locally saved weights"
        assets = tuple(
            replace(
                asset, size=len(contents), sha256=hashlib.sha256(contents).hexdigest()
            )
            for asset, contents in zip(setup_host.TAGGER_ASSETS, data)
        )
        paths = [
            Path(self.catalog["models"]) / asset.kind / asset.name for asset in assets
        ]
        node = self.workspace / "custom_nodes" / setup_host.NODE_NAME / "__init__.py"
        # Start with the first complete asset present. Windows copies regular
        # files into the catalog; symbolic-link creation is never needed.
        paths[0].parent.mkdir(parents=True)
        paths[0].write_bytes(local_weights)

        def run_probe(command, **options):
            if any("safe_open" in part for part in command):
                return CompletedProcess(
                    command, int(paths[0].read_bytes() != local_weights)
                )
            return CompletedProcess(command, 0)

        with (
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ),
            patch.object(setup_host, "TAGGER_ASSETS", assets),
            patch.object(
                setup_host, "urlopen", return_value=io.BytesIO(data[1])
            ) as download,
            patch.object(setup_host.subprocess, "run", side_effect=run_probe) as probe,
            patch.object(setup_host, "os", wraps=os) as windows,
            patch.object(Path, "symlink_to", side_effect=AssertionError("symlink")),
            patch.dict(os.environ, clear=True),
            patch("builtins.print"),
        ):
            windows.name = "nt"
            plan = setup_host.setup(self.args, root=self.project, preview=True)
            self.assertNotIn(setup_host.asset_label(assets[0]), plan.items)
            self.assertIn(setup_host.asset_label(assets[1]), plan.items)
            setup_host.setup(self.args, root=self.project)
            download.assert_called_once_with(assets[1].url, timeout=60)
            self.assertEqual(
                node.read_bytes(),
                (
                    self.project / "custom_nodes" / setup_host.NODE_NAME / "__init__.py"
                ).read_bytes(),
            )
            self.assertFalse(node.is_symlink())
            self.assertEqual(paths[1].read_bytes(), data[1])
            complete = setup_host.setup(self.args, root=self.project, preview=True)
            self.assertEqual(complete.items, ())
            setup_host.setup(self.args, root=self.project)
            download.assert_called_once()
            dependency_probes = [
                call for call in probe.call_args_list if "import timm" in call.args[0]
            ]
            self.assertTrue(dependency_probes)
            self.assertTrue(
                all(
                    call.args[0][0] == str(self.inspection()[0])
                    for call in dependency_probes
                )
            )
            self.assertEqual(
                dotenv_values(self.config)["TELEGRAM_BOT_TOKEN"],
                "synthetic-local-token",
            )
            self.assertEqual(custom_tagger.read_text(), '{"existing": true}')

            self.assertEqual(paths[0].read_bytes(), local_weights)
            paths[0].write_bytes(b"x" * len(local_weights))
            config = self.config.read_bytes()
            for preview in (True, False):
                result = setup_host.setup(self.args, root=self.project, preview=preview)
                self.assertEqual(result.items, ())
                self.assertIsInstance(
                    result.failures["WDTagger"], setup_host.AssetVerificationError
                )
            self.assertEqual(paths[0].read_bytes(), b"x" * len(local_weights))
            self.assertEqual(self.config.read_bytes(), config)
            download.assert_called_once()

    def test_failed_options_keep_the_base_and_can_be_retried_alone(self):
        chosen = self.existing_workspace()
        self.args.upscale = self.args.tagger = True
        broken = {"Upscaler", "WDTagger"}

        def download(asset, target):
            # The base is saved before any option starts.
            self.assertTrue(self.config.is_file() and self.workflow.is_file())
            if "Upscaler" in broken:
                raise URLError("offline")
            self.add_upscaler(asset.name).rename(self.root / "installed.pth")
            self.catalog["loaders"]["upscale_models"] = {
                asset.name: str(self.root / "installed.pth")
            }

        def install(*args):
            if "WDTagger" in broken:
                raise setup_host.AssetVerificationError("bad node")

        with (
            self.inspected(),
            patch.object(setup_host, "install_asset", side_effect=download) as assets,
            patch.object(setup_host, "install_tagger", side_effect=install) as tagger,
        ):
            self.assertEqual(set(self.apply().failures), broken)
            workflow = bot.load_workflow(self.workflow)
            loader = bot.find_node(workflow, "CheckpointLoaderSimple")
            self.assertEqual(bot.get_widget(loader, "ckpt_name"), chosen)
            self.assertIsNone(bot.hires_node(workflow, bot.HIRES_SWITCH))
            self.assertFalse((self.project / setup_host.TAGGER_WORKFLOW).exists())
            broken.remove("Upscaler")
            self.assertEqual(set(self.apply().failures), {"WDTagger"})
            # The retry gives the same workflow as an installation without a failure.
            workflow = bot.load_workflow(self.workflow)
            self.assertEqual(bot.upscale_names(workflow), (setup_host.UPSCALER.name,))
            self.assertIsNotNone(bot.hires_node(workflow, bot.HIRES_SWITCH))
            broken.clear()
            self.assertEqual(self.apply().failures, {})
        self.assertEqual((assets.call_count, tagger.call_count), (2, 3))
        self.assertTrue((self.project / setup_host.TAGGER_WORKFLOW).is_file())

    def test_an_edited_workflow_gets_the_upscaler_without_other_changes(self):
        self.existing_workspace()
        with self.inspected():
            self.apply()
            workflow = json.loads(self.workflow.read_bytes())
            bot.set_widget(bot.find_node(workflow, "KSampler"), "steps", 77)
            self.workflow.write_text(json.dumps(workflow))
            self.add_upscaler("own.pth")
            self.args.upscale = True
            items = self.apply(preview=True).items
            self.assertEqual(items, ("workflow.local.json upscaler: own.pth",))
            self.apply()
            self.assertEqual(self.apply(preview=True).items, ())
        workflow["extra"] = {**workflow.get("extra", {}), bot.HIRES_UPSCALER: "own.pth"}
        self.assertEqual(json.loads(self.workflow.read_bytes()), workflow)

    def test_a_failed_base_saves_nothing_and_tries_no_options(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.args.upscale = self.args.tagger = True
        with (
            self.inspected(),
            patch.object(
                setup_host, "install_asset", side_effect=URLError("offline")
            ) as assets,
            patch.object(setup_host, "install_tagger") as tagger,
            self.assertRaises(URLError),
        ):
            self.apply()
        assets.assert_called_once()
        tagger.assert_not_called()
        self.assertFalse(self.config.exists() or self.workflow.exists())

    def test_too_little_space_stops_only_what_does_not_fit(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.args.upscale = self.args.tagger = True

        def needed(*assets):
            size = sum(asset.size for asset in assets)
            return size + min(setup_host.SPARE_SPACE, size // 10)

        base = needed(setup_host.CHECKPOINT)
        both = needed(setup_host.CHECKPOINT, setup_host.UPSCALER)
        one = needed(setup_host.CHECKPOINT, *setup_host.TAGGER_ASSETS)
        every = needed(
            setup_host.CHECKPOINT, setup_host.UPSCALER, *setup_host.TAGGER_ASSETS
        )
        with (
            self.inspected(),
            patch.object(setup_host, "install_asset") as download,
            patch.object(setup_host, "install_tagger") as node,
        ):
            self.free = base - 1
            for preview in (True, False):
                with self.assertRaises(setup_host.SpaceError) as raised:
                    self.apply(preview=preview)
                self.assertEqual(raised.exception.missing, "0.1 GiB")
            download.assert_not_called()
            self.assertFalse(self.config.exists() or self.workflow.exists())
            for self.free, failed in (
                (base, {"Upscaler", "WDTagger"}),
                (both, {"WDTagger"}),
                # Each option fits alone, but not both of them.
                (one, {"WDTagger"}),
                (every, set()),
            ):
                with self.subTest(failed=failed):
                    for path in (self.config, self.workflow):
                        path.unlink(missing_ok=True)
                    download.reset_mock()
                    node.reset_mock()
                    plan = self.apply(preview=True)
                    self.assertEqual(set(plan.failures), failed)
                    for asset in (setup_host.UPSCALER, *setup_host.TAGGER_ASSETS):
                        option = (
                            "Upscaler" if asset is setup_host.UPSCALER else "WDTagger"
                        )
                        self.assertEqual(
                            setup_host.asset_label(asset) in plan.items,
                            option not in failed,
                        )
                    self.assertEqual(set(self.apply().failures), failed)
                    self.assertEqual(
                        download.call_count, 1 + ("Upscaler" not in failed)
                    )
                    self.assertEqual(node.call_count, "WDTagger" not in failed)
                    self.assertTrue(self.workflow.is_file())

    def test_a_new_installation_counts_only_what_is_missing(self):
        self.args.upscale = True
        engine = setup_host.ENGINE_SPACE["cpu"]
        models = self.workspace / "models"
        with (
            patch.object(setup_host, "install_comfy") as install,
            patch.object(setup_host, "git_value", return_value=setup_host.COMFY_SOURCE),
            patch("builtins.print"),
        ):
            self.free = engine
            with self.assertRaises(setup_host.SpaceError):
                self.apply()
            install.assert_not_called()
            self.assertFalse(self.workspace.exists())
            marker = self.root / ".ComfyUI.telechant-install.json"
            marker.write_text(
                json.dumps({"commit": setup_host.COMFY_COMMIT, "backend": "cpu"})
            )
            target = models / "checkpoints" / setup_host.CHECKPOINT.name
            target.parent.mkdir(parents=True)
            target.write_bytes(b"done")
            size = setup_host.UPSCALER.size
            self.free = size + size // 10
            (self.workspace / "main.py").write_bytes(bytes(500))
            with patch.dict(setup_host.ENGINE_SPACE, cpu=500):
                items = self.apply(preview=True).items
            # The space that the message names is what the check really needs.
            self.free = 2**50
            os.truncate(self.workspace / "main.py", setup_host.GIB)
            with patch.dict(setup_host.ENGINE_SPACE, cpu=4 * setup_host.GIB):
                self.assertIn("about 3.0 GiB of disk", self.apply(preview=True).base[0])
        self.assertNotIn(setup_host.asset_label(setup_host.CHECKPOINT), items)
        self.assertIn(setup_host.asset_label(setup_host.UPSCALER), items)

    def test_an_installation_from_before_the_new_name_continues(self):
        earlier = self.root / ".ComfyUI.telecomfy-install.json"
        self.workspace.mkdir()
        with patch.object(
            setup_host, "git_value", return_value=setup_host.COMFY_SOURCE
        ):
            with self.assertRaises(setup_host.SetupError):
                self.apply(preview=True)
            earlier.write_text(
                json.dumps({"commit": setup_host.COMFY_COMMIT, "backend": "cpu"})
            )
            self.assertTrue(self.apply(preview=True).items)
        self.assertTrue(earlier.exists())

    def test_an_installed_tagger_with_the_earlier_name_stays_the_only_one(self):
        nodes = self.workspace / "custom_nodes"
        catalog = {
            "custom_nodes": [nodes],
            "whitelist": None,
            "disabled_nodes": False,
        }
        name = "telecomfy_wd_tagger"
        source = setup_host.ROOT / "custom_nodes" / setup_host.NODE_NAME / "__init__.py"
        entry = self.add_node(f"{name}/__init__.py", source.read_text("utf-8"))
        self.add_node("a_copy/__init__.py", "class WDTagger: pass\n")
        self.assertEqual(setup_host.plan_tagger(catalog), (entry, True))
        shutil.rmtree(nodes / "a_copy")
        only = {**catalog, "disabled_nodes": True}
        self.assertEqual(
            setup_host.plan_tagger({**only, "whitelist": [name]}), (entry, True)
        )

    def test_a_disabled_node_of_someone_else_does_not_block_ours(self):
        first, extra = self.workspace / "custom_nodes", self.root / "extra"
        for folder, name, allowed in itertools.product(
            (first, extra),
            ("theirs/__init__.py", "theirs.py"),
            ([n] for n in setup_host.NODE_NAMES),
        ):
            with self.subTest(folder=folder.name, name=name, allowed=allowed):
                for place in (first, extra):
                    shutil.rmtree(place, ignore_errors=True)
                    place.mkdir(parents=True)
                node = folder / name
                node.parent.mkdir(exist_ok=True)
                node.write_text("class WDTagger: pass\n")
                catalog = {
                    "custom_nodes": [first, extra],
                    "whitelist": allowed,
                    "disabled_nodes": True,
                }
                self.assertEqual(
                    setup_host.plan_tagger(catalog),
                    (first / allowed[0] / "__init__.py", True),
                )

    def test_a_second_tagger_is_never_installed(self):
        """Every copy on the disk, in both places, with every list of allowed nodes."""
        new, old = names = setup_host.NODE_NAMES
        self.assertEqual(old, "telecomfy_wd_tagger")
        first, extra = self.workspace / "custom_nodes", self.root / "extra"
        source = setup_host.ROOT / "custom_nodes" / new / "__init__.py"
        source = source.read_text("utf-8")
        damaged = "def (  # WDTagger"
        for state, folder, name, allowed in itertools.product(
            ("none", "works", "damaged", "no start file", "cache"),
            (first, extra),
            names,
            (None, [], [new], [old], [new, old], ["other"]),
        ):
            for place in (first, extra):
                shutil.rmtree(place, ignore_errors=True)
                place.mkdir(parents=True)
            path = folder / name
            if state != "none":
                path.mkdir()
            if state in ("works", "damaged"):
                text = source if state == "works" else damaged
                (path / "__init__.py").write_text(text)
            if state == "no start file":
                (path / "nodes.py").write_text(source)
            if state == "cache":
                (path / "__pycache__").mkdir()
            catalog = {
                "custom_nodes": [first, extra],
                "whitelist": allowed,
                "disabled_nodes": allowed is not None,
            }
            with self.subTest(
                state=state, folder=folder.name, name=name, allowed=allowed
            ):
                loads = allowed is None or name in allowed
                blocked = state in ("works", "damaged") or (
                    state == "no start file" and name == old
                )
                if state == "works" and loads:
                    entry = path / "__init__.py"
                    self.assertEqual(setup_host.plan_tagger(catalog), (entry, True))
                elif blocked:
                    possible = allowed is None or {new, old} & set(allowed)
                    text = name if state == "works" or possible else "disable"
                    with self.assertRaisesRegex(setup_host.SetupError, text):
                        setup_host.plan_tagger(catalog)
                elif allowed is None or new in allowed:
                    entry = first / new / "__init__.py"
                    self.assertEqual(setup_host.plan_tagger(catalog), (entry, True))
                elif old in allowed:
                    entry = first / old / "__init__.py"
                    self.assertEqual(setup_host.plan_tagger(catalog), (entry, True))
                else:
                    with self.assertRaisesRegex(setup_host.SetupError, "disable"):
                        setup_host.plan_tagger(catalog)

    def files(self):
        return {
            path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()
        }

    def test_setup_never_removes_files_that_it_did_not_write(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.args.upscale = self.args.tagger = True
        for asset in ASSETS:
            folder = Path(self.catalog["models"]) / asset.kind
            folder.mkdir(parents=True, exist_ok=True)
            for ending in ("20261229", "original", "ab_d1234", "backup"):
                (folder / f".telechant-{asset.name}-{ending}").write_bytes(b"mine")
        before = self.files()
        with (
            self.inspected(),
            patch.object(setup_host, "install_asset"),
            patch.object(setup_host, "install_tagger"),
            patch("builtins.input", return_value="n"),
        ):
            self.apply(preview=True)
            self.args.yes = False
            with self.assertRaisesRegex(setup_host.SetupError, "unchanged"):
                self.apply()
            self.assertEqual(self.files(), before)
            self.args.yes = True
            self.assertEqual(self.apply().failures, {})
        after = self.files()
        self.assertEqual({path: after.get(path) for path in before}, before)

    def test_a_new_installation_does_not_count_models_that_are_there(self):
        """Before it is installed, ComfyUI cannot tell what it will find."""
        self.args.upscale = self.args.tagger = True
        engine = setup_host.ENGINE_SPACE["cpu"] + setup_host.GIB
        other = self.root / "other"
        yaml = self.workspace / "extra_model_paths.yaml"
        marker = self.root / ".ComfyUI.telechant-install.json"
        self.existing_checkpoint()
        checkpoint = (self.root / "shared.safetensors").read_bytes()
        everything = {"Upscaler", "WDTagger"}
        for place, flags, own, failed in (
            ("other/models", f"--base-directory {other}", True, set()),
            ("other/models", "--base-directory ../other", True, set()),
            ("other/models", f"--base-directory {other}", False, None),
            ("ComfyUI/models", "", True, set()),
            ("ComfyUI/models", "", False, None),
            ("nowhere", "--extra-model-paths-config x.yaml", False, set()),
            ("nowhere", "yaml", False, set()),
        ):
            for folder in (other, self.workspace):
                shutil.rmtree(folder, ignore_errors=True)
            self.workspace.mkdir()
            marker.write_text(
                json.dumps({"commit": setup_host.COMFY_COMMIT, "backend": "cpu"})
            )
            if flags == "yaml":
                yaml.touch()
                flags = ""
            self.config.write_text(f"COMFY_LAUNCH_ARGS={flags}\n")
            if own:
                for kind, name, data in (
                    ("checkpoints", "own.safetensors", checkpoint),
                    ("upscale_models", "own.pth", b"\x80model"),
                ):
                    path = self.root / place / kind / "folder" / name
                    path.parent.mkdir(parents=True)
                    path.write_bytes(data)
                node = self.root / place / "../custom_nodes/theirs/__init__.py"
                node.parent.mkdir(parents=True)
                node.write_text("class WDTagger: pass\n")
            with (
                self.subTest(place=place, flags=flags, own=own),
                patch.object(
                    setup_host, "git_value", return_value=setup_host.COMFY_SOURCE
                ),
            ):
                self.free = engine
                if failed is None:
                    with self.assertRaises(setup_host.SpaceError):
                        self.apply(preview=True)
                    self.free += setup_host.CHECKPOINT.size
                    plan = self.apply(preview=True)
                    self.assertEqual(set(plan.failures), everything)
                    continue
                plan = self.apply(preview=True)
                self.assertEqual(set(plan.failures), failed)
                for asset in ASSETS:
                    label = setup_host.asset_label(asset) + ", if missing"
                    self.assertIn(label, plan.items)

    def test_a_download_that_nobody_confirmed_stops(self):
        """The folder before the installation can turn out to be another one."""
        self.args.upscale = self.args.tagger = True
        guess = self.root / "guess"
        self.config.write_text(f"COMFY_LAUNCH_ARGS=--base-directory {guess}\n")
        for present, stopped in (
            ((setup_host.CHECKPOINT,), None),
            ((setup_host.UPSCALER,), {"Upscaler"}),
            (setup_host.TAGGER_ASSETS[1:], {"WDTagger"}),
        ):
            shutil.rmtree(guess, ignore_errors=True)
            shutil.rmtree(self.workspace, ignore_errors=True)
            for path in (self.workflow, self.root / ".ComfyUI.telechant-install.json"):
                path.unlink(missing_ok=True)
            for asset in present:
                path = guess / "models" / asset.kind / asset.name
                path.parent.mkdir(parents=True)
                path.touch()

            def install(*args, **options):
                self.workspace.mkdir()
                (self.workspace / "main.py").touch()

            with (
                self.subTest(present=present),
                self.inspected(),
                patch.object(setup_host, "install_comfy", side_effect=install),
                patch.object(
                    setup_host,
                    "git_value",
                    side_effect=lambda _, command, *__: (
                        setup_host.COMFY_COMMIT
                        if command == "rev-parse"
                        else setup_host.COMFY_SOURCE
                    ),
                ),
                patch.object(setup_host, "install_asset") as download,
                patch.object(setup_host, "install_tagger") as tagger,
            ):
                if stopped is None:
                    with self.assertRaisesRegex(setup_host.SetupError, "did not incl"):
                        self.apply()
                    download.assert_not_called()
                    tagger.assert_not_called()
                    # The next list comes from the installed ComfyUI, and is complete.
                    items = self.apply(preview=True).items
                    self.assertIn(setup_host.asset_label(*present), items)
                    self.assertEqual(self.apply().failures, {})
                    continue
                failures = self.apply().failures
                self.assertEqual(set(failures), stopped)
                self.assertIn(present[0].name, str(*failures.values()))
                loaded = [call.args[0] for call in download.call_args_list]
                self.assertNotIn(present[0], loaded)
                self.assertEqual(tagger.call_count, "WDTagger" not in stopped)

    def test_an_installation_downloads_only_what_was_confirmed(self):
        gib = setup_host.GIB
        engine = setup_host.ENGINE_SPACE["cpu"]
        tagger = sum(asset.size for asset in setup_host.TAGGER_ASSETS)
        marker = self.root / ".ComfyUI.telechant-install.json"
        for used, up, tag, room in itertools.product(
            (engine // 2, engine, engine + gib // 2),
            (False, True),
            (False, True),
            (0, setup_host.UPSCALER.size, tagger, 3 * gib),
        ):
            with self.subTest(used=used, up=up, tag=tag, room=room):
                shutil.rmtree(self.workspace, ignore_errors=True)
                for path in (self.config, self.workflow, marker):
                    path.unlink(missing_ok=True)
                self.args.upscale, self.args.tagger = up, tag
                start = engine + setup_host.CHECKPOINT.size + room + gib
                self.free = start
                loaded = []

                def install(*args, **options):
                    self.workspace.mkdir()
                    (self.workspace / "main.py").touch()
                    self.free = start - used

                with (
                    self.inspected(),
                    patch.object(setup_host, "install_comfy", side_effect=install),
                    patch.object(
                        setup_host,
                        "install_asset",
                        side_effect=lambda asset, _: loaded.append(asset),
                    ),
                    patch.object(
                        setup_host,
                        "install_tagger",
                        side_effect=lambda _, files, *__: loaded.extend(
                            asset for asset, _ in files
                        ),
                    ),
                ):
                    plan = self.apply(preview=True)
                    if used > engine and room < used - engine:
                        with self.assertRaises(setup_host.SpaceError):
                            self.apply()
                        self.assertEqual(loaded, [])
                        continue
                    result = self.apply()
                items = {setup_host.asset_label(asset) for asset in loaded}
                self.assertIn(setup_host.CHECKPOINT, loaded)
                self.assertLessEqual(items, set(plan.items))
                for asset in ASSETS[1:]:
                    option = "Upscaler" if asset is ASSETS[1] else "WDTagger"
                    offered = (up if asset is ASSETS[1] else tag) and (
                        option not in plan.failures
                    )
                    label = setup_host.asset_label(asset)
                    self.assertEqual(label in plan.items, offered)
                self.assertLessEqual(set(plan.failures), set(result.failures))
                for name in plan.failures:  # The reason stays the missing space.
                    self.assertIsInstance(result.failures[name], setup_host.SpaceError)
                if used <= engine:
                    self.assertEqual(set(plan.failures), set(result.failures))

    def test_a_new_installation_checks_the_disk_that_gets_the_models(self):
        other = self.root / "other"
        other.mkdir()
        self.config.write_text(f"COMFY_LAUNCH_ARGS=--base-directory {other}\n")
        engine = setup_host.ENGINE_SPACE["cpu"] + setup_host.GIB
        checkpoint = setup_host.CHECKPOINT.size + setup_host.CHECKPOINT.size // 10
        every = sum(asset.size for asset in ASSETS) + setup_host.GIB
        self.args.upscale = self.args.tagger = True
        real = Path.stat

        def stat(path, **options):
            result = real(path, **options)
            if path == other or other in path.parents:
                return Mock(st_dev=-1, st_mode=result.st_mode)
            return result

        for here, there, failed in (
            (engine, every, set()),
            (engine, checkpoint, {"Upscaler", "WDTagger"}),
            (engine, checkpoint // 2, None),
            (engine // 2, every, None),
        ):
            with (
                self.subTest(here=here, there=there),
                patch.object(Path, "stat", stat),
                patch.object(
                    setup_host.shutil,
                    "disk_usage",
                    side_effect=lambda path: Mock(
                        free=there if path == other else here
                    ),
                ),
            ):
                if failed is None:
                    with self.assertRaises(setup_host.SpaceError):
                        self.apply(preview=True)
                else:
                    self.assertEqual(set(self.apply(preview=True).failures), failed)

    def test_an_unreadable_folder_or_disk_of_an_option_stops_nothing_else(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        models = Path(self.catalog["models"])
        for asset in ASSETS:
            (models / asset.kind).mkdir(parents=True, exist_ok=True)
        (self.workspace / "custom_nodes" / "locked").mkdir(parents=True)
        real = {name: getattr(Path, name) for name in ("iterdir", "exists", "is_file")}

        for method, kind, up, tag in itertools.product(
            (*real, "disk"),
            ("upscale_models", "wd_tagger", "custom_nodes/locked"),
            (False, True),
            (False, True),
        ):

            def broken(path):
                folder = f"/{kind}"
                return folder in str(path) or str(path).endswith(folder)

            def call(path, *args):
                if broken(path):
                    raise PermissionError("/secret")
                return real[method](path, *args)

            def usage(path):
                if broken(path):
                    raise OSError("/secret")
                return Mock(free=10**12)

            broken_call = (
                patch.object(setup_host.shutil, "disk_usage", side_effect=usage)
                if method == "disk"
                else patch.object(Path, method, call)
            )
            for path in (self.config, self.workflow):
                path.unlink(missing_ok=True)
            self.args.upscale, self.args.tagger = up, tag
            with (
                self.subTest(method=method, kind=kind, up=up, tag=tag),
                self.inspected(),
                patch.object(setup_host, "install_asset"),
                patch.object(setup_host, "install_tagger"),
                broken_call,
            ):
                failures = set(self.apply().failures)
                own = {"upscale_models": "Upscaler", "wd_tagger": "WDTagger"}
                self.assertLessEqual(failures, {own.get(kind)})
                self.assertTrue(self.config.is_file() and self.workflow.is_file())

    def test_a_workflow_that_cannot_be_written_only_stops_the_upscaler(self):
        chosen = self.existing_workspace()
        example = self.project / "examples/text-to-image-hires.json"
        workflow = json.loads(example.read_bytes())
        fill_models(workflow, checkpoint=chosen)
        self.args.upscale = self.args.tagger = True
        real = Path.replace

        def replace_file(path, target):
            if Path(target).name == setup_host.WORKFLOW:
                raise PermissionError("in use")
            return real(path, target)

        for installed, error in itertools.product(
            (True, False), ("read-only", "in use")
        ):
            self.catalog["loaders"]["upscale_models"] = {}
            if installed:
                self.add_upscaler("own.pth")
            self.workflow.unlink(missing_ok=True)
            self.workflow.write_text(json.dumps(workflow))
            blocked = (
                patch.object(Path, "replace", replace_file)
                if error == "in use"
                else patch.object(
                    setup_host.os,
                    "access",
                    side_effect=lambda path, _: path.name != setup_host.WORKFLOW,
                )
            )
            with (
                self.subTest(installed=installed, error=error),
                self.inspected(),
                patch.object(setup_host, "install_asset"),
                patch.object(setup_host, "install_tagger") as tagger,
                blocked,
            ):
                failures = self.apply().failures
                self.assertEqual(set(failures), {"Upscaler"})
                self.assertIn(error, str(failures["Upscaler"]))
                tagger.assert_called_once()
                self.assertEqual(json.loads(self.workflow.read_bytes()), workflow)

    def test_every_console_encoding_can_show_what_setup_does(self):
        self.existing_workspace()
        example = self.project / "examples/text-to-image-hires.json"
        workflow = json.loads(example.read_bytes())
        fill_models(workflow, checkpoint="\u6a21\u578b\U0001f600.safetensors")
        models = self.catalog["loaders"]["checkpoints"]
        for encoding, installed in itertools.product(
            ("ascii", "cp437", "cp932", "cp950", "cp1252", "utf-8"), (True, False)
        ):
            self.workflow.write_text(json.dumps(workflow))
            self.catalog["loaders"]["checkpoints"] = models if installed else {}
            output = io.TextIOWrapper(io.BytesIO(), encoding=encoding)
            with (
                self.subTest(encoding=encoding, installed=installed),
                patch.object(
                    setup_host, "inspect_workspace", return_value=self.inspection()
                ),
                patch.object(setup_host, "install_asset"),
                patch("sys.stdout", output),
            ):
                self.assertEqual(self.apply().failures, {})
                output.flush()
                self.assertIn(b" -> ", output.buffer.getvalue())

    def test_each_disk_is_checked_for_its_own_files(self):
        first, second = self.root / "one", self.root / "two"
        first.mkdir()
        second.mkdir()
        devices, free = {first: 1, second: 2}, {first: 10, second: 100}
        real = Path.stat

        def stat(path, **options):
            if path in devices:
                return Mock(st_dev=readable(devices[path]))
            return real(path, **options)

        def readable(value):
            if value is None:
                raise PermissionError
            return value

        sizes = [(first / "a", 6), (first / "b", 6), (second / "c", 50)]
        with (
            patch.object(Path, "stat", stat),
            patch.object(Path, "exists", lambda path: path in devices),
            patch.object(setup_host, "SPARE_SPACE", 0),
            patch.object(
                setup_host.shutil,
                "disk_usage",
                side_effect=lambda path: Mock(free=readable(free[path])),
            ),
        ):
            with self.assertRaisesRegex(setup_host.SpaceError, str(first)):
                setup_host.check_space(sizes)
            free[first] = 12
            setup_host.check_space(sizes)
            # A disk that cannot be read stops nothing, and the others are still checked.
            for broken in (devices, free):
                with self.subTest(broken="stat" if broken is devices else "usage"):
                    value, broken[second] = broken[second], None
                    setup_host.check_space(sizes)
                    free[first] = 11
                    with self.assertRaises(setup_host.SpaceError):
                        setup_host.check_space(sizes)
                    free[first] = 12
                    broken[second] = value

    def test_broken_model_files_are_not_used_or_replaced(self):
        chosen = self.existing_workspace()
        self.add_upscaler("a-empty.pth", b"")
        self.add_upscaler("b-short.pth", b"PK\x03\x04 half of a file")
        self.add_upscaler("c-short.safetensors", b"\x10")
        self.args.upscale = True
        with (
            self.inspected(),
            patch.object(setup_host, "install_asset") as download,
        ):
            self.apply()
            self.assertEqual(download.call_args.args[0], setup_host.UPSCALER)
            self.workflow.unlink()
            download.reset_mock()
            own = Path(self.catalog["models"]) / "upscale_models"
            own.mkdir(parents=True)
            target = own / setup_host.UPSCALER.name
            target.write_bytes(b"half")
            failures = self.apply().failures
            self.assertIn("is incomplete", str(failures["Upscaler"]))
            download.assert_not_called()
            self.assertEqual(target.read_bytes(), b"half")
            self.assertTrue(self.workflow.is_file())
            # A workflow can name a broken checkpoint too.
            workflow = bot.load_workflow(self.workflow)
            loader = bot.find_node(workflow, "CheckpointLoaderSimple")
            bot.set_widget(loader, "ckpt_name", "short.safetensors")
            self.workflow.write_text(json.dumps(workflow))
            short = self.root / "short.safetensors"
            short.write_bytes((self.root / "shared.safetensors").read_bytes()[:-9])
            loaders = self.catalog["loaders"]["checkpoints"]
            loaders[short.name] = str(short)
            self.apply()
            workflow = bot.load_workflow(self.workflow)
            loader = bot.find_node(workflow, "CheckpointLoaderSimple")
            self.assertEqual(bot.get_widget(loader, "ckpt_name"), chosen)
            # Any complete build is fine, whatever its hash is.
            self.add_upscaler("d-own.pth")
            self.workflow.unlink()
            self.assertEqual(self.apply().failures, {})
        workflow = bot.load_workflow(self.workflow)
        self.assertEqual(bot.upscale_names(workflow), ("d-own.pth",))

    def test_a_tagger_is_found_by_its_node_and_not_by_its_name(self):
        nodes = self.workspace / "custom_nodes"
        folders = [nodes, self.root / "missing"]
        source = (
            setup_host.ROOT / "custom_nodes" / setup_host.NODE_NAME / "__init__.py"
        ).read_text(encoding="utf-8")
        self.add_node("notes/__init__.py", '# node_id="WDTagger"\nTEXT = "WDTagger"\n')
        self.add_node("other/__init__.py", 'node_id = "Other"\nx = "WDTagger"\n')
        self.add_node("wd_tagger.disabled/__init__.py", source)
        self.add_node("no_package/nodes.py", source)
        self.add_node("broken/__init__.py", "def (  # WDTagger")
        self.assertIsNone(setup_host.find_tagger(folders))
        mapping = 'NODE_CLASS_MAPPINGS = {"WDTagger": Tagger}\n'
        for name, text in (
            ("single.py", source),
            ("renamed/__init__.py", source),
            ("mapping/__init__.py", mapping),
            ("assigned/__init__.py", 'NODE_CLASS_MAPPINGS["WDTagger"] = Tagger\n'),
            ("class/__init__.py", "class WDTagger:\n    pass\n"),
            ("id/__init__.py", 'class Node:\n    node_id = "WDTagger"\n'),
            ("package/parts/nodes.py", source),
        ):
            with self.subTest(name=name):
                self.add_node(name, text)
                node = nodes / Path(name).parts[0]
                entry = node
                if node.is_dir():
                    entry = node / "__init__.py"
                    entry.touch()
                self.assertEqual(setup_host.find_tagger(folders), entry)
                # A node that ComfyUI does not load is not installed.
                self.assertIsNone(setup_host.find_tagger(folders, []))
                self.assertEqual(setup_host.find_tagger(folders, [node.name]), entry)
                node.unlink() if node.is_file() else shutil.rmtree(node)
        for name in ("a_copy", setup_host.NODE_NAME, "z_copy"):
            own = self.add_node(f"{name}/__init__.py", source)
            self.assertTrue(setup_host.bundled_tagger(own))
        self.assertEqual(
            setup_host.find_tagger(folders).parent.name, setup_host.NODE_NAME
        )

    def test_another_tagger_keeps_its_own_model_and_packages(self):
        self.existing_workspace()
        self.args.tagger = True
        self.add_node("other/__init__.py", 'NODE_CLASS_MAPPINGS = {"WDTagger": T}\n')
        with (
            self.inspected(),
            patch.object(setup_host, "install_tagger") as tagger,
            patch.object(setup_host, "install_asset") as download,
            patch.object(setup_host.subprocess, "run") as run,
        ):
            self.assertIn("WDTagger workflow", self.apply(preview=True).items)
            self.assertEqual(self.apply().failures, {})
            self.assertEqual(self.apply(preview=True).items, ())
        for call in (tagger, download, run):
            call.assert_not_called()
        self.assertTrue((self.project / setup_host.TAGGER_WORKFLOW).is_file())

    def test_a_tagger_that_cannot_be_installed_does_not_stop_the_base(self):
        self.existing_workspace()
        self.args.tagger = True
        entry = self.add_node(f"{setup_host.NODE_NAME}/__init__.py", "mine = True\n")
        with self.inspected(), patch.object(setup_host, "install_tagger") as tagger:
            for disabled, reason in (
                (False, "has no WDTagger"),
                (True, "flags disable"),
            ):
                self.catalog["disabled_nodes"] = disabled
                for preview in (True, False):
                    error = self.apply(preview=preview).failures["WDTagger"]
                    self.assertIn(reason, str(error))
                self.assertTrue(self.workflow.is_file() and self.config.is_file())
        tagger.assert_not_called()
        self.assertEqual(entry.read_text(), "mine = True\n")

    def test_the_command_fails_if_an_option_is_missing(self):
        failures = {
            "Upscaler": setup_host.SpaceError(self.root, 1),
            "WDTagger": URLError("/secret"),
        }
        result = setup_host.SetupPlan((), {}, failures)
        with (
            patch("sys.argv", ["setup_host.py", "--upscale"]),
            patch.object(setup_host, "HOST_LOCK", self.root / "lock"),
            patch.object(setup_host, "ROOT", self.project),
            patch.object(setup_host, "setup", return_value=result),
            patch.dict(os.environ, clear=True),
            self.assertRaises(SystemExit) as stopped,
        ):
            setup_host.main()
        text = str(stopped.exception)
        self.assertIn("Not installed: Upscaler. Free at least 0.1 GiB", text)
        self.assertIn("Not installed: WDTagger. URLError", text)
        self.assertNotIn("/secret", text)

    def add_environment(self, name, version):
        """Add a fake Python that only tells its version. Without one, it is broken."""
        folder = self.workspace / name
        python = folder / "bin" / "python"
        python.parent.mkdir(parents=True)
        (folder / "mark").write_text("theirs")
        if version != "no python":
            python.write_text(version)
        return folder

    @contextmanager
    def python_versions(self):
        def version(python):
            text = Path(python).read_text()
            return None if text == "broken" else text

        with (
            patch.object(setup_host, "python_version", side_effect=version),
            patch.object(setup_host.platform, "system", return_value="Linux"),
        ):
            yield

    def test_an_unfinished_installation_never_changes_an_environment(self):
        """Every pair of environments, ready or not, in a preview and for real."""
        self.existing_checkpoint()
        marker = self.root / ".ComfyUI.telechant-install.json"
        good = {"3.10.1", "3.13.2", "3.14.0rc1"}
        bad = {"3.15.1", "3.9.6", "broken"}
        versions = (None, "no python", *sorted(good), *sorted(bad))
        for main, other, head, works in itertools.product(
            versions, versions, (setup_host.COMFY_COMMIT, "0" * 40), (True, False)
        ):
            shutil.rmtree(self.workspace, ignore_errors=True)
            for path in (self.config, self.workflow):
                path.unlink(missing_ok=True)
            self.workspace.mkdir()
            (self.workspace / "main.py").touch()
            marker.write_text(
                json.dumps({"commit": setup_host.COMFY_COMMIT, "backend": "cpu"})
            )
            for name, version in ((".venv", main), ("venv", other)):
                if version:
                    self.add_environment(name, version)
            pythons = [
                (name, version)
                for name, version in ((".venv", main), ("venv", other))
                if version in good | bad
            ]
            used = works and head == setup_host.COMFY_COMMIT
            blocked = []
            for name, version in pythons:
                if version in good:
                    break
                blocked.append(name)
            else:
                if main == "no python":
                    blocked.append(".venv")
            installs = []

            def inspect(*args):
                if works or installs:
                    return self.inspection()
                raise RuntimeError("cannot start")

            with (
                self.subTest(main=main, other=other, head=head, works=works),
                self.python_versions(),
                patch.object(setup_host, "inspect_workspace", side_effect=inspect),
                patch.object(
                    setup_host,
                    "git_value",
                    side_effect=lambda _, command, *__: (
                        head if command == "rev-parse" else setup_host.COMFY_SOURCE
                    ),
                ),
                patch.object(
                    setup_host,
                    "install_comfy",
                    side_effect=lambda *args, **_: installs.append(args[2].name),
                ),
                patch("builtins.print"),
            ):
                before = self.files()
                if not used and blocked:
                    for preview in (True, False):
                        with self.assertRaises(setup_host.EnvironmentsError) as raised:
                            self.apply(preview=preview)
                    self.assertEqual(self.files(), before)
                    names = raised.exception.names.split(", ")
                    self.assertEqual([name.split(" ")[0] for name in names], blocked)
                    self.assertNotIn(str(self.root), raised.exception.names)
                    self.assertIn(
                        str(self.workspace / blocked[0]), str(raised.exception)
                    )
                    # Without the folders that it names, the retry works.
                    for name in blocked:
                        shutil.rmtree(self.workspace / name)
                    pythons = [item for item in pythons if item[0] not in blocked]
                    before = self.files()
                self.apply(preview=True)
                self.assertEqual(self.files(), before)
                self.apply()
                after = self.files()
                for path, data in before.items():
                    if path != marker:
                        self.assertEqual(after.get(path), data)
                target = pythons[0][0] if pythons else ".venv"
                self.assertEqual(installs, [] if used else [target])

    @unittest.skipIf(os.name == "nt", "Needs links")
    def test_broken_links_to_environments_are_named(self):
        self.workspace.mkdir()
        (self.workspace / ".venv").symlink_to(self.root / "gone")
        with self.assertRaises(setup_host.EnvironmentsError) as raised:
            setup_host.choose_environment(self.workspace)
        self.assertEqual(raised.exception.names, ".venv")
        self.assertTrue((self.workspace / ".venv").is_symlink())

    def test_the_version_comes_from_the_python_itself(self):
        self.assertEqual(
            setup_host.python_version(sys.executable), platform.python_version()
        )
        for python in (self.root / "gone", self.root):
            self.assertIsNone(setup_host.python_version(python))

    def test_only_a_clear_version_is_used(self):
        for output, expected in (
            ("3.13.2\n", "3.13.2"),
            ("3.14.0rc1\n", "3.14.0rc1"),
            ("3.15.0b2+\n", "3.15.0b2+"),
            ("", None),
            ("\n", None),
            ("loading /secret/file\n3.13.2\n", None),
            ("3.12.0 from /secret\n3.15.1\n", None),
            ("3.13.2\nbye\n", None),
            ("3.13\n", None),
        ):
            result = CompletedProcess([], 0, output)
            with (
                self.subTest(output=output),
                patch.object(setup_host.subprocess, "run", return_value=result),
            ):
                self.assertEqual(setup_host.python_version("python"), expected)

    @unittest.skipIf(os.name == "nt", "Uses the paths of other systems")
    def test_packages_cannot_change_the_version(self):
        """A .pth file of a package runs whenever its Python starts."""
        folder = self.root / "environment"
        setup_host.subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", str(folder)], check=True
        )
        [packages] = folder.glob("lib/python*/site-packages")
        (packages / "noise.pth").write_text("import sys; print('3.12.0 from /secret')")
        python = folder / "bin" / "python"
        noisy = setup_host.subprocess.run(
            [str(python), "-c", ""], capture_output=True, text=True
        )
        self.assertIn("/secret", noisy.stdout)
        self.assertEqual(setup_host.python_version(python), platform.python_version())

    def test_comfyui_is_installed_into_the_chosen_environment(self):
        """This runs comfy-cli itself, and only the programs it starts are fake."""
        fake = self.root / "fake"
        (fake / "uv").mkdir(parents=True)
        (fake / "uv" / "__init__.py").touch()
        (fake / "uv" / "__main__.py").write_text(
            "import os, pathlib, sys\n"
            "folder = pathlib.Path(sys.argv[-1])\n"
            "for name in ('bin/python', 'Scripts/python.exe'):\n"
            "    (folder / name).parent.mkdir(parents=True)\n"
            "    (folder / name).touch()\n"
            "(folder / 'arguments').write_text(' '.join(sys.argv[1:-1]))\n"
            "(folder / 'python').write_text(os.environ['UV_PYTHON_INSTALL_DIR'])\n"
        )
        start, _ = setup_host.INSTALL.split("from comfy_cli.cmdline import app")
        code = start + (
            "from comfy_cli.command import install\n"
            "print(install.ensure_workspace_python(sys.argv[1]))\n"
        )
        environment = setup_host.launch_environment(os.environ)
        for target, others, created in (
            (".venv", (), True),
            (".venv", ("venv",), True),
            (".venv", (".venv", "venv"), False),
            ("venv", ("venv",), False),
        ):
            with self.subTest(target=target, others=others):
                shutil.rmtree(self.workspace, ignore_errors=True)
                self.workspace.mkdir()
                for name in others:
                    for python in ("bin/python", "Scripts/python.exe"):
                        path = self.workspace / name / python
                        path.parent.mkdir(parents=True)
                        path.touch()
                before = self.files()
                folder = self.workspace / target
                result = setup_host.subprocess.run(
                    [
                        *(sys.executable, "-c", code, "config", "3.13"),
                        *(str(folder), str(self.workspace)),
                    ],
                    env={**environment, "PYTHONPATH": str(fake)},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(str(folder), result.stdout.splitlines()[-1])
                after = self.files()
                self.assertEqual({path: after.get(path) for path in before}, before)
                self.assertEqual(len(after) > len(before), created)
                if created:
                    self.assertEqual(
                        (folder / "arguments").read_text(),
                        "venv --no-project --seed --python 3.13",
                    )
                    # A Python that uv downloads is on the disk that setup checked.
                    self.assertEqual(
                        (folder / "python").read_text(),
                        str(self.workspace / ".uv-python"),
                    )

    def test_the_installer_gets_the_version_and_the_environment(self):
        folder = self.workspace / "venv"
        with (
            patch.object(setup_host, "version", return_value=setup_host.CLI_VERSION),
            patch.object(setup_host.subprocess, "run") as run,
            patch.object(setup_host, "git_value", return_value=setup_host.COMFY_COMMIT),
            patch.object(sys, "base_prefix", "/elsewhere"),
        ):
            setup_host.install_comfy(self.workspace, "cpu", folder)
        command = run.call_args.args[0]
        first = command.index(setup_host.INSTALL) + 2
        self.assertEqual(
            command[first : first + 2], [setup_host.ENGINE_PYTHON, str(folder)]
        )

    def test_new_install_platform_choices_are_bounded(self):
        self.assertEqual(setup_host.host_backend("Darwin", "arm64", None), "mac")
        for system, gpu in (
            ("Linux", "amd"),
            ("Linux", "nvidia"),
            ("Windows", "nvidia"),
        ):
            self.assertEqual(setup_host.host_backend(system, "x86_64", gpu), gpu)
        with self.assertRaisesRegex(setup_host.SetupError, "unavailable"):
            setup_host.host_backend("Windows", "x86_64", "amd")

    def test_does_not_choose_safetensors_with_an_unknown_dtype(self):
        chosen = self.existing_checkpoint()
        invalid = self.root / "unknown.safetensors"
        data = (self.root / "shared.safetensors").read_bytes()
        invalid.write_bytes(data.replace(b'"F16"', b'"BAD"', 1))
        self.assertIsNone(setup_host.safetensors_header(invalid))
        self.assertEqual(
            setup_host.choose_checkpoint(
                {
                    **self.catalog["loaders"]["checkpoints"],
                    "a-unknown.safetensors": str(invalid),
                },
                CHECKPOINT_PLACEHOLDER,
            ),
            chosen,
        )

    def test_no_upscaler_bypasses_custom_hires_path_and_preserves_preview(self):
        canvas = bot.load_workflow(
            self.project / "examples" / "text-to-image-hires.json"
        )
        bot.hires_node(canvas, 101)["id"] = 201
        for link in canvas["links"]:
            if link[1] == 101:
                link[1] = 201
        canvas["nodes"].append(
            {
                "id": 101,
                "type": "PreviewImage",
                "inputs": [{"name": "images", "link": 1000}],
            }
        )
        canvas["links"].append([1000, 8, 0, 101, 0, "IMAGE"])
        setup_host.omit_example_hires(canvas)
        self.assertEqual(bot.hires_node(canvas, 101)["type"], "PreviewImage")
        self.assertIn([1000, 8, 0, 101, 0, "IMAGE"], canvas["links"])
        self.assertNotIn(201, {node["id"] for node in canvas["nodes"]})
        self.assertIsNone(bot.hires_node(canvas, bot.HIRES_SWITCH))

    def test_existing_distinct_hires_models_do_not_become_a_global_override(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.existing_checkpoint()
        workflow = bot.load_workflow(
            self.project / "examples" / "text-to-image-hires.json"
        )
        first = bot.hires_node(workflow, 101)
        second = deepcopy(first)
        second["id"] = 202
        first["outputs"][0]["links"] = [15]
        second["outputs"][0]["links"] = [26]
        next(link for link in workflow["links"] if link[0] == 26)[1] = 202
        workflow["nodes"].append(second)
        for node, name in ((first, "first.pth"), (second, "second.pth")):
            bot.set_widget(node, "model_name", name)
            self.add_upscaler(name)
        self.workflow.write_text(json.dumps(workflow))
        self.args.upscale = True
        with (
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ),
            patch.object(setup_host, "install_asset") as download,
            patch("builtins.print"),
        ):
            self.apply()
        download.assert_not_called()
        self.assertEqual(set(dotenv_values(self.config)), {"COMFYUI_DIR"})
        fill_models(workflow, checkpoint="library/shared.safetensors")
        self.assertEqual(bot.load_workflow(self.workflow), workflow)
        with (
            patch.object(bot, "WORKFLOW", self.workflow),
            patch.object(bot, "ROOMS_FILE", self.project / "rooms.json"),
        ):
            group = bot.Bot("", -101, None, None, SimpleQueue())
            active = group.generation_workflow(42)
        self.assertEqual(
            {
                bot.get_widget(node, "model_name")
                for node in setup_host.upscale_loaders(active)
            },
            {"first.pth", "second.pth"},
        )
