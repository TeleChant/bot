import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from argparse import Namespace
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from queue import SimpleQueue
from subprocess import CompletedProcess
from unittest.mock import patch

from dotenv import dotenv_values, load_dotenv

import bot
import setup_host
from tests.workflows import filled_example
from upgrade import REMOVED, upgrade_settings
from workflow_defaults import CHECKPOINT_PLACEHOLDER, fill_models


class HostSetupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "TeleComfy"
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
        )

    def apply(self, args=None):
        with patch.dict(os.environ, clear=True):
            setup_host.setup(args or self.args, root=self.project)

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
        def install(workspace, backend, *, restore):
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
        self.catalog["loaders"]["upscale_models"]["own.pth"] = str(bad)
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
            self.assertEqual(plan.items, ("Models in the TeleComfy workflow",))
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
            self.assertRaisesRegex(setup_host.SetupError, "changed during setup"),
        ):
            self.apply()
        self.assertEqual(self.workflow.read_text(), "{}")
        self.assertFalse(list(self.project.glob(".telecomfy-*")))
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
                upgrade_settings(self.project, dict(os.environ))
                setup_host.setup(self.args, root=self.project)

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
        with self.assertRaisesRegex(setup_host.SetupError, "not finished"):
            start_and_install({"COMFY_TAG_WORKFLOW": gone})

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
        models = self.catalog["loaders"]["upscale_models"]
        models["here.pth"] = str(self.root / "here.pth")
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
                with self.assertRaisesRegex(setup_host.SetupError, "have: gone.pth"):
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
        models = self.catalog["loaders"]["upscale_models"]
        models["here.pth"] = str(self.root / "here.pth")
        with (
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ),
            patch("builtins.print"),
        ):
            with self.assertRaisesRegex(setup_host.SetupError, "have: gone.pth"):
                self.apply()
            models["gone.pth"] = str(self.root / "gone.pth")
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
            with self.assertRaises(setup_host.AssetVerificationError):
                setup_host.setup(self.args, root=self.project, preview=True)
            with self.assertRaises(setup_host.AssetVerificationError):
                setup_host.setup(self.args, root=self.project)
            self.assertEqual(paths[0].read_bytes(), b"x" * len(local_weights))
            self.assertEqual(self.config.read_bytes(), config)
            download.assert_called_once()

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
            self.catalog["loaders"]["upscale_models"][name] = str(self.root / name)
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
