"""Repairing the generation workflow from Telegram, with the real host setup."""

import json
import os
import shutil
import unittest
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from unittest.mock import Mock, patch

from tests.patches import patch_users
from tests.test_setup_choice import ChoiceCase, host_setup
from app.chat.bot.rooms import group_rooms_file
from app.comfy import models as comfy_models
from app.comfy import state
from app.paths import ASSETS
from app.setup import assets, repair, setting_files, setup_host, space, tagger_node
from app.setup.telegram_setup import host_run, restarts
from app.setup.telegram_setup import jobs as setup_jobs
from app.workflow import prompts as workflow_prompts
from app.workflow import settings as workflow_settings
from app.workflow.workflow_defaults import (
    HIRES_UPSCALER,
    UPSCALER_PLACEHOLDER,
    fill_models,
    find_node,
    get_widget,
    omit_example_hires,
    set_widget,
    upscale_loaders,
)

EXAMPLES = ASSETS / "examples"
DEFAULT = assets.CHECKPOINT.name
DEFAULT_UPSCALER = assets.UPSCALER.name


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
        "upscaler not chosen": example(upscaler=UPSCALER_PLACEHOLDER),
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
        patches = ExitStack()
        self.addCleanup(patches.close)
        for patcher in (
            patch.dict(os.environ, {"COMFYUI_DIR": str(self.workspace)}),
            patch.object(state, "COMFY_CLI", "comfy"),
            patch.object(state, "COMFY_DIR", self.workspace),
            patch.object(state, "WORKFLOW", self.workflow),
            patch.object(state, "TAG_WORKFLOW", self.tagger),
            patch.object(setup_jobs, "host_setup", host_setup),
            patch_users(
                (host_run, restarts), "file_lock", lambda *a, **k: nullcontext()
            ),
            patch.object(setup_host, "inspect_workspace", self.inspect),
            patch_users((setup_host, tagger_node), "install_asset", self.download),
            patch.object(setup_host, "say", lambda *a, **k: None),
            patch_users((assets, repair), "compatible_checkpoint", self.compatible),
            patch.object(
                space.shutil,
                "disk_usage",
                lambda folder: type("Disk", (), {"free": self.free}),
            ),
        ):
            patches.enter_context(patcher)

    @staticmethod
    def compatible(path):
        return path.name.startswith(("good", DEFAULT))

    def inspect(self, *args, data=None):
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
                self.assertTrue(workflow_settings.workflow_works(self.now()))
        self.assertEqual(self.downloads, [])

    def test_a_missing_file_is_rebuilt_in_a_group_that_had_one(self):
        self.model("good.ckpt")
        self.begin()
        self.assertIn("is missing", self.text())
        self.tap("w")
        self.assertIn("is repaired", min(self.shown().items())[1]["text"])
        self.assertEqual(self.used(), ("good.ckpt", []))
        self.assertEqual(self.kept(), [])

    def test_a_missing_checkpoint_can_be_replaced(self):
        original = custom()["numbers"]
        previous = self.project / "workflow.old-1.local.json"
        previous.write_bytes(encoded(example(checkpoint="previous.ckpt")))
        previous_bytes = previous.read_bytes()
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
                    self.assertEqual(
                        {path.name: path.read_bytes() for path in self.kept()},
                        {
                            "workflow.old-1.local.json": previous_bytes,
                            "workflow.old-2.local.json": encoded(original),
                        },
                    )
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
                    group_rooms_file(-101).unlink(missing_ok=True)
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

    def test_failures_leave_the_workflow_as_it_was(self):
        original = encoded(example())
        self.model("mine.pth", "upscale_models")
        self.model("good.ckpt")
        failures = {
            "download": ("d", "install_asset", ConnectionError("/secret")),
            "verification": (
                "d",
                "install_asset",
                assets.AssetVerificationError("/secret"),
            ),
            "keeping": ("m0", "keep_copy", OSError("/secret")),
            "writing": ("m0", "replace_bytes", OSError("/secret")),
            "a full disk": ("m0", "NamedTemporaryFile", OSError(28, "/secret")),
        }
        users = {
            "install_asset": (setup_host, tagger_node),
            "keep_copy": (repair, setting_files),
            "replace_bytes": (repair, setting_files),
            "NamedTemporaryFile": (setting_files,),
        }
        for name, (choice, function, error) in failures.items():
            with self.subTest(name):
                self.calls.clear()
                self.route.panels.clear()
                self.workflow.write_bytes(original)
                self.begin()
                self.tap(choice)
                with patch_users(users[function], function, side_effect=error):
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
        works = workflow_settings.workflow_works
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

                with patch.object(setup_jobs, "workflow_works", broken):
                    real = setting_files.json_replace

                    def save(path, value, data):
                        real(path, value, data)
                        if last is not None:
                            path.write_bytes(last)

                    with patch_users(
                        (setup_host, repair, setting_files), "json_replace", save
                    ):
                        number, shown = self.only(self.shown())
                        self.press(number, self.button(shown, "w"))
                        self.route.job[2].exception(timeout=5)
                self.route.tick()
                self.settle()
                self.assertEqual(self.workflow.read_bytes(), last or original)
                self.assertEqual(self.kept()[0].read_bytes(), original)
                self.assertNotIn("is repaired", self.text())

    SETTINGS = (
        *("rooms.json", "rooms.-101.json", "topic-sessions.-101.local.json"),
        *("owner.local.json", "forced-prompts.local.json", "tagger.local.json"),
        ".env",
    )
    MINE = b'{"mine": 1}'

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
        with host_run.HOST_BUSY:
            number, shown = self.only(self.shown())
            self.press(number, self.button(shown, "w"))
            other, shown = self.only(self.shown(-102))
            answer = self.press(other, self.button(shown, "w"), chat=-102)
            self.assertIn("in progress", answer)
        self.settle()
        self.assertEqual(self.used()[0], "good.ckpt")

    def test_nobody_else_can_repair(self):
        self.model("good.ckpt")
        self.workflow.write_bytes(b"")
        self.assertEqual(self.begin(user=8), {})
        self.begin()
        for user in (8, 9, 1087968824):
            self.tap("w", user=user)
        self.assertEqual(self.workflow.read_bytes(), b"")
        number, shown = self.only(self.shown())
        real = repair.find_repair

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
        rooms = group_rooms_file(-101)
        before = json.loads(rooms.read_bytes())
        (self.models / "checkpoints/mine.ckpt").unlink()
        self.model("good.ckpt")
        self.begin()
        self.tap("m0")
        self.tap("w")
        (started,) = group.panel_ids(29, "started")
        before["panel_messages"] = [[29, "started", [started]]]
        self.assertEqual(json.loads(rooms.read_bytes()), before)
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
        queued = workflow_prompts.build_workflow(group.generation_workflow(), "a cat")
        self.begin()
        self.tap("m0")
        self.tap("w")
        progress = Mock(tr=group.tr)
        with (
            patch.object(comfy_models, "online_checkpoints", lambda: ["good.ckpt"]),
            patch.object(comfy_models, "online_upscalers", lambda: ["mine.pth"]),
        ):
            comfy_models.use_available_models(queued, progress)
        node = find_node(queued, "CheckpointLoaderSimple")
        self.assertEqual(get_widget(node, "ckpt_name"), "good.ckpt")
        self.assertIn("good.ckpt", progress.note)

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


if __name__ == "__main__":
    unittest.main()
