import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from argparse import Namespace
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock, patch
from urllib.error import URLError

from dotenv import dotenv_values

import tests  # noqa: F401  Install the test guard.
import bot
import setup_host
from upgrade import REMOVED, upgrade_settings

ASSETS = (setup_host.CHECKPOINT, setup_host.UPSCALER, *setup_host.TAGGER_ASSETS)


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

    def test_edit_to_env_during_installation_is_preserved(self):
        self.existing_workspace()
        original = b"TELEGRAM_BOT_TOKEN=old-token\n"
        edited = b"# user edit\nTELEGRAM_BOT_TOKEN=new-token\n"
        self.config.write_bytes(original)

        def inspect(*args):
            self.config.write_bytes(edited)
            return self.inspection()

        with (
            patch.object(setup_host, "inspect_workspace", side_effect=inspect),
            patch("builtins.print"),
            self.assertRaisesRegex(
                setup_host.SetupError, r"\.env changed during setup.*retry"
            ),
        ):
            self.apply()
        self.assertEqual(self.config.read_bytes(), edited)

    def test_failed_download_can_retry_without_exposing_or_replacing_weights(self):
        data = b"safetensors fixture"
        asset = replace(
            setup_host.CHECKPOINT,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )
        target = self.root / asset.name
        for damaged in (data[:-1], b"!" + data[1:]):
            with (
                self.subTest(bytes_received=len(damaged)),
                patch.object(setup_host, "urlopen", return_value=io.BytesIO(damaged)),
                self.assertRaisesRegex(
                    setup_host.SetupError, f"verification failed: {asset.name}"
                ),
            ):
                setup_host.install_asset(asset, target)
            self.assertEqual(list(self.root.iterdir()), [self.project])

        with patch.object(setup_host, "urlopen", return_value=io.BytesIO(data)):
            setup_host.install_asset(asset, target)
        self.assertEqual(target.read_bytes(), data)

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

    def files(self):
        return {
            path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()
        }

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
