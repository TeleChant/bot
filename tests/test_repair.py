"""Repairing the generation workflow from Telegram, with the real host setup."""

import json
import os
import shutil
import threading
import time
import unittest
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

import bot
import setup_host
import telegram_setup
from tests.test_setup_choice import ChoiceCase, host_setup
from workflow_defaults import (
    HIRES_UPSCALER,
    earlier_example,
    fill_models,
    find_node,
    get_widget,
    omit_example_hires,
    set_widget,
    upscale_loaders,
)

EXAMPLES = Path(bot.__file__).parent / "examples"
DEFAULT = setup_host.CHECKPOINT.name
DEFAULT_UPSCALER = setup_host.UPSCALER.name


def model_data(name):
    """Return a small file that is complete, as far as setup can tell."""
    if not name.endswith(".safetensors"):
        return b"\x80model"
    header = b'{"a": {"shape": [1], "dtype": "U8", "data_offsets": [0, 1]}}'
    return len(header).to_bytes(8, "little") + header + b"\0"


def example(checkpoint="mine.ckpt", upscaler="mine.pth"):
    workflow = json.loads((EXAMPLES / "text-to-image-hires.json").read_bytes())
    fill_models(workflow, checkpoint=checkpoint, upscaler=upscaler)
    if upscaler is None:
        omit_example_hires(workflow)
    return workflow


def without(workflow, name):
    workflow["nodes"] = [n for n in workflow["nodes"] if n["type"] != name]
    return workflow


def doubled(workflow, name):
    node = deepcopy(find_node(workflow, name))
    node["id"] = 900
    workflow["nodes"].append(node)
    return workflow


def encoded(workflow):
    return json.dumps(workflow).encode()


# How a workflow can be broken, with the reason that the owner reads.
BROKEN = {
    "empty": (b"", "cannot be read"),
    "half": (encoded(example())[:500], "cannot be read"),
    "bytes": (b"\xff\x00\x80", "cannot be read"),
    "other JSON": (b"[]", "cannot be read"),
    "API format": (b'{"3": {"class_type": "KSampler"}}', "cannot be read"),
    "BOM": (b"\xef\xbb\xbf" + encoded(example()), "not saved as UTF-8"),
    "UTF-16": (json.dumps(example()).encode("utf-16"), "not saved as UTF-8"),
    "no nodes": (b'{"nodes": [], "links": []}', "lacks nodes"),
    **{
        f"no {name}": (encoded(without(example(upscaler=None), name)), "lacks nodes")
        for name in (
            *("CheckpointLoaderSimple", "KSampler", "EmptyLatentImage"),
            *("ImageScale", "CLIPTextEncode", "SaveImage", "VAEDecode"),
        )
    },
    **{
        f"two of {name}": (encoded(doubled(example(), name)), "lacks nodes")
        for name in ("CheckpointLoaderSimple", "KSampler", "EmptyLatentImage")
    },
    "half of hires": (
        encoded(
            {
                **example(),
                "nodes": [n for n in example()["nodes"] if n["id"] not in (103, 105)],
            }
        ),
        "lacks nodes",
    ),
}


def custom():
    """Return workflows that look unusual but make images."""
    third_party = example()
    for node in third_party["nodes"]:
        if node["type"] == "SaveImage":
            node["type"] = "SaveImageWebp"
    third_party["nodes"].append({"id": 77, "type": "Note", "widgets_values": ["x"]})
    bypassed = example()
    find_node(bypassed, "ImageScale")["mode"] = 4
    numbers = example()
    set_widget(find_node(numbers, "KSampler"), "seed", 2**64 - 1)
    set_widget(find_node(numbers, "KSampler"), "cfg", 4.700000000000001)
    numbers["unknown"] = {"é": [1e-7, None, True]}
    return {
        "shipped": example(),
        "upscaler not chosen": example(upscaler=setup_host.UPSCALER_PLACEHOLDER),
        "without hires": example(upscaler=None),
        "third party": third_party,
        "bypassed": bypassed,
        "two savers": doubled(example(), "SaveImage"),
        "numbers": numbers,
    }


