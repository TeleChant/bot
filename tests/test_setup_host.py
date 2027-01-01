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
from datetime import date
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import Mock, patch
from urllib.error import URLError

from dotenv import dotenv_values

import tests  # noqa: F401  Install the test guard.
from tests.patches import patch_users
from app.comfy import comfy_launch
from app.comfy import models as comfy_models
from app.paths import ASSETS as BUNDLED_ASSETS
from app.setup import assets as model_assets
from app.setup import engine as setup_engine
from app.setup import (
    gpus,
    install_progress,
    install_report,
    setup_host,
    space,
    tagger_node,
)
from app.status import status
from app.translations import LANGUAGES, translate
from app.setup.telegram_setup.host_run import failure_reason
from app.storage.files import SetupError
from app.workflow import canvas as workflow_canvas
from app.workflow import upscale as workflow_upscale
from app.workflow import workflow_defaults

ASSETS = (model_assets.CHECKPOINT, model_assets.UPSCALER, *model_assets.TAGGER_ASSETS)


class HostBackendTest(unittest.TestCase):
    def test_git_requires_absolute_path_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            trusted = root / "system"
            trusted.mkdir()
            name = "git.exe" if os.name == "nt" else "git"
            for folder in (root, trusted):
                candidate = folder / name
                candidate.touch()
                candidate.chmod(0o755)
            with (
                patch.dict(os.environ, {"PATH": "."}),
                patch.object(setup_engine.subprocess, "check_output") as run,
            ):
                with self.assertRaises(FileNotFoundError):
                    setup_engine.git_value(root, "rev-parse", "HEAD", git=())
                run.assert_not_called()
                os.environ["PATH"] = os.pathsep.join((".", str(trusted)))
                run.return_value = "revision\n"
                self.assertEqual(
                    setup_engine.git_value(root, "rev-parse", "HEAD", git=()),
                    "revision",
                )
                self.assertEqual(run.call_args.args[0][0], str(trusted / name))

    def test_backend_override_skips_detection(self):
        with patch.object(gpus, "query_gpus") as scan:
            self.assertEqual(
                setup_engine.host_backend("Windows", "AMD64", "cpu"), "cpu"
            )
            with self.assertRaises(SetupError):
                setup_engine.host_backend("Windows", "AMD64", "amd")
            scan.assert_not_called()


class HostSetupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "TeleChant"
        self.project.mkdir()
        self.asset_root = self.project / "app"
        shutil.copytree(BUNDLED_ASSETS / "examples", self.asset_root / "examples")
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
            space.shutil, "disk_usage", side_effect=lambda _: Mock(free=self.free)
        )
        disk.start()
        self.addCleanup(disk.stop)
        git = patch.object(
            setup_host.portable_git, "system_git", return_value="/fixture/git"
        )
        git.start()
        self.addCleanup(git.stop)

    def apply(self, args=None, *, preview=False, progress=None):
        with patch.dict(os.environ, {"LC_ALL": "en"}, clear=True):
            return setup_host.setup(
                args or self.args,
                root=self.project,
                asset_root=self.asset_root,
                preview=preview,
                progress=progress,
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
                return_value=self.inspection(),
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
        custom = self.asset_root / "examples" / "text-to-image-hires.json"
        shutil.copyfile(custom, self.workflow)
        original = self.workflow.read_bytes()

        with (
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ),
            patch_users((setup_host, tagger_node), "install_asset") as download,
            patch.object(setup_host, "install_comfy") as install,
            patch.object(setup_host, "check_workspace_start") as check,
            patch("builtins.print") as console,
        ):
            self.apply()
            self.apply()
        download.assert_not_called()
        install.assert_not_called()
        check.assert_not_called()
        # Only the example's placeholder changes, in both places that name a model.
        expected = comfy_models.load_workflow(custom)
        loader = workflow_defaults.find_node(expected, "CheckpointLoaderSimple")
        loader["widgets_values"] = [chosen]
        loader["widgets_values_named"]["ckpt_name"] = chosen
        self.assertEqual(comfy_models.load_workflow(self.workflow), expected)
        self.assertEqual(
            [
                file.read_bytes()
                for file in self.project.glob("workflow.old-*.local.json")
            ],
            [original],
        )
        config = dotenv_values(self.config)
        self.assertEqual(set(config), {"TELEGRAM_BOT_TOKEN", "COMFYUI_DIR"})
        self.assertEqual(config["TELEGRAM_BOT_TOKEN"], "fake-local-token")
        self.assertNotIn("fake-local-token", str(console.call_args_list))

    def test_gpu_selection_is_saved_after_confirmation_and_resume_uses_marker(self):
        identifier = "GPU-44f08ea2-3abb-7d35-2ce3-07c08f1658a5"
        replacement = "GPU-55931b17-b7e2-204b-62af-7a76d68d2f5b"
        cards = gpus.GPUResult(
            (
                gpus.GPU("nvidia", "NVIDIA GeForce RTX 3060", id=identifier),
                gpus.GPU("amd", "AMD Radeon", id="GPU-0102030405060708"),
                gpus.GPU("nvidia", "NVIDIA Replacement", id=replacement),
                gpus.GPU(
                    "nvidia", "NVIDIA Unavailable", id="unavailable", reason="failed"
                ),
            )
        )
        self.args.backend = None
        self.args.gpu = identifier
        choice = self.project / gpus.GPU_FILE
        marker = setup_engine.install_marker(self.workspace)
        with (
            patch.object(setup_host.platform, "system", return_value="Linux"),
            patch.object(gpus, "query_gpus", return_value=cards) as query,
            patch.object(setup_host, "confirm") as confirm,
            patch.object(
                setup_host, "install_comfy", side_effect=SetupError("interrupted")
            ) as install,
        ):
            self.apply(preview=True)
            self.assertFalse(choice.exists())
            with self.assertRaisesRegex(SetupError, "interrupted"):
                self.apply()
            confirm.assert_called_once()
            self.assertEqual(gpus.read_choice(self.project).id, identifier)
            receipt = marker.read_bytes()
            self.assertEqual(json.loads(receipt)["backend"], "nvidia")
            install.reset_mock()
            for gpu_id, reason in (
                (cards.cards[1].id, "different type"),
                ("unavailable", "unavailable"),
                ("missing", "unavailable"),
            ):
                with (
                    self.subTest(gpu_id=gpu_id),
                    self.assertRaisesRegex(SetupError, reason),
                ):
                    self.args.gpu = gpu_id
                    self.apply()
                self.assertEqual(marker.read_bytes(), receipt)
                self.assertEqual(gpus.read_choice(self.project).id, identifier)
            install.assert_not_called()

            query.return_value = gpus.GPUResult((cards.cards[2],))
            self.args.gpu = replacement
            previous = choice.read_bytes()
            self.apply(preview=True)
            self.assertEqual(marker.read_bytes(), receipt)
            self.assertEqual(choice.read_bytes(), previous)
            install.assert_not_called()

            confirm.side_effect = SetupError("cancelled")
            with self.assertRaisesRegex(SetupError, "cancelled"):
                self.apply()
            confirm.side_effect = None
            install.assert_not_called()
            self.assertEqual(choice.read_bytes(), previous)
            with self.assertRaisesRegex(SetupError, "interrupted"):
                self.apply()
            self.assertEqual(install.call_args.args[1], "nvidia")
            self.assertEqual(choice.read_bytes(), previous)

            self.workspace.mkdir()
            (self.workspace / "main.py").touch()
            self.existing_checkpoint()

            def check_start(*args, env, **kwargs):
                self.assertEqual(env["CUDA_VISIBLE_DEVICES"], replacement)
                self.assertEqual(choice.read_bytes(), previous)

            with (
                patch.object(
                    setup_host,
                    "git_value",
                    side_effect=[setup_engine.COMFY_SOURCE, setup_engine.COMFY_COMMIT],
                ),
                patch.object(
                    setup_host,
                    "check_workspace_start",
                    side_effect=SetupError("check failed"),
                ) as check,
                self.assertRaisesRegex(SetupError, "check failed"),
            ):
                self.apply()
            self.assertEqual(
                check.call_args.kwargs["env"]["CUDA_VISIBLE_DEVICES"], replacement
            )
            self.assertEqual(choice.read_bytes(), previous)
            for launcher, instruction in (
                ("telechant", "telechant setup"),
                (None, "uv run --locked --no-dev bot.py --setup"),
            ):
                with (
                    self.subTest(launcher=launcher),
                    patch("app.paths.COMMAND", launcher),
                    patch.object(
                        setup_host,
                        "git_value",
                        side_effect=[
                            setup_engine.COMFY_SOURCE,
                            setup_engine.COMFY_COMMIT,
                        ],
                    ),
                    patch.object(
                        setup_host, "check_workspace_start", side_effect=check_start
                    ),
                    patch.object(gpus, "remember_choice", side_effect=PermissionError),
                    patch.object(setup_host, "say") as say,
                    self.inspected(),
                ):
                    self.apply()
                say.assert_any_call(
                    translate("en", "gpu_save_failed_install", command=instruction)
                )
                self.assertEqual(choice.read_bytes(), previous)
                marker.write_bytes(receipt)
            with (
                patch.object(
                    setup_host,
                    "git_value",
                    side_effect=[setup_engine.COMFY_SOURCE, setup_engine.COMFY_COMMIT],
                ),
                patch.object(
                    setup_host, "check_workspace_start", side_effect=check_start
                ),
                self.inspected(),
            ):
                self.apply()
            self.assertEqual(gpus.read_choice(self.project).id, replacement)

    def test_complete_gpu_installs_preserve_configured_workspace_and_env_bytes(self):
        first = gpus.GPU(
            "nvidia", "RTX A", id="GPU-11111111-1111-1111-1111-111111111111"
        )
        second = gpus.GPU(
            "nvidia", "RTX B", id="GPU-22222222-2222-2222-2222-222222222222"
        )
        other = gpus.GPU("amd", "Radeon", id="GPU-0102030405060708")
        self.existing_checkpoint()

        def install(workspace, backend, *args, **kwargs):
            self.assertEqual(backend, "nvidia")
            workspace.mkdir()
            (workspace / "main.py").touch()

        for mode, cards, options in (
            ("auto", (first,), {}),
            ("backend", (first, second), {"backend": "nvidia"}),
            ("gpu", (first, second), {"gpu": second.id}),
            ("menu", (first, second), {"interactive_gpu": True}),
            (
                "telegram",
                (first, other),
                {"gpu_card": first, "gpu_inventory": gpus.GPUResult((first, other))},
            ),
            ("override", (first, other), {}),
            ("new-config", (first,), {"gpu": first.id}),
        ):
            with self.subTest(mode=mode):
                self.workspace = self.root / f"{mode} 工作區"
                args = Namespace(
                    **(
                        vars(self.args)
                        | {"workspace": str(self.workspace), "backend": None}
                        | options
                    )
                )
                text = "# 本機設定\r\nOTHER = '保持原樣'  # comment\r\n"
                if mode != "new-config":
                    text += f'export COMFYUI_DIR = "{self.workspace.as_posix()}"  # 工作區\r\n'
                if mode == "override":
                    text += "CUDA_VISIBLE_DEVICES=0\r\n"
                original = text.encode()
                self.config.write_bytes(original)
                (self.project / gpus.GPU_FILE).unlink(missing_ok=True)
                if mode == "new-config":
                    gpus.remember_choice(
                        self.project, gpus.GPUResult((first, second)), second
                    )
                with (
                    patch.object(setup_host.platform, "system", return_value="Linux"),
                    patch.object(
                        gpus, "query_gpus", return_value=gpus.GPUResult(cards)
                    ),
                    patch.object(
                        setup_host, "choose_install_gpu", return_value=second
                    ) as choose,
                    patch.object(
                        setup_host, "install_comfy", side_effect=install
                    ) as run,
                    patch.object(setup_host, "check_workspace_start"),
                    self.inspected(),
                ):
                    self.apply(args)
                run.assert_called_once()
                self.assertEqual(choose.call_count, int(mode == "menu"))
                self.assertEqual(
                    dotenv_values(self.config)["COMFYUI_DIR"],
                    (
                        str(self.workspace)
                        if mode == "new-config"
                        else self.workspace.as_posix()
                    ),
                )
                if mode == "new-config":
                    self.assertEqual(gpus.read_choice(self.project).id, first.id)
                else:
                    self.assertEqual(self.config.read_bytes(), original)

    def test_env_paths_use_utf8_with_a_windows_default_encoding(self):
        old_path = (self.root / "中文工作區").as_posix()
        new_path = (self.root / "中文 日本語フォルダー").as_posix()
        original = f'COMFYUI_DIR="{old_path}"\n'.encode("utf-8")
        self.config.write_bytes(original)

        def open_with_windows_default(path, *args, encoding=None, **kwargs):
            return open(path, *args, encoding=encoding or "cp1252", **kwargs)

        with patch("dotenv.main.open", open_with_windows_default, create=True):
            values = setup_host.read_settings(self.config, include_environment=False)
            self.assertEqual(values["COMFYUI_DIR"], old_path)
            setup_host.write_env(self.config, original, {"COMFYUI_DIR": new_path})
            values = setup_host.read_settings(self.config, include_environment=False)
            self.assertEqual(values["COMFYUI_DIR"], new_path)
        self.assertIn(new_path.encode("utf-8"), self.config.read_bytes())

    def test_existing_workspace_saves_explicit_gpu_only_for_matching_pytorch(self):
        self.existing_workspace()
        previous = gpus.GPU("amd", "Radeon", id="GPU-0102030405060708")
        card = gpus.GPU(
            "nvidia", "RTX 3060", id="GPU-11111111-1111-1111-1111-111111111111"
        )
        gpus.remember_choice(self.project, gpus.GPUResult((previous, card)), previous)
        path = self.project / gpus.GPU_FILE
        original = path.read_bytes()
        self.args.gpu = card.id
        self.args.backend = None

        def inspect(*args, env, **kwargs):
            self.assertEqual(env["CUDA_VISIBLE_DEVICES"], card.id)
            self.assertNotIn("CUDA_VISIBLE_DEVICES", os.environ)
            self.assertEqual(path.read_bytes(), original)
            return self.inspection()

        def confirm(*args):
            self.assertEqual(path.read_bytes(), original)

        with (
            patch.object(setup_host.platform, "system", return_value="Linux"),
            patch.object(gpus, "query_gpus", return_value=gpus.GPUResult((card,))),
            patch.object(
                setup_host.gpu_selection,
                "installed_backend",
                side_effect=["amd", "nvidia", "nvidia", "nvidia"],
            ),
            patch.object(
                setup_host, "inspect_workspace", side_effect=SetupError("check failed")
            ) as inspection,
            patch.object(
                setup_host, "confirm", side_effect=SetupError("cancelled")
            ) as confirmation,
            patch("builtins.print"),
        ):
            with self.assertRaisesRegex(SetupError, "reinstall"):
                self.apply()
            inspection.assert_not_called()
            self.assertEqual(path.read_bytes(), original)
            with self.assertRaisesRegex(SetupError, "check failed"):
                self.apply()
            self.assertEqual(
                inspection.call_args.kwargs["env"]["CUDA_VISIBLE_DEVICES"], card.id
            )
            confirmation.assert_not_called()
            self.assertEqual(path.read_bytes(), original)
            inspection.side_effect = inspect
            with self.assertRaisesRegex(SetupError, "cancelled"):
                self.apply()
            self.assertEqual(path.read_bytes(), original)
            confirmation.side_effect = confirm
            self.apply()
        self.assertEqual(gpus.read_choice(self.project).id, card.id)

    def test_gpu_reselection_checks_candidate_even_with_running_workspace(self):
        self.existing_workspace()
        previous = gpus.GPU(
            "nvidia", "RTX", id="GPU-22222222-2222-2222-2222-222222222222"
        )
        card = gpus.GPU(
            "nvidia", "RTX 3060", id="GPU-11111111-1111-1111-1111-111111111111"
        )
        inventory = gpus.GPUResult((previous, card))
        path = self.project / gpus.GPU_FILE
        self.args.backend = None
        self.args.yes = False
        environment = self.workspace / ".venv"
        python = environment / "bin/python"
        for name, gpu_id, override, backend, reply, error in (
            ("unavailable", card.id, "", None, "y", "supported GPU"),
            ("wrong backend", card.id, "", "amd", "y", "supported GPU"),
            ("cancelled", card.id, "", "nvidia", "n", "Setup left unchanged"),
            ("confirmed", card.id, "", "nvidia", "y", None),
            ("ordinary setup", None, "", None, "n", "Setup left unchanged"),
            (
                "environment override",
                card.id,
                "CUDA_VISIBLE_DEVICES=0\n",
                None,
                "n",
                "Setup left unchanged",
            ),
            (
                "launch override",
                card.id,
                "COMFY_LAUNCH_ARGS=--cuda-device=0\n",
                None,
                "n",
                "Setup left unchanged",
            ),
        ):
            with self.subTest(name=name):
                gpus.remember_choice(self.project, inventory, previous)
                original_choice = path.read_bytes()
                self.config.write_text("COMFYUI_PORT=28188\n" + override)
                original_env = self.config.read_bytes()
                self.args.gpu = gpu_id

                def run(command, *, env, **kwargs):
                    if command[3] == comfy_launch.PROBE:
                        self.assertEqual(env["CUDA_VISIBLE_DEVICES"], card.id)
                        self.assertEqual(path.read_bytes(), original_choice)
                        return CompletedProcess(
                            [], 0, json.dumps(backend).encode(), b""
                        )
                    self.assertEqual(command[3], setup_engine.CATALOG)
                    return CompletedProcess(
                        [], 0, json.dumps(self.catalog).encode(), b""
                    )

                with (
                    patch.object(setup_host.platform, "system", return_value="Linux"),
                    patch.object(gpus, "query_gpus", return_value=inventory),
                    patch.object(
                        setup_host.gpu_selection,
                        "installed_backend",
                        return_value="nvidia",
                    ),
                    patch.object(
                        setup_engine,
                        "interpreter",
                        return_value=(python, environment, False),
                    ),
                    patch.object(
                        setup_engine, "running_workspace", return_value=True
                    ) as running,
                    patch.object(
                        setup_engine.subprocess, "run", side_effect=run
                    ) as child,
                    patch("builtins.input", return_value=reply) as confirm,
                    patch("builtins.print"),
                ):
                    if error:
                        with self.assertRaisesRegex(SetupError, error):
                            self.apply()
                        self.assertEqual(path.read_bytes(), original_choice)
                        self.assertEqual(self.config.read_bytes(), original_env)
                    else:
                        self.apply()
                        self.assertEqual(gpus.read_choice(self.project).id, card.id)

                commands = [call.args[0][3] for call in child.call_args_list]
                if gpu_id is None or override:
                    running.assert_called_once_with(self.workspace, "28188")
                    self.assertEqual(commands, [setup_engine.CATALOG])
                else:
                    running.assert_not_called()
                    self.assertEqual(commands[0], comfy_launch.PROBE)
                if error == "supported GPU":
                    confirm.assert_not_called()
                    self.assertEqual(commands, [comfy_launch.PROBE])
                else:
                    confirm.assert_called_once()

    def test_interactive_install_reuses_saved_gpu_unless_id_is_explicit(self):
        saved = gpus.GPU("nvidia", "RTX", id="GPU-44f08ea2-3abb-7d35-2ce3-07c08f1658a5")
        other = gpus.GPU("amd", "Radeon", id="GPU-0102030405060708")
        inventory = gpus.GPUResult((saved, other))
        self.args.backend = None
        self.args.interactive_gpu = True
        for gpu_id, card in ((None, saved), (other.id, other)):
            with self.subTest(gpu_id=gpu_id):
                self.args.gpu = gpu_id
                self.args.workspace = str(self.root / card.vendor)
                gpus.remember_choice(self.project, inventory, saved)
                with (
                    patch.object(setup_host.platform, "system", return_value="Linux"),
                    patch.object(gpus, "query_gpus", return_value=inventory),
                    patch.object(setup_host, "choose_install_gpu") as choose,
                    patch.object(setup_host, "confirm"),
                    patch.object(
                        setup_host, "install_comfy", side_effect=SetupError("fixture")
                    ) as install,
                    self.assertRaisesRegex(SetupError, "fixture"),
                ):
                    self.apply()
                choose.assert_not_called()
                self.assertEqual(install.call_args.args[1], card.vendor)
                self.assertTrue(gpus.read_choice(self.project).matches(card))

    def test_gpu_number_menu_warns_and_clears_old_choice_without_blocking_install(self):
        old = gpus.GPU("nvidia", "RTX", id="GPU-44f08ea2-3abb-7d35-2ce3-07c08f1658a5")
        new = gpus.GPU("amd", "Radeon")
        inventory = gpus.GPUResult((gpus.GPU("nvidia", "Replacement RTX"), new))
        self.args.backend = None
        self.args.interactive_gpu = True
        for denied in (False, True):
            with self.subTest(denied=denied):
                self.workspace = self.root / f"workspace-{denied}"
                self.args.workspace = str(self.workspace)
                gpus.remember_choice(self.project, gpus.GPUResult((old, new)), old)
                original_unlink = Path.unlink

                def unlink(path, *args, **kwargs):
                    if denied and path == self.project / gpus.GPU_FILE:
                        raise PermissionError
                    return original_unlink(path, *args, **kwargs)

                with (
                    patch.object(setup_host.platform, "system", return_value="Linux"),
                    patch.object(gpus, "query_gpus", return_value=inventory),
                    patch("builtins.input", return_value="2"),
                    patch("builtins.print"),
                    patch.object(Path, "unlink", autospec=True, side_effect=unlink),
                    patch.object(setup_host, "confirm") as confirm,
                    patch.object(setup_host, "say") as say,
                    status.installing(),
                    patch.object(
                        setup_host, "install_comfy", side_effect=SetupError("fixture")
                    ) as install,
                    self.assertRaisesRegex(SetupError, "fixture"),
                ):
                    self.apply()
                self.assertIn(translate("en", "gpu_no_id"), confirm.call_args.args[0])
                self.assertEqual(install.call_args.args[1], "amd")
                self.assertIsNone(gpus.read_choice(self.project))
                self.assertEqual((self.project / gpus.GPU_FILE).exists(), denied)
                report = install_report.read(self.project)
                self.assertEqual(len(report["gpus"]), 2)
                self.assertFalse(any(card["selected"] for card in report["gpus"]))
                if denied:
                    say.assert_any_call(translate("en", "gpu_clear_failed"))
        with (
            patch.object(setup_host.platform, "system", return_value="Linux"),
            patch.object(setup_host, "confirm"),
            patch.object(
                setup_host, "install_comfy", side_effect=SetupError("fixture")
            ),
            status.installing(),
            self.assertRaisesRegex(SetupError, "fixture"),
        ):
            self.apply(
                Namespace(
                    **(
                        vars(self.args)
                        | {
                            "workspace": str(self.root / "telegram"),
                            "gpu_card": new,
                            "gpu_inventory": inventory,
                        }
                    )
                )
            )
        self.assertFalse(
            any(card["selected"] for card in install_report.read(self.project)["gpus"])
        )

    def test_dotenv_gpu_overrides_reach_startup_and_backend_probe(self):
        device_env = {
            key: str(index) for index, key in enumerate(sorted(gpus.OVERRIDE_ENV))
        }
        self.config.write_text(
            "comfy_launch_args=--default-device=0\n"
            "COMFY_LAUNCH_ARGS=--default-device=1\n"
            "CUDA_VISIBLE_DEVICES=first\n"
            + "".join(f"{key.lower()}={value}\n" for key, value in device_env.items())
            + "HIP_VISIBLE_DEVICES=second\n"
        )
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        setup_engine.install_marker(self.workspace).write_text(
            json.dumps({"commit": setup_engine.COMFY_COMMIT, "backend": "nvidia"})
        )
        card = gpus.GPU("nvidia", "RTX", id="GPU-44f08ea2-3abb-7d35-2ce3-07c08f1658a5")
        gpus.remember_choice(
            self.project, gpus.GPUResult((card, gpus.GPU("amd", "Radeon"))), card
        )
        environment = self.workspace / ".venv"
        python = environment / "bin/python"
        system_env = {"LC_ALL": "en", "CUDA_VISIBLE_DEVICES": "system"}
        with (
            patch.object(setup_host.platform, "system", return_value="Windows"),
            patch.dict(os.environ, system_env, clear=True),
            patch.object(
                setup_host,
                "git_value",
                side_effect=[setup_engine.COMFY_SOURCE, setup_engine.COMFY_COMMIT],
            ),
            patch.object(
                setup_engine, "environments", return_value=[(environment, python)]
            ),
            patch.object(
                setup_engine, "interpreter", return_value=(python, environment, False)
            ),
            patch.object(setup_engine, "running_workspace", return_value=False),
            patch.object(
                setup_engine,
                "run_install_command",
                return_value=CompletedProcess([], 0, b"", b""),
            ) as run,
            patch.object(
                setup_engine.subprocess,
                "run",
                side_effect=[
                    CompletedProcess([], 0, b'"nvidia"\n', b""),
                    RuntimeError("fixture probe done"),
                ],
            ) as probe,
            patch.object(gpus, "query_gpus") as query,
            patch.object(setup_host, "say"),
            self.assertRaisesRegex(RuntimeError, "fixture probe done"),
        ):
            try:
                setup_host.setup(
                    self.args, root=self.project, asset_root=self.asset_root
                )
            finally:
                self.assertEqual(dict(os.environ), system_env)
        expected = device_env | {"CUDA_VISIBLE_DEVICES": "system"}
        for env in (run.call_args.kwargs["env"], probe.call_args_list[0].kwargs["env"]):
            self.assertEqual({key: env[key] for key in expected}, expected)
        self.assertIn("--default-device=0", run.call_args.args[0])
        self.assertNotIn("--default-device=1", run.call_args.args[0])
        query.assert_not_called()

    def test_install_with_device_override_keeps_choice_unless_gpu_is_explicit(self):
        nvidia = gpus.GPU(
            "nvidia", "RTX", id="GPU-44f08ea2-3abb-7d35-2ce3-07c08f1658a5"
        )
        amd = gpus.GPU("amd", "Radeon", id="GPU-0102030405060708")
        result = gpus.GPUResult((nvidia, amd))
        gpus.remember_choice(self.project, result, nvidia)
        self.args.backend = None
        self.args.interactive_gpu = True
        for name, setting, gpu_id in (
            ("auto", "HIP_VISIBLE_DEVICES=0", None),
            ("backend", "COMFY_LAUNCH_ARGS=--cuda-device=0", None),
            ("explicit", "HIP_VISIBLE_DEVICES=0", amd.id),
        ):
            self.config.write_text(setting + "\n")
            self.args.gpu = gpu_id
            self.args.workspace = str(self.root / name)
            with (
                patch.object(setup_host.platform, "system", return_value="Linux"),
                patch.object(gpus, "query_gpus", return_value=result),
                patch.object(
                    setup_host, "choose_install_gpu", return_value=amd
                ) as choose,
                patch.object(setup_host, "confirm") as confirm,
                patch.object(
                    setup_host, "install_comfy", side_effect=SetupError("fixture")
                ) as install,
                status.installing(),
                self.assertRaisesRegex(SetupError, "fixture"),
            ):
                self.apply()
            if name == "backend":
                choose.assert_called_once_with(result, backend_only=True)
            else:
                choose.assert_not_called()
            self.assertIn(translate("en", "gpu_overridden"), confirm.call_args.args[0])
            self.assertEqual(install.call_args.args[1], "amd")
            self.assertEqual(gpus.read_choice(self.project).id, gpu_id or nvidia.id)
            self.assertFalse(
                any(
                    card["selected"]
                    for card in install_report.read(self.project)["gpus"]
                )
            )

    def test_install_report_keeps_timed_steps_when_install_fails_or_is_interrupted(
        self,
    ):
        class Stop(SetupError):
            pass

        for error, result in (
            (Stop("/secret/path"), "failed"),
            (KeyboardInterrupt(), "interrupted"),
        ):
            workspace = self.workspace = self.root / result
            self.args.workspace = str(workspace)

            def install(*args, progress, **kwargs):
                tracker = status.installation
                tracker.update("source", downloaded=1024, at=100)
                tracker.finish_step("finished", 112.5)
                tracker.update("torch", downloaded=0, at=114)
                raise error

            with (
                patch.object(setup_host, "install_comfy", side_effect=install),
                patch.object(setup_host, "confirm"),
                status.installing(),
                self.assertRaises(type(error)),
                patch("app.setup.install_progress.monotonic", return_value=120),
            ):
                self.apply()
            report = install_report.read(self.project)
            self.assertEqual(report["backend"], "cpu")
            self.assertEqual(report["result"], result)
            self.assertEqual(
                report["steps"],
                [
                    {
                        "step": "source",
                        "seconds": 12.5,
                        "result": "finished",
                        "downloaded": 1024,
                    },
                    {"step": "torch", "seconds": 6.0, "result": result},
                ],
            )
            self.assertNotIn(
                "/secret", (self.project / install_report.FILE).read_text()
            )

    def test_startup_check_records_only_comfy_reported_device(self):
        env = self.workspace / ".venv"
        cpu = b"\x1b[32m[INFO]\x1b[0m Device: cpu\n"
        nvidia = b"\x1b[32m[INFO]\x1b[0m Device: cuda:0 NVIDIA GeForce RTX 3060 : cudaMallocAsync\n"
        for devices, expected in (
            (cpu, "cpu"),
            (nvidia, "NVIDIA GeForce RTX 3060"),
            (nvidia + cpu, "NVIDIA GeForce RTX 3060"),
            (cpu + nvidia, "cpu"),
        ):
            with (
                self.subTest(devices=devices),
                status.installing() as tracker,
                patch.object(
                    setup_engine, "environments", return_value=[(env, env / "python")]
                ),
                patch.object(
                    setup_engine,
                    "run_install_command",
                    return_value=CompletedProcess(
                        [], 0, b"ignored /fixture/path\n", devices
                    ),
                ),
            ):
                tracker.report = install_report.Report(
                    self.project, "0.2.0b2", "0.50.0"
                )
                tracker.update("check")
                setup_engine.check_workspace_start(self.workspace, ())
                tracker.finish_report("finished")
            report = install_report.read(self.project)
            self.assertEqual(report["device"], expected)
            self.assertEqual(report["steps"][0]["result"], "finished")
            self.assertNotIn(
                "fixture", (self.project / install_report.FILE).read_text()
            )

    def test_report_omits_empty_downloads_and_formats_backend_names(self):
        report = install_report.Report(self.project, "0.2.0b2", "0.50.0")
        step = {"step": "torch", "seconds": 2.5, "result": "finished"}
        report.steps = [step, {**step, "downloaded": 0}]
        path = self.project / install_report.FILE
        for code, label in (
            ("nvidia", "NVIDIA"),
            ("amd", "AMD"),
            ("mac", "Mac"),
            ("cpu", "CPU"),
        ):
            with self.subTest(backend=code):
                report.header["backend"] = code
                report.save("finished")
                saved = json.loads(path.read_text())
                self.assertEqual(saved["backend"], code)
                self.assertEqual(saved["steps"], [step, step])
                self.assertIn(f" · {label} · ", install_report.summary(saved, "en"))

        # Reports written by earlier versions may still contain a zero sample.
        saved["steps"][0]["downloaded"] = 0
        path.write_text(json.dumps(saved))
        self.assertEqual(install_report.read(self.project)["steps"], [step, step])
        for language in LANGUAGES:
            self.assertNotIn("MiB", install_report.summary(saved, language))

    def test_stalled_installer_refreshes_report_and_reader_detects_interruption(self):
        now = 0.0

        def sleep(seconds):
            nonlocal now
            now += seconds

        with (
            patch.object(install_progress, "monotonic", lambda: now),
            patch.object(setup_engine, "monotonic", lambda: now),
            patch.object(setup_engine, "sleep", sleep),
            patch.object(install_report, "time", lambda: 10000 + now),
            status.installing() as tracker,
        ):
            tracker.report = install_report.Report(self.project, "0.2.0b2", "0.50.0")
            tracker.update("check")
            self.assertFalse(setup_engine.poll_installer(Mock(poll=lambda: None), 7))
            saved = install_report.read(self.project)
            self.assertGreaterEqual(saved["steps"][0]["seconds"], 5)
            self.assertIn("7.0 s · In progress", install_report.summary(saved, "en"))
            now = 4
            self.assertIn("5.0 s · In progress", install_report.summary(saved, "en"))
            now = saved["updated_at"] - 10000 + 90
            self.assertIn("95.0 s · In progress", install_report.summary(saved, "en"))
            for age, minutes in (
                (91, 1),
                (120, 2),
                (86401, None),
            ):
                now = saved["updated_at"] - 10000 + age
                for lang in LANGUAGES:
                    text = install_report.summary(saved, lang)
                    self.assertIn(translate(lang, "report_interrupted"), text)
                    self.assertIn(
                        translate(lang, "report_seconds", seconds="5.0"), text
                    )
                    when = (
                        translate(lang, "report_minutes_ago", minutes=minutes)
                        if minutes is not None
                        else date.fromtimestamp(saved["updated_at"]).isoformat()
                    )
                    self.assertIn(
                        translate(lang, "report_last_updated", when=when), text
                    )

            with patch.object(
                install_report, "write_json", side_effect=OSError
            ) as write:
                tracker.refresh_report(now)
                tracker.refresh_report(now + 1)
                write.assert_called_once()
            self.assertEqual(install_report.read(self.project), saved)

    def test_model_progress_refreshes_report_at_the_interval(self):
        now = 0
        model = model_assets.CHECKPOINT
        with (
            patch.object(install_progress, "monotonic", lambda: now),
            patch.object(install_report, "time", lambda: 10000 + now),
            status.installing() as tracker,
            status.doing("download", model.name),
        ):
            tracker.report = install_report.Report(self.project, "0.2.0b2", "0.50.0")
            tracker.update("model", 0, model.size, model.name)
            now = 4
            status.progress(1024, model.size)
            self.assertNotIn(
                "downloaded", install_report.read(self.project)["steps"][0]
            )
            now = 5
            status.progress(2048, model.size)
            saved = install_report.read(self.project)
            self.assertEqual(saved["updated_at"], 10005)
            self.assertEqual(saved["steps"][0]["downloaded"], 2048)
            self.assertEqual(saved["steps"][0]["seconds"], 5)

    def test_preview_carries_other_cards_only_for_an_automatic_single_choice(self):
        usable = gpus.GPU("nvidia", "RTX 3060")
        other = gpus.GPU("nvidia", "RTX 4090")
        unavailable = (
            gpus.GPU("amd", "Radeon 780M", reason="amd_windows"),
            gpus.GPU("intel", "UHD 770", reason="intel"),
            gpus.GPU("nvidia", "RTX A2000", reason="failed"),
            gpus.GPU("nvidia", "RTX A4000", reason="driver"),
        )
        self.args.backend = None
        with (
            patch.object(setup_host.platform, "system", return_value="Windows"),
            patch.object(gpus, "query_gpus") as query,
        ):
            query.return_value = gpus.GPUResult((usable, *unavailable))
            plan = self.apply(preview=True)
            self.assertEqual(plan.gpu_unavailable, unavailable[:3])
            self.assertEqual(plan, replace(plan, gpu_unavailable=()))
            query.return_value = gpus.GPUResult((usable,))
            self.assertFalse(self.apply(preview=True).gpu_unavailable)
            self.args.gpu_card = usable
            self.args.gpu_inventory = gpus.GPUResult((usable, other, *unavailable))
            self.assertFalse(self.apply(preview=True).gpu_unavailable)

    def test_report_keeps_home_name_when_getuser_cannot_import_pwd(self):
        with (
            patch.dict(os.environ, clear=True),
            patch.object(
                install_report.getpass,
                "getuser",
                side_effect=ModuleNotFoundError("pwd"),
            ),
            patch.object(Path, "home", return_value=self.root / "home-user"),
        ):
            self.assertEqual(install_report.private_words(), ("home-user",))

    def test_report_schema_redacts_names_both_when_written_and_when_read(self):
        data = self.project
        token = "123456789:abc_ABC-abcdef123456789"
        identifier = "GPU-44f08ea2-3abb-7d35-2ce3-07c08f1658a5"
        with patch.object(
            install_report, "private_words", return_value=("private-user",)
        ):
            report = install_report.Report(data, "0.2.0b2", "0.50.0")
            card = gpus.GPU("nvidia", "RTX 3060", 12 * gpus.GIB, identifier)
            report.cards = (
                card,
                gpus.GPU("amd", "/home/private-user/hidden"),
                gpus.GPU("intel", token, reason="intel"),
            )
            report.selected = card
            report.device = install_report.device_from_output(
                "Other line ignored\n\x1b[32m[INFO]\x1b[0m Device: cuda:0 NVIDIA GeForce RTX 3060 : cudaMallocAsync\n"
            )
            report.steps = [{"step": "check", "seconds": 25.5, "result": "finished"}]
            report.save("finished")
            path = data / install_report.FILE
            raw = path.read_text()
            for private in ("private-user", identifier, token, "/home"):
                self.assertNotIn(private, raw)
            index = json.loads(raw)
            self.assertEqual(
                set(index),
                {
                    "telechant",
                    "comfyui",
                    "system",
                    "python",
                    "backend",
                    "result",
                    "gpus",
                    "steps",
                    "updated_at",
                    "device",
                },
            )
            self.assertEqual(
                index["gpus"][0],
                {"name": "NVIDIA RTX 3060", "selected": True, "memory": 12 * gpus.GIB},
            )
            for lang in LANGUAGES:
                display = install_report.summary(install_report.read(data), lang)
                self.assertIn(
                    translate(lang, "report_device", name="NVIDIA GeForce RTX 3060"),
                    display,
                )
                self.assertIn(translate(lang, "report_finished"), display)
                self.assertEqual(
                    display.splitlines()[0], translate(lang, "report_title")
                )
                self.assertNotIn("MiB", display)
            for private in (
                "private-user",
                "/home/hidden",
                token,
                identifier,
                "x" * 121,
            ):
                index["device"] = private
                path.write_text(json.dumps(index))
                self.assertEqual(install_report.read(data)["device"], "…")
            index["steps"][0]["downloaded"] = "/home/user"
            path.write_text(json.dumps(index))
            self.assertIsNone(install_report.read(data))
            index["steps"][0].pop("downloaded")
            for invalid in (None, True, float("inf"), -1, "10000"):
                index["updated_at"] = invalid
                path.write_text(json.dumps(index))
                self.assertIsNone(install_report.read(data))
            del index["updated_at"]
            path.write_text(json.dumps(index))
            self.assertIsNone(install_report.read(data))
            path.write_bytes(b"{invalid")
            self.assertIsNone(install_report.read(data))
            with patch.object(
                install_report, "write_json", side_effect=OSError("disk full")
            ):
                report.save("finished")
            self.assertEqual(path.read_bytes(), b"{invalid")

    def test_fresh_install_can_prepare_first_workflow_without_hires(self):
        def install(workspace, backend, environment, *, restore):
            self.assertEqual(workspace, self.workspace)
            self.assertEqual(backend, "cpu")
            self.assertFalse(restore)
            workspace.mkdir()
            (workspace / "main.py").touch()

        def download(asset, path):
            self.assertEqual(asset, model_assets.CHECKPOINT)
            self.assertEqual(
                path, Path(self.catalog["models"]) / "checkpoints" / asset.name
            )

        progress = Mock()
        with (
            patch.object(setup_host, "install_comfy", side_effect=install),
            patch.object(setup_host, "check_workspace_start") as check,
            patch.object(setup_host, "system_language", return_value="en"),
            patch.object(
                setup_host, "inspect_workspace", return_value=self.inspection()
            ) as inspect,
            patch_users(
                (setup_host, tagger_node), "install_asset", side_effect=download
            ) as assets,
            patch("builtins.print") as console,
        ):
            plan = self.apply(preview=True)
            self.assertEqual(
                plan.engine,
                (setup_engine.COMFY_VERSION, "cpu", setup_engine.ENGINE_SPACE["cpu"]),
            )
            engine = f"ComfyUI v{setup_engine.COMFY_VERSION} (cpu; about 4.0 GiB of disk space)"
            self.assertEqual(plan.base[0], engine)
            self.apply(progress=progress)
        self.assertTrue(
            any(
                f"Install official {engine}" in call.args[0]
                for call in console.call_args_list
            )
        )
        check.assert_called_once_with(self.workspace, ["--cpu"], data=self.project)
        self.assertIn((("setup_startup_check",), {}), progress.call_args_list)
        self.assertTrue(
            any("Ctrl+C" in call.args[0] for call in console.call_args_list)
        )
        assets.assert_called_once()
        self.assertIn("--cpu", inspect.call_args.args[1])
        config = dotenv_values(self.config)
        self.assertIn("--cpu", config["COMFY_LAUNCH_ARGS"])
        workflow = comfy_models.load_workflow(self.workflow)
        self.assertIsNone(
            workflow_canvas.hires_node(workflow, workflow_canvas.HIRES_SWITCH)
        )
        self.assertEqual(
            workflow_defaults.get_widget(
                workflow_defaults.find_node(workflow, "CheckpointLoaderSimple"),
                "ckpt_name",
            ),
            model_assets.CHECKPOINT.name,
        )
        image_link = workflow_defaults.find_node(workflow, "ImageScale")["inputs"][0][
            "link"
        ]
        self.assertEqual(
            next(link for link in workflow["links"] if link[0] == image_link)[1], 8
        )

    def unfinished_workspace(self):
        self.existing_workspace()
        marker = setup_engine.install_marker(self.workspace)
        marker.write_text(
            json.dumps({"commit": setup_engine.COMFY_COMMIT, "backend": "cpu"})
        )
        return marker

    def test_unfinished_workspace_rebuilds_after_failed_start(self):
        marker = self.unfinished_workspace()
        venv = self.workspace / ".venv"
        binary = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        keep = [
            self.workspace / name / "keep"
            for name in (
                "venv",
                ".uv-python",
                "models",
                "input",
                "output",
                "custom_nodes",
            )
        ]
        for file in keep:
            file.parent.mkdir()
            file.touch()

        def install(workspace, backend, environment, *, restore):
            self.assertEqual(
                (workspace, backend, environment, restore),
                (self.workspace, "cpu", venv, True),
            )
            self.assertFalse(venv.exists())
            binary.parent.mkdir(parents=True)
            binary.touch()

        for error in (
            b"ModuleNotFoundError: No module named 'torch'",
            b"ModuleNotFoundError: No module named 'torch._strobelight'",
            b"ModuleNotFoundError: No module named 'aiohttp'",
            b"ImportError: DLL load failed while importing _C",
            b"OSError: libtorch.so: cannot open shared object file",
            b"OSError: libtorch.so: file too short",
            b"OSError: libtorch.so: invalid ELF header",
            b"WARNING IMPORT FAILED: comfy_extras.nodes_canny",
            None,
            b"ImportError: still broken",
        ):
            with self.subTest(error=error):
                marker.write_text(
                    json.dumps({"commit": setup_engine.COMFY_COMMIT, "backend": "cpu"})
                )
                binary.parent.mkdir(parents=True, exist_ok=True)
                if error is None:
                    binary.unlink(missing_ok=True)
                else:
                    binary.touch()
                dist_info = venv / "torch-1.dist-info"
                dist_info.mkdir()
                failed = CompletedProcess(
                    [], 0 if (error or b"").startswith(b"WARNING") else 1, b"", error
                )
                good = CompletedProcess([], 0, b"", b"")
                final = failed if b"still broken" in (error or b"") else good
                checks = [final] if error is None else [failed, final]
                with (
                    self.inspected(),
                    patch.object(
                        setup_host,
                        "git_value",
                        side_effect=[
                            setup_engine.COMFY_SOURCE,
                            setup_engine.COMFY_COMMIT,
                        ],
                    ),
                    patch.object(
                        setup_host, "install_comfy", side_effect=install
                    ) as reinstall,
                    patch.object(
                        setup_engine, "run_install_command", side_effect=checks
                    ) as run,
                ):
                    if final is failed:
                        with self.assertRaisesRegex(
                            SetupError, "startup check failed.*still broken"
                        ):
                            self.apply()
                    else:
                        self.apply()
                self.assertEqual(marker.exists(), final is failed)
                self.assertFalse(dist_info.exists())
                self.assertTrue(all(file.is_file() for file in keep))
                reinstall.assert_called_once()
                self.assertEqual(run.call_count, len(checks))
                for call in run.call_args_list:
                    self.assertEqual(call.args[0][0], str(binary))
                    for flag in (
                        "--cpu",
                        "--quick-test-for-ci",
                        "--disable-all-custom-nodes",
                        "--disable-auto-launch",
                        "--offline",
                    ):
                        self.assertIn(flag, call.args[0])
                    self.assertEqual(call.kwargs["timeout"], 600)

    def test_unfinished_workspace_inconclusive_check_preserves_environment(self):
        marker = self.unfinished_workspace()
        venv = self.workspace / ".venv"
        binary = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"existing environment")
        previous = marker.read_bytes()
        for outcome, error, detail in (
            (
                TimeoutExpired([], 600),
                SetupError,
                "computer may be slow.*Run setup again",
            ),
            (PermissionError("launch blocked"), SetupError, "launch blocked"),
            (
                CompletedProcess([], -9, b"", b"IMPORT FAILED: old warning"),
                SetupError,
                "exit -9",
            ),
            (
                CompletedProcess([], 1, b"", b"RuntimeError: no GPU"),
                SetupError,
                "no GPU",
            ),
            (KeyboardInterrupt(), KeyboardInterrupt, ""),
        ):
            with (
                self.subTest(outcome=outcome),
                self.inspected(),
                patch.object(setup_engine, "system_language", return_value="en"),
                patch.object(
                    setup_host,
                    "git_value",
                    side_effect=[
                        setup_engine.COMFY_SOURCE,
                        setup_engine.COMFY_COMMIT,
                    ]
                    * 2,
                ),
                patch.object(
                    setup_engine,
                    "run_install_command",
                    side_effect=[
                        outcome,
                        CompletedProcess([], 0, b"", b""),
                    ],
                ) as run,
                patch.object(setup_host, "install_comfy") as install,
            ):
                with self.assertRaisesRegex(error, detail):
                    self.apply()
                self.assertEqual(marker.read_bytes(), previous)
                self.assertEqual(binary.read_bytes(), b"existing environment")
                self.apply()
                install.assert_not_called()
                self.assertEqual(run.call_count, 2)
                self.assertEqual(run.call_args.kwargs["timeout"], 600)
            marker.write_bytes(previous)

    def test_inconclusive_startup_retry_hint_stays_out_of_telegram(self):
        venv = self.workspace / ".venv"
        venv.mkdir(parents=True)
        for language, ending in (
            ("en", "Your images and models will be unaffected."),
            ("zh-Hant", "圖片與模型不會受影響。"),
            ("zh-Hans", "图片和模型不会受到影响。"),
            ("ja", "画像やモデルには影響しません。"),
        ):
            with (
                self.subTest(language=language),
                patch.object(setup_engine, "system_language", return_value=language),
                patch.object(
                    setup_engine, "environments", return_value=[(venv, venv / "python")]
                ),
                patch.object(
                    setup_engine,
                    "run_install_command",
                    side_effect=PermissionError("launch blocked"),
                ),
                self.assertRaises(SetupError) as failure,
            ):
                setup_engine.check_workspace_start(self.workspace, ())
            reason, hint = str(failure.exception).splitlines()
            self.assertIn("launch blocked", reason)
            self.assertIn(str(venv), hint)
            self.assertTrue(hint.endswith(ending))
            self.assertEqual(failure_reason(failure.exception), ("setup_failed", {}))

    def test_unfinished_workspace_never_removes_linked_environment(self):
        marker = self.unfinished_workspace()
        target = self.root / "someone-elses-venv"
        target.mkdir()
        (target / "keep").touch()
        link = self.workspace / ".venv"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("Directory symlinks are unavailable.")
        with (
            patch.object(
                setup_host,
                "git_value",
                side_effect=[
                    setup_engine.COMFY_SOURCE,
                    setup_engine.COMFY_COMMIT,
                ],
            ),
            patch.object(setup_host, "check_workspace_start") as check,
            self.assertRaisesRegex(SetupError, r"\.venv.*link.*Move it aside"),
        ):
            self.apply()
        check.assert_not_called()
        self.assertTrue(
            marker.is_file() and link.is_symlink() and (target / "keep").is_file()
        )

    def test_restart_after_interrupted_checkout_or_after_successful_engine_install(
        self,
    ):
        marker = self.unfinished_workspace()
        for has_main in (False, True):
            with self.subTest(has_main=has_main):
                marker.write_text(
                    json.dumps({"commit": setup_engine.COMFY_COMMIT, "backend": "cpu"})
                )
                main = self.workspace / "main.py"
                if not has_main:
                    main.unlink()
                with (
                    self.inspected(),
                    patch.object(
                        setup_host,
                        "git_value",
                        side_effect=[
                            setup_engine.COMFY_SOURCE,
                            setup_engine.COMFY_COMMIT,
                        ],
                    ),
                    patch.object(setup_host, "check_workspace_start") as check,
                    patch.object(
                        setup_host,
                        "install_comfy",
                        side_effect=lambda *a, **k: main.touch(),
                    ) as install,
                ):
                    self.apply()
                check.assert_called_once()
                self.assertEqual(check.call_args.args[0], self.workspace)
                self.assertIn("--cpu", check.call_args.args[1])
                self.assertEqual(install.call_count, int(not has_main))
                if not has_main:
                    self.assertTrue(install.call_args.kwargs["restore"])
                self.assertFalse(marker.exists())

    def test_edit_to_env_during_installation_is_preserved(self):
        self.existing_workspace()
        original = b"TELEGRAM_BOT_TOKEN=old-token\n"
        edited = b"# user edit\nTELEGRAM_BOT_TOKEN=new-token\n"
        self.config.write_bytes(original)

        def inspect(*args, **kwargs):
            self.config.write_bytes(edited)
            return self.inspection()

        with (
            patch.object(setup_host, "inspect_workspace", side_effect=inspect),
            patch("builtins.print"),
            self.assertRaisesRegex(SetupError, r"\.env changed during setup.*retry"),
        ):
            self.apply()
        self.assertEqual(self.config.read_bytes(), edited)

    def test_failed_download_can_retry_without_exposing_or_replacing_weights(self):
        data = b"safetensors fixture"
        asset = replace(
            model_assets.CHECKPOINT,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )
        target = self.root / asset.name
        for damaged in (data[:-1], b"!" + data[1:]):
            with (
                self.subTest(bytes_received=len(damaged)),
                patch.object(model_assets, "urlopen", return_value=io.BytesIO(damaged)),
                self.assertRaisesRegex(
                    SetupError, f"verification failed: {asset.name}"
                ),
            ):
                model_assets.install_asset(asset, target)
            self.assertEqual(list(self.root.iterdir()), [self.project])

        with patch.object(model_assets, "urlopen", return_value=io.BytesIO(data)):
            model_assets.install_asset(asset, target)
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
            patch_users((setup_host, tagger_node), "install_asset") as download,
            patch.object(setup_host, "install_tagger") as tagger,
            patch("builtins.print"),
        ):
            self.apply()
        self.assertEqual(download.call_args.args[0], model_assets.UPSCALER)
        self.assertEqual(
            [asset for asset, _ in tagger.call_args.args[1]],
            list(model_assets.TAGGER_ASSETS),
        )
        self.assertEqual(set(dotenv_values(self.config)), {"COMFYUI_DIR"})
        self.assertTrue((self.project / workflow_defaults.TAGGER_WORKFLOW).is_file())
        workflow = comfy_models.load_workflow(self.workflow)
        self.assertEqual(
            workflow_defaults.get_widget(
                workflow_canvas.hires_node(workflow, 101), "model_name"
            ),
            model_assets.UPSCALER.name,
        )

    def test_tagger_setup_verifies_existing_assets_and_preserves_custom_configuration(
        self,
    ):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.existing_checkpoint()
        self.args.tagger = True
        shutil.copytree(
            BUNDLED_ASSETS / "custom_nodes", self.asset_root / "custom_nodes"
        )
        custom_tagger = self.project / workflow_defaults.TAGGER_WORKFLOW
        custom_tagger.write_text('{"existing": true}')
        self.config.write_text("TELEGRAM_BOT_TOKEN=synthetic-local-token\n")
        data = (b"pinned upstream weights", b"name,category\nexample,0\n")
        local_weights = b"compatible locally saved weights"
        assets = tuple(
            replace(
                asset, size=len(contents), sha256=hashlib.sha256(contents).hexdigest()
            )
            for asset, contents in zip(model_assets.TAGGER_ASSETS, data)
        )
        paths = [
            Path(self.catalog["models"]) / asset.kind / asset.name for asset in assets
        ]
        node = self.workspace / "custom_nodes" / tagger_node.NODE_NAME / "__init__.py"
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
                model_assets, "urlopen", return_value=io.BytesIO(data[1])
            ) as download,
            patch.object(tagger_node.subprocess, "run", side_effect=run_probe),
            patch.object(tagger_node, "os", wraps=os) as windows,
            patch.object(Path, "symlink_to", side_effect=AssertionError("symlink")),
            patch.dict(os.environ, clear=True),
            patch("builtins.print"),
        ):
            windows.name = "nt"
            plan = setup_host.setup(
                self.args, root=self.project, asset_root=self.asset_root, preview=True
            )
            self.assertNotIn(model_assets.asset_label(assets[0]), plan.items)
            self.assertIn(model_assets.asset_label(assets[1]), plan.items)
            setup_host.setup(self.args, root=self.project, asset_root=self.asset_root)
            download.assert_called_once_with(assets[1].url, timeout=60)
            self.assertEqual(
                node.read_bytes(),
                (
                    self.asset_root
                    / "custom_nodes"
                    / tagger_node.NODE_NAME
                    / "__init__.py"
                ).read_bytes(),
            )
            self.assertFalse(node.is_symlink())
            self.assertEqual(paths[1].read_bytes(), data[1])
            self.catalog.update(disabled_nodes=True, whitelist=[node.parent.name])
            complete = setup_host.setup(
                self.args, root=self.project, asset_root=self.asset_root, preview=True
            )
            self.assertEqual(complete.items, ())
            ready = setup_host.setup(
                self.args, root=self.project, asset_root=self.asset_root
            )
            self.assertEqual(ready.failures, {})
            self.assertEqual(list(node.parent.parent.iterdir()), [node.parent])
            self.assertEqual(
                dotenv_values(self.config)["TELEGRAM_BOT_TOKEN"],
                "synthetic-local-token",
            )
            self.assertEqual(custom_tagger.read_text(), '{"existing": true}')

            self.assertEqual(paths[0].read_bytes(), local_weights)
            paths[0].write_bytes(b"x" * len(local_weights))
            config = self.config.read_bytes()
            for preview in (True, False):
                result = setup_host.setup(
                    self.args,
                    root=self.project,
                    asset_root=self.asset_root,
                    preview=preview,
                )
                self.assertEqual(result.items, ())
                self.assertIsInstance(
                    result.failures["WDTagger"], model_assets.AssetVerificationError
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
                raise model_assets.AssetVerificationError("bad node")

        with (
            self.inspected(),
            patch_users(
                (setup_host, tagger_node), "install_asset", side_effect=download
            ) as assets,
            patch.object(setup_host, "install_tagger", side_effect=install) as tagger,
        ):
            self.assertEqual(set(self.apply().failures), broken)
            workflow = comfy_models.load_workflow(self.workflow)
            loader = workflow_defaults.find_node(workflow, "CheckpointLoaderSimple")
            self.assertEqual(workflow_defaults.get_widget(loader, "ckpt_name"), chosen)
            self.assertIsNone(
                workflow_canvas.hires_node(workflow, workflow_canvas.HIRES_SWITCH)
            )
            self.assertFalse(
                (self.project / workflow_defaults.TAGGER_WORKFLOW).exists()
            )
            broken.remove("Upscaler")
            self.assertEqual(set(self.apply().failures), {"WDTagger"})
            # The retry gives the same workflow as an installation without a failure.
            workflow = comfy_models.load_workflow(self.workflow)
            self.assertEqual(
                workflow_upscale.upscale_names(workflow), (model_assets.UPSCALER.name,)
            )
            self.assertIsNotNone(
                workflow_canvas.hires_node(workflow, workflow_canvas.HIRES_SWITCH)
            )
            broken.clear()
            self.assertEqual(self.apply().failures, {})
        self.assertEqual((assets.call_count, tagger.call_count), (2, 3))
        self.assertTrue((self.project / workflow_defaults.TAGGER_WORKFLOW).is_file())

    def test_too_little_space_stops_only_what_does_not_fit(self):
        self.workspace.mkdir()
        (self.workspace / "main.py").touch()
        self.args.upscale = self.args.tagger = True

        def needed(*assets):
            size = sum(asset.size for asset in assets)
            return size + min(space.SPARE_SPACE, size // 10)

        base = needed(model_assets.CHECKPOINT)
        both = needed(model_assets.CHECKPOINT, model_assets.UPSCALER)
        one = needed(model_assets.CHECKPOINT, *model_assets.TAGGER_ASSETS)
        every = needed(
            model_assets.CHECKPOINT, model_assets.UPSCALER, *model_assets.TAGGER_ASSETS
        )
        with (
            self.inspected(),
            patch_users((setup_host, tagger_node), "install_asset") as download,
            patch.object(setup_host, "install_tagger") as node,
        ):
            self.free = base - 1
            for preview in (True, False):
                with self.assertRaises(space.SpaceError) as raised:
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
                    for asset in (model_assets.UPSCALER, *model_assets.TAGGER_ASSETS):
                        option = (
                            "Upscaler" if asset is model_assets.UPSCALER else "WDTagger"
                        )
                        self.assertEqual(
                            model_assets.asset_label(asset) in plan.items,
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
        engine = setup_engine.ENGINE_SPACE["cpu"] + space.GIB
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
                json.dumps({"commit": setup_engine.COMFY_COMMIT, "backend": "cpu"})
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
                patch_users(
                    (setup_host, setup_engine),
                    "git_value",
                    return_value=setup_engine.COMFY_SOURCE,
                ),
            ):
                self.free = engine
                if failed is None:
                    with self.assertRaises(space.SpaceError):
                        self.apply(preview=True)
                    self.free += model_assets.CHECKPOINT.size
                    plan = self.apply(preview=True)
                    self.assertEqual(set(plan.failures), everything)
                    continue
                plan = self.apply(preview=True)
                self.assertEqual(set(plan.failures), failed)
                for asset in ASSETS:
                    label = model_assets.asset_label(asset) + ", if missing"
                    self.assertIn(label, plan.items)

    def test_broken_model_files_are_not_used_or_replaced(self):
        chosen = self.existing_workspace()
        self.add_upscaler("a-empty.pth", b"")
        self.add_upscaler("b-short.pth", b"PK\x03\x04 half of a file")
        self.add_upscaler("c-short.safetensors", b"\x10")
        self.args.upscale = True
        with (
            self.inspected(),
            patch_users((setup_host, tagger_node), "install_asset") as download,
        ):
            self.apply()
            self.assertEqual(download.call_args.args[0], model_assets.UPSCALER)
            self.workflow.unlink()
            download.reset_mock()
            own = Path(self.catalog["models"]) / "upscale_models"
            own.mkdir(parents=True)
            target = own / model_assets.UPSCALER.name
            target.write_bytes(b"half")
            failures = self.apply().failures
            self.assertIn("is incomplete", str(failures["Upscaler"]))
            download.assert_not_called()
            self.assertEqual(target.read_bytes(), b"half")
            self.assertTrue(self.workflow.is_file())
            # A workflow can name a broken checkpoint too.
            workflow = comfy_models.load_workflow(self.workflow)
            loader = workflow_defaults.find_node(workflow, "CheckpointLoaderSimple")
            workflow_defaults.set_widget(loader, "ckpt_name", "short.safetensors")
            self.workflow.write_text(json.dumps(workflow))
            short = self.root / "short.safetensors"
            short.write_bytes((self.root / "shared.safetensors").read_bytes()[:-9])
            loaders = self.catalog["loaders"]["checkpoints"]
            loaders[short.name] = str(short)
            self.apply()
            workflow = comfy_models.load_workflow(self.workflow)
            loader = workflow_defaults.find_node(workflow, "CheckpointLoaderSimple")
            self.assertEqual(workflow_defaults.get_widget(loader, "ckpt_name"), chosen)
            # Any complete build is fine, whatever its hash is.
            self.add_upscaler("d-own.pth")
            self.workflow.unlink()
            self.assertEqual(self.apply().failures, {})
        workflow = comfy_models.load_workflow(self.workflow)
        self.assertEqual(workflow_upscale.upscale_names(workflow), ("d-own.pth",))

    def test_a_tagger_that_cannot_be_installed_does_not_stop_the_base(self):
        self.existing_workspace()
        self.args.tagger = True
        entry = self.add_node(f"{tagger_node.NODE_NAME}/__init__.py", "mine = True\n")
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