class RepairCase(ChoiceCase):
    def setUp(self):
        super().setUp()
        self.project = self.root / "TeleChant"
        self.project.mkdir()
        shutil.copytree(EXAMPLES, self.project / "examples")
        self.route.root = self.route.files = self.project
        self.workspace = self.root / "ComfyUI"
        self.models = self.workspace / "models"
        for folder in ("checkpoints", "upscale_models"):
            (self.models / folder).mkdir(parents=True)
        (self.workspace / "main.py").touch()
        node = self.workspace / "custom_nodes/own/__init__.py"
        node.parent.mkdir(parents=True)
        node.write_text("class WDTagger: pass")
        self.workflow = self.project / "workflow.local.json"
        self.tagger = self.project / "tagger.local.json"
        shutil.copy(EXAMPLES / "image-to-text.json", self.tagger)
        self.free = 10**12
        self.downloads = []
        self.broken_download = None
        for patcher in (
            patch.dict(os.environ, {"COMFYUI_DIR": str(self.workspace)}),
            patch.object(bot, "COMFY_CLI", "comfy"),
            patch.object(bot, "COMFY_DIR", self.workspace),
            patch.object(bot, "WORKFLOW", self.workflow),
            patch.object(bot, "TAG_WORKFLOW", self.tagger),
            patch.object(telegram_setup, "host_setup", host_setup),
            patch.object(telegram_setup, "file_lock", lambda *a, **k: nullcontext()),
            patch.object(setup_host, "inspect_workspace", self.inspect),
            patch.object(setup_host, "install_asset", self.download),
            patch.object(setup_host, "say", lambda *a, **k: None),
            patch.object(setup_host, "compatible_checkpoint", self.compatible),
            patch.object(
                setup_host.shutil,
                "disk_usage",
                lambda folder: type("Disk", (), {"free": self.free}),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def compatible(path):
        return path.name.startswith(("good", DEFAULT))

    def inspect(self, *args):
        loaders = {
            kind: {
                path.relative_to(self.models / kind).as_posix(): str(path)
                for path in (self.models / kind).rglob("*")
                if path.is_file()
            }
            for kind in ("checkpoints", "upscale_models")
        }
        catalog = {
            "models": str(self.models),
            "input": str(self.workspace / "input"),
            "output": str(self.workspace / "output"),
            "custom_nodes": [str(self.workspace / "custom_nodes")],
            "disabled_nodes": False,
            "whitelist": [],
            "loaders": loaders,
        }
        return self.workspace / ".venv/bin/python", self.workspace, {}, catalog

    def download(self, asset, target):
        self.downloads.append(asset.name)
        if self.broken_download:
            raise self.broken_download
        target.write_bytes(model_data(asset.name))

    def model(self, name, kind="checkpoints", data=None):
        path = self.models / kind / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(model_data(name) if data is None else data)
        return path

    def usual_models(self):
        self.model("mine.ckpt")
        self.model("mine.pth", "upscale_models")

    def settle(self):
        """Let every check and every repair end."""
        for _ in range(6):
            if self.route.job is None:
                return
            self.route.job[2].exception(timeout=5)
            self.route.tick()
        self.fail("The host is still busy")

    def begin(self, chat=-101, *, active=True, user=7):
        """Send /start, and return the message about the host, if there is one."""
        if active and chat not in self.groups:
            self.activate_group(chat)
        self.start(chat=chat, user=user)
        self.settle()
        return self.shown(chat)

    def tap(self, action, chat=-101, user=7):
        number, shown = self.only(self.shown(chat))
        found = self.button(shown, action)
        self.assertIsNotNone(found, (action, shown))
        answer = self.press(number, found, chat=chat, user=user)
        self.settle()
        return answer

    def text(self, chat=-101):
        return self.only(self.shown(chat))[1]["text"]

    def now(self):
        return json.loads(self.workflow.read_bytes())

    def kept(self):
        return sorted(self.project.glob("workflow.old-*.local.json"))

    def used(self):
        workflow = self.now()
        loaders = upscale_loaders(workflow, include_custom_outputs=True)
        return (
            get_widget(find_node(workflow, "CheckpointLoaderSimple"), "ckpt_name"),
            sorted({get_widget(node, "model_name") for node in loaders}),
        )


class RepairTest(RepairCase):
    def test_a_workflow_that_makes_images_is_left_alone(self):
        self.usual_models()
        for name, workflow in custom().items():
            with self.subTest(name):
                self.calls.clear()
                self.route.panels.clear()
                self.workflow.write_bytes(encoded(workflow))
                before = self.workflow.stat().st_mtime_ns, self.workflow.read_bytes()
                for shown in self.begin().values():
                    # Only the usual choice of what is not installed.
                    self.assertIn("Choose what to install", shown["text"])
                    self.assertIsNone(self.button(shown, "w"))
                after = self.workflow.stat().st_mtime_ns, self.workflow.read_bytes()
                self.assertEqual(before, after)
                self.assertEqual(self.kept(), [])

    def test_every_broken_workflow_can_be_rebuilt(self):
        self.model("good.ckpt")
        self.model("up.pth", "upscale_models")
        for name, (data, reason) in BROKEN.items():
            with self.subTest(name):
                self.calls.clear()
                self.route.panels.clear()
                for path in self.kept():
                    path.unlink()
                self.workflow.write_bytes(data)
                self.begin()
                self.assertIn("must be rebuilt", self.text())
                self.assertIn(reason, self.text())
                self.assertIn("good.ckpt", self.text())
                self.assertNotIn(DEFAULT, self.text())
                self.assertEqual(self.workflow.read_bytes(), data)
                self.tap("w")
                self.assertIn("The workflow is repaired", self.text())
                self.assertIn("workflow.old-1.local.json", self.text())
                self.assertEqual([p.read_bytes() for p in self.kept()], [data])
                self.assertEqual(self.used(), ("good.ckpt", ["up.pth"]))
                self.assertTrue(bot.workflow_works(self.now()))
        self.assertEqual(self.downloads, [])

    def test_a_missing_file_is_rebuilt_in_a_group_that_had_one(self):
        self.model("good.ckpt")
        self.begin()
        self.assertIn("is missing", self.text())
        self.tap("w")
        self.assertIn("is repaired", min(self.shown().items())[1]["text"])
        self.assertEqual(self.used(), ("good.ckpt", []))
        self.assertEqual(self.kept(), [])

    def test_a_first_installation_is_no_repair(self):
        self.model("good.ckpt")
        self.begin(active=False)
        self.assertIn("TeleChant default workflow", self.text())
        self.assertNotIn("rebuilt", self.text())

    def test_a_new_group_goes_on_after_the_repair(self):
        self.model("good.ckpt")
        self.workflow.write_bytes(b"")
        self.begin(active=False)
        self.assertNotIn(-101, self.groups)
        self.tap("w")
        self.assertTrue(self.groups[-101].initialized)
        # What comes next has a message of its own, and does not repeat the news.
        texts = [shown["text"] for shown in self.shown().values()]
        self.assertEqual(sum("is repaired" in text for text in texts), 1)
        self.assertTrue(any("Choose what to install" in text for text in texts))

    def test_a_rebuild_never_takes_an_unknown_model_by_itself(self):
        for name in ("unknown.safetensors", DEFAULT):
            for choice in ("m0", "d"):
                with (
                    self.subTest(name=name, choice=choice),
                    patch.object(
                        setup_host, "compatible_checkpoint", return_value=False
                    ),
                ):
                    self.calls.clear()
                    self.route.panels.clear()
                    self.downloads.clear()
                    shutil.rmtree(self.models / "checkpoints")
                    self.model(name)
                    self.workflow.write_bytes(b"")
                    self.begin()
                    shown = self.only(self.shown())[1]
                    self.assertIsNone(self.button(shown, "w"))
                    self.assertIn("not confirmed", shown["text"])
                    if (name, choice) == (DEFAULT, "d"):  # The file is there.
                        self.assertIsNone(self.button(shown, "d"))
                        continue
                    self.tap(choice)
                    self.assertIn("rebuilt with this model", self.text())
                    self.assertEqual(self.workflow.read_bytes(), b"")
                    self.tap("w")
                    self.assertEqual(
                        self.used()[0], name if choice == "m0" else DEFAULT
                    )
                    self.assertEqual(
                        self.downloads, [] if choice == "m0" else [DEFAULT]
                    )

    def test_a_rebuild_downloads_the_default_without_another_model(self):
        self.workflow.write_bytes(b"")
        self.begin()
        self.assertIn(DEFAULT, self.text())
        self.assertIn("GB", self.text())
        self.tap("d")
        self.assertEqual(self.downloads, [])
        number, shown = self.only(self.shown())
        self.press(number, self.button(shown, "w"))
        self.route.job[2].result(timeout=5)
        self.assertFalse(self.route.events.empty())  # It tells what it downloads.
        self.settle()
        self.assertEqual(self.downloads, [DEFAULT])
        self.assertEqual(self.used()[0], DEFAULT)

    def test_a_missing_checkpoint_can_be_replaced(self):
        original = custom()["numbers"]
        self.workflow.write_bytes(encoded(original))
        self.model("mine.pth", "upscale_models")
        for name in ("a.ckpt", "good.ckpt", "b/z.ckpt"):
            self.model(name)
        for data in (None, b""):  # Gone, or damaged.
            for number, (choice, expected) in enumerate(
                (("m0", "good.ckpt"), ("m2", "b/z.ckpt"), ("d", DEFAULT))
            ):
                with self.subTest(choice=choice, data=data):
                    self.calls.clear()
                    self.route.panels.clear()
                    (self.models / "checkpoints" / DEFAULT).unlink(missing_ok=True)
                    self.workflow.write_bytes(encoded(original))
                    if data is not None:
                        self.model("mine.ckpt", data=data)
                    self.begin()
                    self.assertIn("mine.ckpt", self.text())
                    self.tap(choice)
                    self.assertIn(f"mine.ckpt\n→ {expected}", self.text())
                    self.assertEqual("not confirmed" in self.text(), choice == "m2")
                    self.assertEqual(self.workflow.read_bytes(), encoded(original))
                    self.tap("w")
                    self.assertIn("Each group keeps", self.text())
                    changed = deepcopy(original)
                    fill_models(changed, checkpoint=expected, missing=("mine.ckpt",))
                    self.assertEqual(self.now(), changed)
                    self.assertEqual(self.kept()[0].read_bytes(), encoded(original))
                    self.assertEqual(len(self.kept()), 1)
        self.assertEqual((self.models / "checkpoints/mine.ckpt").read_bytes(), b"")
        self.assertEqual(self.downloads, [DEFAULT] * 2)

    def test_a_default_model_that_is_gone_can_be_downloaded_again(self):
        """The most usual repair, from /start to an image with the same workflow."""
        extra = example(DEFAULT, upscaler=None)
        extra["extra"][HIRES_UPSCALER] = DEFAULT_UPSCALER
        for name, workflow, gone in (
            ("checkpoint", example(DEFAULT), DEFAULT),
            ("upscaler", example(upscaler=DEFAULT_UPSCALER), DEFAULT_UPSCALER),
            ("extra", extra, DEFAULT_UPSCALER),
        ):
            for active in (True, False):
                with self.subTest(name, active=active):
                    self.calls.clear()
                    self.route.panels.clear()
                    self.groups.clear()
                    bot.group_rooms_file(-101).unlink(missing_ok=True)
                    self.downloads.clear()
                    for folder in self.models.iterdir():
                        shutil.rmtree(folder)
                        folder.mkdir()
                    self.usual_models()
                    if gone != DEFAULT:
                        self.model(DEFAULT)
                    self.workflow.write_bytes(encoded(workflow))
                    before = self.workflow.stat().st_mtime_ns
                    self.begin(active=active)
                    self.assertIn(f"or damaged: {gone}", self.text())
                    self.tap("d")
                    self.assertIn("downloaded again", self.text())
                    self.assertNotIn("The old file is kept", self.text())
                    self.tap("w")
                    texts = " ".join(m["text"] for m in self.shown().values())
                    self.assertIn("is repaired", texts)
                    self.assertNotIn("could not finish", texts)
                    self.assertEqual(self.downloads, [gone])
                    self.assertEqual(self.workflow.read_bytes(), encoded(workflow))
                    self.assertEqual(self.workflow.stat().st_mtime_ns, before)
                    self.assertEqual(self.kept(), [])
                    self.assertTrue(self.groups[-101].initialized)
                    self.calls.clear()
                    self.route.panels.clear()
                    self.begin()  # Nothing is left to repair.
                    self.assertNotIn("missing or damaged", str(self.calls))

    def test_a_repair_never_installs_comfyui(self):
        def folder_gone():
            shutil.rmtree(self.workspace)

        def program_gone():
            (self.workspace / "main.py").unlink()

        def reinstall():
            (self.root / ".ComfyUI.telechant-install.json").write_text(
                json.dumps({"commit": setup_host.COMFY_COMMIT, "backend": "cpu"})
            )

        broken = {
            "w": b"",
            "m0": encoded(example("gone.ckpt")),
            "d": encoded(example(DEFAULT)),
        }
        for change in (folder_gone, program_gone, reinstall):
            for choice, data in broken.items():
                with self.subTest(change.__name__, choice=choice):
                    self.calls.clear()
                    self.route.panels.clear()
                    self.workspace.mkdir(exist_ok=True)
                    (self.workspace / "main.py").touch()
                    self.model("good.ckpt")
                    self.model("mine.pth", "upscale_models")
                    self.workflow.write_bytes(data)
                    self.begin()
                    if choice != "w":
                        self.tap(choice)
                    number, shown = self.only(self.shown())
                    change()
                    with (
                        patch.object(setup_host, "install_comfy") as install,
                        patch.object(setup_host, "host_backend", return_value="cpu"),
                        patch.object(setup_host, "choose_environment") as environment,
                        patch.object(
                            setup_host,
                            "git_value",
                            return_value=setup_host.COMFY_SOURCE,
                        ),
                    ):
                        self.press(number, self.button(shown, "w"))
                        self.route.job[2].exception(timeout=5)
                        self.route.tick()
                    install.assert_not_called()
                    environment.assert_not_called()
                    self.assertEqual(self.downloads, [])
                    self.assertEqual(self.workflow.read_bytes(), data)
                    marker = self.root / ".ComfyUI.telechant-install.json"
                    marker.unlink(missing_ok=True)

    def test_a_model_without_a_name_needs_a_rebuild(self):
        self.usual_models()
        self.model("good.ckpt")
        for value in (None, 5, True, 1.5, [], {}, "", "  "):
            for place in ("checkpoint", "loader", "extra"):
                workflow = example(upscaler=None if place == "extra" else "mine.pth")
                if place == "extra":
                    workflow["extra"][HIRES_UPSCALER] = value
                else:
                    number = 4 if place == "checkpoint" else 101
                    node = next(n for n in workflow["nodes"] if n["id"] == number)
                    node["widgets_values"] = [value]
                    node.pop("widgets_values_named", None)
                with self.subTest(value=value, place=place):
                    self.calls.clear()
                    self.route.panels.clear()
                    self.workflow.write_bytes(encoded(workflow))
                    shown = self.begin()
                    if place == "extra" and value is None:
                        self.assertNotIn("rebuilt", str(shown))
                        continue
                    self.assertIn("must be rebuilt", self.text())
                    if place != "loader":
                        self.assertIn("no valid name", self.text())
                    self.tap("w")
                    self.assertEqual(self.used()[0], "good.ckpt")

    def test_paths_of_the_host_are_not_shown(self):
        paths = {
            "/Users/someone/secret/m.ckpt": "m.ckpt",
            "C:\\Users\\someone\\m.ckpt": "m.ckpt",
            "\\\\server\\someone\\m.ckpt": "m.ckpt",
            "~/someone/m.ckpt": "m.ckpt",
            "../../someone/m.ckpt": "m.ckpt",
            "style/m.ckpt": "style/m.ckpt",
        }
        for name, visible in paths.items():
            for upscaler in (False, True):
                with self.subTest(name, upscaler=upscaler):
                    self.calls.clear()
                    self.route.panels.clear()
                    self.model("good.ckpt")
                    self.model("up.pth", "upscale_models")
                    self.workflow.write_bytes(
                        encoded(example("gone.ckpt" if upscaler else name, name))
                    )
                    self.begin()
                    self.assertIn(visible, self.text())
                    self.tap("m0")
                    if upscaler:
                        self.tap("w")
                        self.tap("m0")
                    self.assertIn(f"{visible}\n→", self.text())
                    self.tap("w")
                    self.assertNotIn("someone", str(self.calls))

    def test_models_of_two_kinds_can_have_one_name(self):
        for gone in ("checkpoints", "upscale_models"):
            with self.subTest(gone):
                self.calls.clear()
                self.route.panels.clear()
                for folder in self.models.iterdir():
                    shutil.rmtree(folder)
                self.model("same.ckpt")
                self.model("same.ckpt", "upscale_models")
                self.model("good.ckpt", gone)
                (self.models / gone / "same.ckpt").unlink()
                self.workflow.write_bytes(encoded(example("same.ckpt", "same.ckpt")))
                self.begin()
                self.assertIn("missing or damaged: same.ckpt", self.text())
                self.tap("m0")
                self.tap("w")
                self.assertEqual(
                    self.used(),
                    (
                        ("good.ckpt", ["same.ckpt"])
                        if gone == "checkpoints"
                        else ("same.ckpt", ["good.ckpt"])
                    ),
                )

    def test_only_the_missing_upscaler_changes(self):
        self.model("mine.ckpt")
        self.model("there.pth", "upscale_models")
        two = example()
        loader = deepcopy(next(n for n in two["nodes"] if n["id"] == 101))
        loader["id"] = 901
        set_widget(loader, "model_name", "also-there.pth")
        self.model("also-there.pth", "upscale_models")
        two["nodes"].append(loader)
        last = next(n for n in two["nodes"] if n["id"] == 107)
        used = next(s["link"] for s in last["inputs"] if s["name"] == "upscale_model")
        next(link for link in two["links"] if link[0] == used)[1] = 901
        plain = example(upscaler=None)
        plain["extra"][HIRES_UPSCALER] = "mine.pth"
        named = example()
        node = next(n for n in named["nodes"] if n["id"] == 101)
        node["widgets_values_named"] = {"model_name": "mine.pth", "other": 1}
        for name, workflow in {"hires": two, "extra": plain, "named": named}.items():
            with self.subTest(name):
                self.calls.clear()
                self.route.panels.clear()
                self.workflow.write_bytes(encoded(workflow))
                self.begin()
                self.assertIn("upscaler of the default workflow", self.text())
                self.tap("m1")
                self.tap("w")
                expected = json.loads(
                    json.dumps(workflow).replace('"mine.pth"', '"there.pth"')
                )
                self.assertEqual(self.now(), expected)

    def test_two_missing_models_are_repaired_one_after_the_other(self):
        self.workflow.write_bytes(encoded(example()))
        self.model("good.ckpt")
        self.model("up.pth", "upscale_models")
        self.begin()
        self.assertIn("Also to do after this: mine.pth", self.text())
        self.tap("m0")
        self.tap("w")
        self.assertIn("is repaired", self.text())
        self.assertIn("upscaler of the default workflow", self.text())
        self.assertEqual(self.used(), ("good.ckpt", ["mine.pth"]))
        self.tap("m0")
        self.tap("w")
        self.assertEqual(self.used(), ("good.ckpt", ["up.pth"]))
        self.assertEqual(len(self.kept()), 2)
        self.assertEqual(self.kept()[0].read_bytes(), encoded(example()))

    def test_failures_leave_the_workflow_as_it_was(self):
        original = encoded(example())
        self.model("mine.pth", "upscale_models")
        self.model("good.ckpt")
        failures = {
            "download": ("d", "install_asset", ConnectionError("/secret")),
            "verification": (
                "d",
                "install_asset",
                setup_host.AssetVerificationError("/secret"),
            ),
            "keeping": ("m0", "keep_copy", OSError("/secret")),
            "writing": ("m0", "replace_bytes", OSError("/secret")),
            "a full disk": ("m0", "NamedTemporaryFile", OSError(28, "/secret")),
        }
        for name, (choice, function, error) in failures.items():
            with self.subTest(name):
                self.calls.clear()
                self.route.panels.clear()
                self.workflow.write_bytes(original)
                self.begin()
                self.tap(choice)
                with patch.object(setup_host, function, side_effect=error):
                    self.tap("w")
                self.assertEqual(self.workflow.read_bytes(), original)
                self.assertNotIn("is repaired", self.text())
                self.assertNotIn("/secret", str(self.calls))
                self.tap("r")  # It can be tried again.
                self.assertIsNotNone(
                    self.button(self.only(self.shown())[1], "m0"), self.text()
                )

    def test_a_result_that_does_not_work_is_undone(self):
        self.model("mine.pth", "upscale_models")
        self.model("good.ckpt")
        original = encoded(example())
        works = bot.workflow_works
        for name, last in (("ours", None), ("someone else", b"{}")):
            with self.subTest(name):
                self.calls.clear()
                self.route.panels.clear()
                self.workflow.write_bytes(original)
                self.begin()
                self.tap("m0")

                def broken(workflow):
                    """Fail only when the new file is read again."""
                    if self.workflow.read_bytes() == original:
                        return works(workflow)
                    if last is not None:
                        self.workflow.write_bytes(last)
                    return False

                with patch.object(bot, "workflow_works", broken):
                    real = setup_host.json_replace

                    def save(path, value, data):
                        real(path, value, data)
                        if last is not None:
                            path.write_bytes(last)

                    with patch.object(setup_host, "json_replace", save):
                        number, shown = self.only(self.shown())
                        self.press(number, self.button(shown, "w"))
                        self.route.job[2].exception(timeout=5)
                self.route.tick()
                self.settle()
                self.assertEqual(self.workflow.read_bytes(), last or original)
                self.assertEqual(self.kept()[0].read_bytes(), original)
                self.assertNotIn("is repaired", self.text())

    def test_a_failed_undo_names_the_kept_file(self):
        self.model("mine.pth", "upscale_models")
        self.model("good.ckpt")
        self.workflow.write_bytes(encoded(example()))
        self.begin()
        self.tap("m0")
        real, calls = setup_host.replace_bytes, []

        def once(*args):
            calls.append(args)
            if len(calls) > 1:
                raise OSError("/secret")
            real(*args)

        works = bot.workflow_works
        with (
            patch.object(setup_host, "replace_bytes", once),
            patch.object(bot, "workflow_works", lambda w: not calls and works(w)),
        ):
            number, shown = self.only(self.shown())
            self.press(number, self.button(shown, "w"))
            self.route.job[2].exception(timeout=5)
        self.route.tick()
        self.assertIn("copy workflow.old-1.local.json", self.text())

    def test_nothing_is_written_if_anything_changed_after_the_message(self):
        self.model("mine.pth", "upscale_models")
        self.model("good.ckpt")
        changes = {
            "workflow": lambda: self.workflow.write_bytes(b"{}"),
            "chosen model": lambda: self.model("good.ckpt", data=b""),
            "another model": lambda: self.model("aaa.ckpt"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                self.calls.clear()
                self.route.panels.clear()
                (self.models / "checkpoints/aaa.ckpt").unlink(missing_ok=True)
                self.model("good.ckpt")
                self.workflow.write_bytes(encoded(example()))
                self.begin()
                self.tap("m0")
                change()
                before = self.workflow.read_bytes()
                self.tap("w")
                self.assertIn("changed after you confirmed", self.text())
                self.assertEqual(self.workflow.read_bytes(), before)
                self.assertEqual(self.kept(), [])

    def test_a_repair_that_someone_else_did_is_no_error(self):
        self.model("mine.pth", "upscale_models")
        self.model("good.ckpt")
        self.workflow.write_bytes(encoded(example()))
        self.begin(-101)
        self.begin(-102)
        for chat in (-101, -102):
            self.tap("m0", chat)
            self.tap("w", chat)
            self.assertIn("is repaired", self.text(chat))
        self.assertEqual(len(self.kept()), 1)

    def test_there_must_be_room_for_the_default_model(self):
        self.workflow.write_bytes(encoded(example()))
        self.free = 10**9
        self.begin()
        shown = self.only(self.shown())[1]
        self.assertIn("at least", shown["text"])
        self.assertIsNone(self.button(shown, "d"))
        self.free = 10**12
        self.begin()
        self.tap("d")
        self.free = 10**9
        self.tap("w")
        self.assertIn("at least", self.text())
        self.assertEqual(self.downloads, [])

    def test_a_damaged_default_model_must_be_moved_away(self):
        self.model(DEFAULT, data=b"")
        self.model("mine.pth", "upscale_models")
        self.workflow.write_bytes(encoded(example(DEFAULT)))
        self.begin()
        shown = self.only(self.shown())[1]
        self.assertIn("Move it away", shown["text"])
        self.assertIsNone(self.button(shown, "d"))
        self.assertEqual((self.models / "checkpoints" / DEFAULT).read_bytes(), b"")

    def test_a_file_that_cannot_be_used_is_explained(self):
        self.model("good.ckpt")

        def folder():
            self.workflow.mkdir()

        def dangling():
            self.workflow.symlink_to(self.root / "gone.json")

        def read_only():
            self.workflow.write_bytes(b"")
            self.workflow.chmod(0o444)

        def closed():
            self.workflow.write_bytes(b"")
            self.workflow.chmod(0)

        cases = [folder, dangling]
        if os.name != "nt" and os.geteuid():
            cases += [read_only, closed]
        for case in cases:
            with self.subTest(case.__name__):
                self.calls.clear()
                self.route.panels.clear()
                case()
                self.begin()
                self.assertIn("permissions and links", self.text())
                self.assertIsNone(self.button(self.only(self.shown())[1], "w"))
                self.assertEqual(self.kept(), [])
                if self.workflow.is_dir():
                    self.workflow.rmdir()
                else:
                    self.workflow.unlink()

    def test_a_link_stays_a_link(self):
        self.model("good.ckpt")
        target = self.root / "elsewhere.json"
        target.write_bytes(b"broken")
        self.workflow.symlink_to(target)
        self.begin()
        self.tap("w")
        self.assertTrue(self.workflow.is_symlink())
        self.assertTrue(bot.workflow_works(json.loads(target.read_bytes())))
        self.assertEqual(self.kept()[0].read_bytes(), b"broken")
        self.assertFalse(self.kept()[0].is_symlink())

    SETTINGS = (
        *("rooms.json", "rooms.-101.json", "topic-sessions.-101.local.json"),
        *("owner.local.json", "forced-prompts.local.json", "tagger.local.json"),
        ".env",
    )
    MINE = b'{"mine": 1}'

    def ways(self, other):
        """Return how the workflow and another file can be one file, or look like it."""
        workflow, outside = self.workflow, self.root / "elsewhere.json"
        between = self.project / "between.txt"
        return {
            "to the other": lambda: (
                other.write_bytes(self.MINE),
                workflow.symlink_to(other),
            ),
            "to the workflow": lambda: (
                workflow.write_bytes(self.MINE),
                other.symlink_to(workflow),
            ),
            "relative": lambda: (
                workflow.write_bytes(self.MINE),
                other.symlink_to(workflow.name),
            ),
            "in two steps": lambda: (
                workflow.write_bytes(self.MINE),
                between.symlink_to(workflow),
                other.symlink_to(between),
            ),
            "both outside": lambda: (
                outside.write_bytes(self.MINE),
                workflow.symlink_to(outside),
                other.symlink_to(outside),
            ),
            "hard link": lambda: (
                workflow.write_bytes(self.MINE),
                os.link(workflow, other),
            ),
            "same content": lambda: (
                workflow.write_bytes(self.MINE),
                other.write_bytes(self.MINE),
            ),
        }

    def clear_files(self):
        self.calls.clear()
        self.route.panels.clear()
        for path in (
            *(self.project / name for name in self.SETTINGS),
            *(self.workflow, self.project / "between.txt"),
            *(self.root / "elsewhere.json", *self.kept()),
        ):
            path.unlink(missing_ok=True)

    def test_settings_never_change_together_with_the_workflow(self):
        self.model("good.ckpt")
        for name in self.SETTINGS:
            other = self.project / name
            for way, build in self.ways(other).items():
                with self.subTest(name, way=way):
                    self.clear_files()
                    build()
                    shown = self.begin()
                    if way in ("hard link", "same content"):
                        number = next(
                            key for key, m in shown.items() if self.button(m, "w")
                        )
                        self.press(number, self.button(shown[number], "w"))
                        self.settle()
                        self.assertTrue(bot.workflow_works(self.now()))
                    else:
                        if name == ".env" and way != "to the other":
                            # Setup accepts no link there, before it looks further.
                            self.assertEqual(shown, {})
                        else:
                            self.assertIn("permissions and links", self.text())
                        self.assertNotIn(str(self.root), str(self.calls))
                        self.assertEqual(self.workflow.read_bytes(), self.MINE)
                        self.assertEqual(self.kept(), [])
                    self.assertEqual(other.read_bytes(), self.MINE)

    def test_the_file_system_decides_about_the_case_of_a_name(self):
        """Where the case counts, the other name is a file that does not exist."""
        self.model("good.ckpt")
        rooms, kept = "rooms.-101.json", "workflow.old-1.local.json"
        ignored = (self.project / "EXAMPLES").exists()
        outside = self.root / "elsewhere.json"

        def to_settings():
            (self.project / rooms).write_bytes(self.MINE)
            self.workflow.symlink_to(self.project / rooms.upper())

        def to_the_workflow():
            self.workflow.write_bytes(self.MINE)
            (self.project / rooms).symlink_to(self.workflow.name.upper())

        def both_outside():
            outside.write_bytes(self.MINE)
            self.workflow.symlink_to(outside)
            (self.project / rooms).symlink_to(self.root / "ELSEWHERE.JSON")

        def to_the_kept_file():
            (self.project / kept).write_bytes(self.MINE)
            self.workflow.symlink_to(self.project / kept.upper())

        for build in (to_settings, to_the_workflow, both_outside, to_the_kept_file):
            with self.subTest(build.__name__):
                self.clear_files()
                build()
                self.begin()
                contents = [
                    path.read_bytes()
                    for path in (self.project / rooms, self.project / kept)
                    if path.exists()
                ]
                self.assertEqual(set(contents) - {self.MINE}, set())
                if ignored:
                    self.assertIn("permissions and links", self.text())
                    self.assertEqual(self.workflow.read_bytes(), self.MINE)

    def test_a_name_in_another_case_is_no_link(self):
        self.model("good.ckpt")
        outside = self.root / "elsewhere.json"
        other = self.project / "Workflow.Local.JSON"
        for linked in (False, True):
            with self.subTest(linked=linked):
                self.clear_files()
                other.unlink(missing_ok=True)
                (outside if linked else self.workflow).write_bytes(b"")
                if linked:
                    self.workflow.symlink_to(outside)
                if other.exists():  # The folder lists the workflow in another case.
                    self.workflow.rename(other)
                else:
                    other.write_bytes(self.MINE)
                self.begin()
                self.tap("w")
                self.assertTrue(bot.workflow_works(self.now()))
                self.assertEqual(self.workflow.is_symlink(), linked)

    def test_only_the_exact_names_are_kept_files(self):
        self.model("good.ckpt")
        for name, accepted in (
            ("workflow.old-1.local.json", True),
            ("workflow.old-1.backup.json", False),
            ("workflow.old-x.local.json", False),
            ("my-workflow.old-1.local.json", False),
        ):
            with self.subTest(name):
                self.clear_files()
                self.workflow.write_bytes(self.MINE)
                link = self.project / name
                link.symlink_to(self.workflow)
                self.begin()
                shown = self.only(self.shown())[1]
                self.assertEqual(self.button(shown, "w") is not None, accepted)
                link.unlink()

    @unittest.skipIf(os.name == "nt" or not os.geteuid(), "It can list every folder")
    def test_a_folder_that_cannot_be_listed(self):
        self.model("good.ckpt")
        rooms = self.project / "rooms.-101.json"
        self.addCleanup(self.project.chmod, 0o700)
        for way, build in self.ways(rooms).items():
            with self.subTest(way):
                self.project.chmod(0o700)
                self.clear_files()
                build()
                self.project.chmod(0o300)
                self.begin()
                self.assertIn("permissions and links", self.text())
                self.assertNotIn(str(self.root), str(self.calls))
                # The installer still writes, but never into another file here.
                setup_host.json_replace(self.workflow, {"new": 1}, self.MINE)
                self.assertEqual(self.now(), {"new": 1})
                if way not in ("to the workflow", "relative", "in two steps"):
                    changed = way == "both outside"
                    self.assertEqual(rooms.read_bytes() != self.MINE, changed)

    def test_links_that_appear_later_are_noticed_too(self):
        self.model("mine.pth", "upscale_models")
        original = encoded(example())
        for name in self.SETTINGS:
            other = self.project / name
            for moment in ("after the message", "during the download"):
                with self.subTest(name, moment=moment):
                    self.clear_files()
                    self.downloads.clear()
                    (self.models / "checkpoints" / DEFAULT).unlink(missing_ok=True)
                    self.workflow.write_bytes(original)
                    self.begin()
                    self.tap("d")

                    def download(asset, target):
                        self.download(asset, target)
                        other.symlink_to(self.workflow)

                    if moment == "after the message":
                        other.symlink_to(self.workflow)
                        self.tap("w")
                        self.assertEqual(self.downloads, [])
                    else:
                        with patch.object(setup_host, "install_asset", download):
                            self.tap("w")
                    if name != ".env" or moment != "after the message":
                        self.assertIn("permissions and links", self.text())
                    self.assertNotIn("is repaired", self.text())
                    self.assertEqual(self.workflow.read_bytes(), original)
                    self.assertEqual(self.kept(), [])

    def test_a_link_to_a_missing_workflow_is_refused(self):
        self.model("good.ckpt")
        rooms = self.project / "rooms.-101.json"
        rooms.symlink_to(self.workflow)  # A new workflow would become its content.
        self.begin()
        self.assertIn("permissions and links", self.text())
        self.assertFalse(self.workflow.exists())

    def test_links_in_a_circle_do_not_stop_a_repair(self):
        self.model("good.ckpt")
        self.workflow.write_bytes(b"")
        (self.project / "rooms.-1.json").symlink_to("rooms.-2.json")
        (self.project / "rooms.-2.json").symlink_to("rooms.-1.json")
        self.begin()
        self.tap("w")
        self.assertTrue(bot.workflow_works(self.now()))

    def test_a_link_to_a_kept_file_is_refused(self):
        self.model("good.ckpt")
        kept = self.project / "workflow.old-1.local.json"
        kept.write_bytes(b"precious")
        self.workflow.symlink_to(kept)
        self.begin()
        self.assertIn("permissions and links", self.text())
        self.assertEqual(kept.read_bytes(), b"precious")

    def test_a_kept_file_is_a_copy_and_not_a_link(self):
        self.model("good.ckpt")
        kept = self.project / "workflow.old-1.local.json"
        for target in (self.workflow, self.root / "gone.json"):
            with self.subTest(target.name):
                self.calls.clear()
                self.route.panels.clear()
                (self.project / "workflow.old-2.local.json").unlink(missing_ok=True)
                kept.unlink(missing_ok=True)
                self.workflow.write_bytes(b"precious")
                kept.symlink_to(target)
                self.begin()
                self.tap("w")
                self.assertIn("workflow.old-2.local.json", self.text())
                self.assertTrue(kept.is_symlink())
                copy = self.project / "workflow.old-2.local.json"
                self.assertFalse(copy.is_symlink())
                self.assertEqual(copy.read_bytes(), b"precious")

    def test_start_during_a_repair_changes_nothing(self):
        self.model("good.ckpt")
        self.workflow.write_bytes(b"")
        for active in (True, False):
            with self.subTest(active=active):
                self.calls.clear()
                self.route.panels.clear()
                self.groups.clear()
                bot.group_rooms_file(-101).unlink(missing_ok=True)
                self.workflow.write_bytes(b"")
                self.begin(active=active)
                number, shown = self.only(self.shown())
                with telegram_setup.HOST_BUSY:
                    self.press(number, self.button(shown, "w"))
                    self.start()
                    self.start(user=8)
                    self.clock += 100000
                    self.route.tick()
                self.settle()
                texts = " ".join(m["text"] for m in self.shown().values())
                self.assertIn("is repaired", texts)
                self.assertTrue(bot.workflow_works(self.now()))

    def test_kept_files_are_never_replaced(self):
        self.model("good.ckpt")
        (self.project / "workflow.old-1.local.json").write_bytes(b"older")
        for data in (b"one", b"two"):
            self.calls.clear()
            self.route.panels.clear()
            self.workflow.write_bytes(data)
            self.begin()
            self.tap("w")
        self.assertEqual(
            [path.read_bytes() for path in self.kept()], [b"older", b"one", b"two"]
        )

    def test_news_of_a_repair_ends_with_the_next_installation(self):
        self.model("good.ckpt")
        self.tagger.unlink()
        self.workflow.write_bytes(b"")
        self.begin()
        self.tap("w")
        self.assertIn("is repaired", self.text())
        self.tap("s2")
        self.tap("i2")
        self.assertIn("Installation result", self.text())
        self.assertNotIn("is repaired", self.text())

    def test_a_workflow_that_changes_during_the_download_stays(self):
        self.model("mine.pth", "upscale_models")
        self.workflow.write_bytes(encoded(example()))
        self.begin()
        self.tap("d")
        newer = encoded(example("newer.ckpt"))

        def download(asset, target):
            self.download(asset, target)
            self.workflow.write_bytes(newer)

        with patch.object(setup_host, "install_asset", download):
            self.tap("w")
        self.assertEqual(self.workflow.read_bytes(), newer)
        self.assertIn("changed after you confirmed", self.text())

    def test_a_download_that_cannot_be_used_is_no_success(self):
        self.model("mine.pth", "upscale_models")
        for name in ("mine.ckpt", DEFAULT):
            with self.subTest(name):
                self.calls.clear()
                self.route.panels.clear()
                (self.models / "checkpoints" / DEFAULT).unlink(missing_ok=True)
                self.workflow.write_bytes(encoded(example(name)))
                self.begin()
                self.tap("d")

                def download(asset, target):
                    target.write_bytes(b"")

                with patch.object(setup_host, "install_asset", download):
                    self.tap("w")
                self.assertNotIn("is repaired", self.text())
                self.assertEqual(self.workflow.read_bytes(), encoded(example(name)))

    def test_a_file_that_someone_saved_meanwhile_is_not_removed(self):
        self.model("good.ckpt")
        self.begin()
        real, works, saved = setup_host.json_new, bot.workflow_works, []

        def save(path, value):
            real(path, value)
            path.write_bytes(b"{}")
            saved.append(True)

        with (
            patch.object(setup_host, "json_new", save),
            patch.object(bot, "workflow_works", lambda w: not saved and works(w)),
        ):
            number, shown = self.only(self.shown())
            self.press(number, self.button(shown, "w"))
            self.route.job[2].exception(timeout=5)
        self.route.tick()
        self.assertEqual(self.workflow.read_bytes(), b"{}")

    def test_a_result_that_would_not_work_is_never_written(self):
        repair = setup_host.Repair("checkpoint", old="mine.ckpt")
        for works in (lambda workflow: False, lambda workflow: True):
            with self.assertRaises(setup_host.SetupError):
                setup_host.repaired_workflow(
                    repair,
                    "mine.ckpt" if works({}) else "good.ckpt",
                    encoded(example()),
                    None,
                    works,
                )

    def test_only_one_repair_runs_and_forged_buttons_do_nothing(self):
        self.model("mine.pth", "upscale_models")
        self.model("good.ckpt")
        self.model(DEFAULT)
        self.workflow.write_bytes(encoded(example()))
        self.begin(-101)
        self.begin(-102)
        number, shown = self.only(self.shown())
        prefix = self.button(shown, "m0")["callback_data"].removesuffix("m0")
        for action in ("m9", "d", "i1", "s1", "r", "b", "c", "w"):
            answer = self.press(number, {"callback_data": prefix + action})
            self.assertIn("expired", answer or "", action)
        self.tap("m0", -101)
        self.tap("m0", -102)
        with telegram_setup.HOST_BUSY:
            number, shown = self.only(self.shown())
            self.press(number, self.button(shown, "w"))
            other, shown = self.only(self.shown(-102))
            answer = self.press(other, self.button(shown, "w"), chat=-102)
            self.assertIn("in progress", answer)
        self.settle()
        self.assertEqual(self.used()[0], "good.ckpt")

    def test_an_owner_without_the_rights_learns_nothing(self):
        self.model("good.ckpt")
        self.workflow.write_bytes(b"")
        self.assertEqual(self.begin(user=9), {})
        self.begin(-102, active=False, user=9)
        self.assertEqual(
            self.methods("sendMessage")[-1]["text"],
            bot.translate("en", "group_activation_denied"),
        )

    def test_nobody_else_can_repair(self):
        self.model("good.ckpt")
        self.workflow.write_bytes(b"")
        self.assertEqual(self.begin(user=8), {})
        self.begin()
        for user in (8, 9, 1087968824):
            self.tap("w", user=user)
        self.assertEqual(self.workflow.read_bytes(), b"")
        number, shown = self.only(self.shown())
        real = setup_host.find_repair

        def lose(*args):
            self.admins.discard((-101, 7))  # After the press, before the repair.
            return real(*args)

        with patch.object(setup_host, "find_repair", lose):
            self.press(number, self.button(shown, "w"))
            self.settle()
        self.assertEqual(self.workflow.read_bytes(), b"")
        self.assertIn("Only the Bot owner", self.text())

    def test_the_settings_of_groups_and_topics_stay(self):
        self.usual_models()
        self.workflow.write_bytes(encoded(example()))
        group = self.activate_group()
        group.initialize_generation_settings()
        group.save_generation_settings(ckpt_name="own.ckpt", steps=33)
        group.save_topic_settings(42, {"cfg": 3.5})
        rooms = bot.group_rooms_file(-101)
        before = rooms.read_bytes()
        (self.models / "checkpoints/mine.ckpt").unlink()
        self.model("good.ckpt")
        self.begin()
        self.tap("m0")
        self.tap("w")
        self.assertEqual(rooms.read_bytes(), before)
        filled = group.generation_workflow()
        self.assertEqual(
            get_widget(find_node(filled, "CheckpointLoaderSimple"), "ckpt_name"),
            "own.ckpt",
        )
        self.assertEqual(get_widget(find_node(filled, "KSampler"), "steps"), 33)

    def test_a_queued_image_uses_the_new_default_model(self):
        self.model("mine.pth", "upscale_models")
        self.model("good.ckpt")
        self.workflow.write_bytes(encoded(example()))
        group = self.activate_group()
        queued = bot.build_workflow(group.generation_workflow(), "a cat")
        self.begin()
        self.tap("m0")
        self.tap("w")
        progress = Mock(tr=group.tr)
        with (
            patch.object(bot, "online_checkpoints", lambda: ["good.ckpt"]),
            patch.object(bot, "online_upscalers", lambda: ["mine.pth"]),
        ):
            bot.use_available_models(queued, progress)
        node = find_node(queued, "CheckpointLoaderSimple")
        self.assertEqual(get_widget(node, "ckpt_name"), "good.ckpt")
        self.assertIn("good.ckpt", progress.note)

    def test_a_reader_never_sees_half_a_file(self):
        self.model("mine.pth", "upscale_models")
        self.model("good.ckpt")
        self.model("good2.ckpt")
        done, problems = threading.Event(), []

        def read():
            while not done.is_set():
                try:
                    if not bot.workflow_works(bot.load_workflow()):
                        problems.append("does not work")
                except (OSError, ValueError) as error:
                    problems.append(error)

        self.workflow.write_bytes(encoded(example()))
        reader = threading.Thread(target=read)
        reader.start()
        self.addCleanup(reader.join)
        self.addCleanup(done.set)
        for old, new in (("mine", "good"), ("good", "good2"), ("good2", "good")) * 5:
            setup_host.replace_workflow(
                self.workflow, example(f"{new}.ckpt"), self.workflow.read_bytes()
            )
        self.assertEqual(problems, [])

    def test_the_repair_waits_for_its_turn_after_a_restart(self):
        self.model("good.ckpt")
        self.workflow.write_bytes(b"")
        group = self.activate_group()
        start = self.route.request_of(group, {"from": {"id": 7}}, {}, optional=True)
        waits = telegram_setup.Restart(start, "Installed")
        with patch.object(self.route, "tick_restart"):
            self.route.wait_for_restart(waits)
            self.begin()
            self.assertIn("restarts by itself", self.text())
            self.tap("c")
            self.begin()
            self.assertIn("must be rebuilt", self.text())

    def test_a_repair_does_not_hide_a_restart_that_waits(self):
        self.usual_models()
        self.model("good.ckpt")
        self.workflow.write_bytes(encoded(example()))
        self.route.tagger_waits = lambda: True
        self.route.restart_blocker = lambda: None
        self.route.submit_restart = Mock()
        self.route.submit_restart.return_value.done.return_value = False
        self.begin()
        number, shown = self.only(self.shown())
        self.workflow.write_bytes(b"")
        self.start()  # This check still runs when the owner presses.
        self.press(number, self.button(shown, "b"))
        self.settle()
        self.assertIsNotNone(self.button(self.only(self.shown())[1], "c"))
        self.tap("c")
        self.begin()
        self.assertIn("must be rebuilt", self.text())

    def test_a_repair_and_a_restart_never_overlap(self):
        self.model("good.ckpt")
        self.workflow.write_bytes(b"")
        self.begin()
        number, shown = self.only(self.shown())
        with telegram_setup.HOST_BUSY:
            self.press(number, self.button(shown, "w"))
            time.sleep(0.05)
            self.assertEqual(self.workflow.read_bytes(), b"")
        self.settle()
        self.assertTrue(bot.workflow_works(self.now()))

    def test_an_installation_notices_a_workflow_that_broke_meanwhile(self):
        self.usual_models()
        self.model("good.ckpt")
        self.tagger.unlink()
        self.workflow.write_bytes(encoded(example()))
        self.begin()
        self.tap("s2")
        self.workflow.write_bytes(b"")
        self.tap("i2")
        self.assertIn("must be rebuilt", self.text())
        self.assertFalse(self.tagger.exists())

    def test_long_lists_have_pages_and_fit_telegram(self):
        self.model("mine.pth", "upscale_models")
        self.workflow.write_bytes(encoded(example("x" * 240 + ".ckpt")))
        names = [f"folder-{n:02}/{'模' * 60}.ckpt" for n in range(30)]
        for name in names:
            self.model(name)
        self.begin()
        seen = []
        while True:
            shown = self.only(self.shown())[1]
            self.assertLessEqual(len(shown["text"]), 4096)
            for found in self.buttons(shown):
                self.assertLessEqual(len(found["callback_data"].encode()), 64)
                if found["callback_data"].split(":")[2].startswith("m"):
                    seen.append(found["text"])
            following = [b for b in self.buttons(shown) if b["text"].startswith("Next")]
            if not following:
                break
            self.press(self.only(self.shown())[0], following[0])
        self.assertEqual(len(set(seen)), 30)
        self.tap("m29")
        self.assertIn("folder-29", self.text())
        self.tap("w")
        self.assertEqual(self.used()[0], names[29])

    def test_an_older_message_cannot_confirm_another_model(self):
        self.model("mine.pth", "upscale_models")
        self.model("good.ckpt")
        self.model("good2.ckpt")
        self.workflow.write_bytes(encoded(example()))
        self.begin()
        number, first = self.only(self.shown())
        self.tap("m0")
        _, confirm = self.only(self.shown())
        self.assertIn("expired", self.press(number, self.button(first, "m1")))
        self.tap("p")
        self.assertIn("expired", self.press(number, self.button(confirm, "w")))
        self.tap("m1")
        self.assertIn("expired", self.press(number, self.button(confirm, "w")))
        self.tap("w")
        self.assertEqual(self.used()[0], "good2.ckpt")

    def test_a_broken_tagger_is_not_the_generation_workflow(self):
        self.usual_models()
        self.workflow.write_bytes(encoded(example()))
        self.assertEqual(self.begin(), {})
        for data in (b"", b"[]", b'{"nodes": [], "links": []}'):
            with self.subTest(data=data):
                self.calls.clear()
                self.route.panels.clear()
                self.tagger.write_bytes(data)
                shown = self.only(self.begin())[1]
                self.assertIn("tagger.local.json", shown["text"])
                self.assertNotIn("workflow.local.json", shown["text"])
                self.assertIsNone(self.button(shown, "w"))
                self.assertIsNone(self.button(shown, "s2"))
                self.assertEqual(self.tagger.read_bytes(), data)
        self.tagger.unlink()
        self.calls.clear()
        self.route.panels.clear()
        self.assertIn("WDTagger workflow", self.only(self.begin())[1]["text"])

    def test_a_host_that_cannot_be_checked_offers_no_repair(self):
        self.workflow.write_bytes(b"")
        with patch.object(setup_host, "inspect_workspace", side_effect=OSError("/x")):
            self.assertEqual(self.begin(), {})

    def test_upscaling_joins_an_unedited_workflow_of_either_version(self):
        def edited(workflow):
            set_widget(find_node(workflow, "KSampler"), "steps", 7)
            return workflow

        def renamed(workflow):
            for node in workflow["nodes"]:
                if node["type"] == "SaveImage":
                    set_widget(node, "filename_prefix", "TeleComfy_mine")
            return workflow

        plain = example(upscaler=None)
        earlier = earlier_example(plain)
        self.assertNotEqual(plain, earlier)
        self.assertIn('"TeleComfy"', json.dumps(earlier))
        for name, workflow, joined in (
            ("this version", plain, True),
            ("earlier version", earlier, True),
            ("edited", edited(deepcopy(earlier)), False),
            ("own prefix", renamed(deepcopy(earlier)), False),
        ):
            with self.subTest(name=name):
                case = RepairTest("test_a_first_installation_is_no_repair")
                case.setUp()
                self.addCleanup(case.doCleanups)
                case.model("mine.ckpt")
                case.workflow.write_bytes(encoded(workflow))
                case.begin()
                case.tap("s1")
                notice, screen = case.only(case.shown())
                case.press(notice, case.button(screen, "i1"))
                case.settle()
                now = case.now()
                hires = any(node["id"] == 108 for node in now["nodes"])
                self.assertEqual(hires, joined)
                self.assertEqual(HIRES_UPSCALER in now.get("extra", {}), not joined)


if __name__ == "__main__":
    unittest.main()
