import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from functools import partial
from itertools import product
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

import bot
from tests.bot_files import bot_files
import comfy_launch
import setup_host
import upgrade
from tests.workflows import EXAMPLES
from upgrade import DONE, REMOVED, upgrade_settings
from workflow_defaults import (
    CHECKPOINT_PLACEHOLDER,
    HIRES_UPSCALER,
    UPSCALER_PLACEHOLDER,
    fill_models,
    omit_example_hires,
)

# Everything that the upgrade writes goes through these.
WRITERS = (
    (upgrade, "json_new"),
    (upgrade, "write_json"),
    (setup_host, "json_replace"),
    (setup_host, "atomic_new"),
)


class UpgradeTest(unittest.TestCase):
    """Settings from a version that kept them in the environment."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "TeleChant"
        self.root.mkdir()
        self.workflow = self.root / "workflow.local.json"
        self.tagger = self.root / "tagger.local.json"
        self.example = json.loads((EXAMPLES / "text-to-image-hires.json").read_bytes())

    def models(self):
        workflow = bot.load_workflow(self.workflow)
        loader = bot.find_node(workflow, "CheckpointLoaderSimple")
        named = {
            value
            for node in workflow["nodes"]
            if node["type"] in ("CheckpointLoaderSimple", "UpscaleModelLoader")
            for value in node["widgets_values_named"].values()
        }
        upscalers = bot.upscale_names(workflow)
        checkpoint = bot.get_widget(loader, "ckpt_name")
        self.assertEqual(named, {checkpoint, *upscalers})
        return checkpoint, *upscalers

    def upgrade(self, **values):
        """Return the messages of a first upgrade."""
        (self.root / DONE).unlink(missing_ok=True)
        return " ".join(upgrade_settings(self.root, values, self.root))

    def local_files(self):
        return {path.name: path.read_bytes() for path in self.root.iterdir()}

    def old_files(self):
        old = self.root.parent / "mine.json"
        old_tagger = self.root.parent / "tagger.json"
        fill_models(self.example, checkpoint="a.safetensors", upscaler="a.pth")
        old.write_text(json.dumps(self.example))
        old_tagger.write_bytes((EXAMPLES / "image-to-text.json").read_bytes())
        return old, old_tagger

    def test_the_workflows_in_use_are_taken_over_once(self):
        old, old_tagger = self.old_files()
        before = old.read_bytes(), old_tagger.read_bytes()
        names = {"COMFY_WORKFLOW": str(old), "COMFY_TAG_WORKFLOW": str(old_tagger)}
        messages = self.upgrade(**names)
        self.assertIn("COMFY_WORKFLOW, COMFY_TAG_WORKFLOW", messages)
        self.assertNotIn(str(self.root.parent), messages)
        self.assertEqual(bot.load_workflow(self.workflow), self.example)
        self.assertEqual(
            bot.load_workflow(self.tagger), json.loads(old_tagger.read_bytes())
        )
        self.assertEqual((old.read_bytes(), old_tagger.read_bytes()), before)

        # Whatever the host does later stays, even deleting a file.
        self.workflow.write_text("{}")
        self.tagger.unlink()
        done = self.local_files()
        self.assertEqual(len(upgrade_settings(self.root, names, self.root)), 1)
        self.assertEqual(self.local_files(), done)

    def test_other_files_with_the_same_name_are_kept(self):
        old, old_tagger = self.old_files()
        self.workflow.write_text('{"nodes": [], "mine": 1}')
        self.tagger.write_text("broken")
        taken = self.root / "workflow.old-1.local.json"
        taken.write_text("earlier")
        messages = self.upgrade(
            COMFY_WORKFLOW=str(old), COMFY_TAG_WORKFLOW=str(old_tagger)
        )
        self.assertIn("workflow.old-2.local.json", messages)
        files = self.local_files()
        self.assertEqual(files["workflow.old-1.local.json"], b"earlier")
        self.assertEqual(
            files["workflow.old-2.local.json"], b'{"nodes": [], "mine": 1}'
        )
        self.assertEqual(files["tagger.old-1.local.json"], b"broken")
        self.assertEqual(bot.load_workflow(self.workflow), self.example)

        # The same content needs no copy.
        self.workflow.write_text(json.dumps(self.example, indent=9))
        before = self.local_files()
        self.upgrade(COMFY_WORKFLOW=str(old), COMFY_TAG_WORKFLOW=str(old_tagger))
        self.assertEqual(self.local_files(), before)

    def test_a_problem_with_one_part_does_not_hold_back_the_others(self):
        old, old_tagger = self.old_files()
        good = old_tagger.read_bytes()
        names = {"COMFY_WORKFLOW": str(old), "COMFY_TAG_WORKFLOW": str(old_tagger)}
        for text in ("{", "[]", "{}", '{"nodes": 3}', None):
            with self.subTest(tagger=text):
                for path in self.root.iterdir():
                    path.unlink()
                self.workflow.write_text('{"nodes": [], "mine": 1}')
                self.tagger.write_text('{"nodes": [], "mine": 2}')
                old_tagger.unlink(missing_ok=True)
                if text is not None:
                    old_tagger.write_text(text)
                messages = upgrade_settings(self.root, names, self.root)
                failed = [line for line in messages if "Could not take over" in line]
                self.assertEqual(len(failed), 1)
                self.assertIn("into tagger.local.json", failed[0])
                self.assertIn("Check COMFY_TAG_WORKFLOW", failed[0])
                # This one is still needed, so nobody should delete it yet.
                self.assertTrue(messages[-1].endswith("delete them: COMFY_WORKFLOW."))
                self.assertEqual(bot.load_workflow(self.workflow), self.example)
                self.assertEqual(self.tagger.read_text(), '{"nodes": [], "mine": 2}')

                # After a repair, only the missing part is taken over.
                self.workflow.write_text("edited since")
                old_tagger.write_bytes(good)
                upgrade_settings(self.root, names, self.root)
                self.assertEqual(self.workflow.read_text(), "edited since")
                self.assertEqual(bot.load_workflow(self.tagger), json.loads(good))

    def test_repeated_failures_keep_one_copy_of_the_old_file(self):
        old, _ = self.old_files()
        mine = b'{"nodes": [], "mine": 1}'
        self.workflow.write_bytes(mine)
        names = {"COMFY_WORKFLOW": str(old)}
        for _ in range(3):
            with patch.object(setup_host, "json_replace", side_effect=OSError("full")):
                messages = upgrade_settings(self.root, names, self.root)
            self.assertIn("Could not take over", messages[0])
            files = self.local_files()
            files.pop(DONE)
            self.assertEqual(
                files,
                {"workflow.local.json": mine, "workflow.old-1.local.json": mine},
            )
        upgrade_settings(self.root, names, self.root)
        self.assertEqual(bot.load_workflow(self.workflow), self.example)
        kept = self.root / "workflow.old-1.local.json"
        self.assertEqual(kept.read_bytes(), mine)
        self.assertFalse((self.root / "workflow.old-2.local.json").exists())

    def test_an_unusable_file_with_a_new_name_does_not_stop_the_other(self):
        """The old tagger was broken, and its file makes way for the workflow."""
        old, _ = self.old_files()
        for text in ("{", None):
            with self.subTest(text=text):
                for path in self.root.iterdir():
                    path.unlink()
                if text is not None:
                    self.workflow.write_text(text)
                names = {
                    "COMFY_WORKFLOW": str(old),
                    "COMFY_TAG_WORKFLOW": str(self.workflow),
                }
                messages = upgrade_settings(self.root, names, self.root)
                self.assertIn("into tagger.local.json", messages[0])
                for _ in range(2):  # The next start must not mistake one for the other.
                    self.assertEqual(bot.load_workflow(self.workflow), self.example)
                    self.assertFalse(self.tagger.exists())
                    upgrade_settings(self.root, names, self.root)

    def test_old_files_can_have_the_new_names(self):
        """Writing one part must not change what the other one still reads."""
        old, old_tagger = self.old_files()
        images, tags = old.read_text(), old_tagger.read_text()
        for workflow, tagger in (
            (old, self.workflow),
            (self.tagger, old_tagger),
            (self.tagger, self.workflow),
        ):
            names = {"COMFY_WORKFLOW": str(workflow), "COMFY_TAG_WORKFLOW": str(tagger)}
            # Without a failure, and with one at each write followed by a restart.
            for stop in (None, *range(7)):
                with self.subTest(workflow=workflow, tagger=tagger, stop=stop):
                    for path in self.root.iterdir():
                        path.unlink()
                    old.write_text(images)
                    old_tagger.write_text(tags)
                    workflow.write_text(images)
                    tagger.write_text(tags)
                    count = iter(range(99))

                    def once(real, *args):
                        if next(count) == stop:
                            raise OSError("disk full")
                        return real(*args)

                    with ExitStack() as stack:
                        for module, name in WRITERS:
                            call = partial(once, getattr(module, name))
                            stack.enter_context(patch.object(module, name, call))
                        upgrade_settings(self.root, names, self.root)
                    upgrade_settings(self.root, names, self.root)
                    self.assertEqual(
                        json.loads(self.workflow.read_bytes()), json.loads(images)
                    )
                    self.assertEqual(
                        json.loads(self.tagger.read_bytes()), json.loads(tags)
                    )

    def test_files_that_no_setting_uses_are_not_read(self):
        old, _ = self.old_files()
        self.tagger.write_text("{")
        messages = self.upgrade(COMFY_WORKFLOW=str(old))
        self.assertNotIn("Could not", messages)
        self.assertEqual(bot.load_workflow(self.workflow), self.example)
        self.assertEqual(self.tagger.read_text(), "{")
        self.workflow.write_text("{")
        messages = self.upgrade(COMFY_OUTPUT_DIR=str(self.root.parent))
        self.assertNotIn("Could not", messages)
        self.assertTrue((self.root / comfy_launch.FOLDERS).is_file())

    def test_a_broken_list_of_finished_parts_counts_as_finished(self):
        old, old_tagger = self.old_files()
        self.workflow.write_text("mine")
        wrong = json.dumps(dict.fromkeys(upgrade.PARTS, True))
        for text in ("{", "[]", wrong):
            with self.subTest(text=text):
                (self.root / DONE).write_text(text)
                before = self.local_files()
                upgrade_settings(
                    self.root,
                    {
                        "COMFY_WORKFLOW": str(old),
                        "COMFY_TAG_WORKFLOW": str(old_tagger),
                        "COMFY_OUTPUT_DIR": str(self.root),
                    },
                    self.root,
                )
                self.assertEqual(self.local_files(), before)

    def test_a_failed_write_is_finished_at_the_next_start(self):
        """A file has its old or its new content, and never something else."""
        old, old_tagger = self.old_files()
        names = {
            "COMFY_WORKFLOW": str(old),
            "COMFY_TAG_WORKFLOW": str(old_tagger),
            "COMFY_OUTPUT_DIR": str(self.root),
        }
        mine = {
            "workflow.local.json": b'{"nodes": [], "mine": 1}',
            "tagger.local.json": b'{"nodes": [], "mine": 2}',
        }
        new = {
            "workflow.local.json": self.example,
            "tagger.local.json": json.loads(old_tagger.read_bytes()),
        }
        for stays_full, stop in product((False, True), range(9)):
            with self.subTest(stop=stop, stays_full=stays_full):
                for path in self.root.iterdir():
                    path.unlink()
                for name, data in mine.items():
                    (self.root / name).write_bytes(data)
                count = iter(range(99))

                def full(real, *args):
                    number = next(count)
                    if number == stop or (stays_full and number > stop):
                        raise OSError("disk full")
                    return real(*args)

                with ExitStack() as stack:
                    for module, name in WRITERS:
                        call = partial(full, getattr(module, name))
                        stack.enter_context(patch.object(module, name, call))
                    messages = upgrade_settings(self.root, names, self.root)
                self.assertGreater(next(count), stop)
                self.assertIn("Could not take over", " ".join(messages))
                for name, data in mine.items():
                    current = (self.root / name).read_bytes()
                    self.assertTrue(current == data or json.loads(current) == new[name])
                    self.assertIn(data, self.local_files().values())
                # The old files are not needed any more, unless nothing was saved.
                if (self.root / DONE).exists():
                    names = dict.fromkeys(names, str(self.root / "gone"))
                upgrade_settings(self.root, names, self.root)
                for name, value in new.items():
                    self.assertEqual(bot.load_workflow(self.root / name), value)
                    self.assertIn(mine[name], self.local_files().values())
                self.assertTrue((self.root / comfy_launch.FOLDERS).is_file())
                self.assertEqual(
                    json.loads((self.root / DONE).read_text()),
                    dict.fromkeys(upgrade.PARTS),
                )
                names = {
                    "COMFY_WORKFLOW": str(old),
                    "COMFY_TAG_WORKFLOW": str(old_tagger),
                    "COMFY_OUTPUT_DIR": str(self.root),
                }

    @unittest.skipIf(os.name == "nt", "Needs links")
    def test_crossed_names_are_recognized_in_every_form(self):
        old, _ = self.old_files()
        link = self.root.parent / "link.json"
        link.symlink_to(self.workflow)
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.root)
        tags = {"nodes": [], "tags": True}
        for tagger in (str(self.workflow), "workflow.local.json", str(link)):
            with self.subTest(tagger=tagger):
                for path in self.root.iterdir():
                    path.unlink()
                self.workflow.write_text(json.dumps(tags))
                self.upgrade(COMFY_WORKFLOW=str(old), COMFY_TAG_WORKFLOW=tagger)
                self.assertEqual(bot.load_workflow(self.workflow), self.example)
                self.assertEqual(bot.load_workflow(self.tagger), tags)

    def test_a_workflow_that_is_repaired_later_is_still_taken_over(self):
        old, _ = self.old_files()
        tags = {"nodes": [], "tags": True}
        self.workflow.write_text(json.dumps(tags))
        old.write_text("{")
        names = {"COMFY_WORKFLOW": str(old), "COMFY_TAG_WORKFLOW": str(self.workflow)}
        upgrade_settings(self.root, names, self.root)
        self.assertEqual(bot.load_workflow(self.tagger), tags)
        old.write_text(json.dumps(self.example))
        upgrade_settings(self.root, names, self.root)
        self.assertEqual(bot.load_workflow(self.workflow), self.example)
        self.assertEqual(bot.load_workflow(self.tagger), tags)

    @unittest.skipIf(os.name == "nt", "Needs links")
    def test_a_link_to_a_kept_file_does_not_lose_it(self):
        old, _ = self.old_files()
        kept = self.root / "workflow.old-1.local.json"
        kept.write_text('{"nodes": [], "only": 1}')
        self.workflow.symlink_to(kept)
        self.upgrade(COMFY_WORKFLOW=str(old))
        self.assertEqual(bot.load_workflow(self.workflow), self.example)
        self.assertEqual(kept.read_text(), '{"nodes": [], "only": 1}')

    @unittest.skipIf(os.name == "nt", "Needs links")
    def test_a_link_to_the_other_file_does_not_mix_them_up(self):
        old, old_tagger = self.old_files()
        self.workflow.write_text('{"nodes": []}')
        self.tagger.symlink_to(self.workflow)
        self.upgrade(COMFY_WORKFLOW=str(old), COMFY_TAG_WORKFLOW=str(old_tagger))
        self.assertEqual(bot.load_workflow(self.workflow), self.example)
        self.assertEqual(
            bot.load_workflow(self.tagger), json.loads(old_tagger.read_bytes())
        )

    def test_old_files_with_the_names_of_the_records_are_kept(self):
        fill_models(self.example, checkpoint="a.safetensors", upscaler="a.pth")
        content = json.dumps(self.example).encode()
        for name in (DONE, comfy_launch.FOLDERS):
            with self.subTest(name=name):
                for path in self.root.iterdir():
                    path.unlink()
                source = self.root / name
                source.write_bytes(content)
                names = {
                    "COMFY_WORKFLOW": str(source),
                    "COMFY_OUTPUT_DIR": str(self.root),
                }
                for _ in range(2):
                    upgrade_settings(self.root, names, self.root)
                    self.assertEqual(bot.load_workflow(self.workflow), self.example)
                    kept = [data for data in self.local_files().values()]
                    self.assertEqual(kept.count(content), 1)
        # Any other content that is not a record of the folders is kept as well.
        source.write_bytes(b"[1]")
        (self.root / DONE).unlink()
        upgrade_settings(self.root, {"COMFY_OUTPUT_DIR": str(self.root)}, self.root)
        self.assertIn(b"[1]", self.local_files().values())
        self.assertNotEqual(source.read_bytes(), b"[1]")

    def test_a_record_that_cannot_be_read_is_not_a_finished_upgrade(self):
        old, _ = self.old_files()
        self.workflow.write_text("mine")
        record = self.root / DONE
        record.write_text("{}")
        real = Path.read_bytes

        def denied(path):
            if path == record:
                raise PermissionError("denied")
            return real(path)

        names = {"COMFY_WORKFLOW": str(old)}
        with patch.object(Path, "read_bytes", denied):
            [message] = upgrade_settings(self.root, names, self.root)
        self.assertIn("Could not check the upgrade", message)
        self.assertNotIn("delete", message)
        self.assertEqual(self.workflow.read_text(), "mine")
        upgrade_settings(self.root, names, self.root)
        self.assertEqual(bot.load_workflow(self.workflow), self.example)

    def test_the_same_workflow_in_another_encoding_is_replaced(self):
        """The Bot only reads UTF-8, so the content alone does not decide."""
        old, _ = self.old_files()
        for encoding in ("utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                for path in self.root.iterdir():
                    path.unlink()
                data = json.dumps(self.example).encode(encoding)
                self.workflow.write_bytes(data)
                self.upgrade(COMFY_WORKFLOW=str(old))
                self.assertEqual(bot.load_workflow(self.workflow), self.example)
                self.assertIn(data, self.local_files().values())

    def test_a_path_of_an_unknown_user_does_not_stop_the_start(self):
        self.workflow.write_text("mine")
        names = {"COMFY_WORKFLOW": "~nobody_here/x.json"}
        for _ in range(2):
            self.assertIn("Could not", upgrade_settings(self.root, names, self.root)[0])
            self.assertEqual(self.workflow.read_text(), "mine")
        (self.root / DONE).write_text(json.dumps(dict.fromkeys(upgrade.PARTS)))
        self.assertEqual(len(upgrade_settings(self.root, names, self.root)), 1)

    def test_only_known_parts_are_written(self):
        (self.root / DONE).write_text('{"other.json": {"nodes": []}}')
        upgrade_settings(self.root, {}, self.root)
        self.assertFalse((self.root / "other.json").exists())

    def test_folders_that_comfyui_reported_since_are_kept(self):
        names = {"COMFY_OUTPUT_DIR": str(self.root.parent)}
        folders = self.root / comfy_launch.FOLDERS
        real = upgrade.write_json

        def fail(path, value):
            if path == folders:
                raise OSError("disk full")
            real(path, value)

        reported = {"for": [], "input": "/new", "output": "/new"}
        state = self.root / DONE
        for current in (None, reported):
            with self.subTest(reported=current is not None):
                folders.unlink(missing_ok=True)
                state.unlink(missing_ok=True)
                with patch.object(upgrade, "write_json", fail):
                    upgrade_settings(self.root, names, self.root)
                saved = json.loads(state.read_text())[folders.name]
                self.assertIsNotNone(saved)
                self.assertFalse(folders.exists())
                if current is not None:
                    folders.write_text(json.dumps(current))
                upgrade_settings(
                    self.root, {**names, "COMFYUI_PORT": "8000"}, self.root
                )
                self.assertFalse((self.root / "comfy-folders-8000.local.json").exists())
                self.assertEqual(json.loads(folders.read_text()), current or saved)
                self.assertIsNone(json.loads(state.read_text())[folders.name])

    def test_messages_never_contain_a_workflow_or_a_path(self):
        old, old_tagger = self.old_files()
        node = bot.prompt_node(self.example, "positive")
        bot.set_widget(node, "text", "secret prompt")
        old.write_text(json.dumps(self.example))
        names = {"COMFY_WORKFLOW": str(old), "COMFY_TAG_WORKFLOW": str(old_tagger)}
        for stop in range(8):
            with self.subTest(stop=stop):
                for path in self.root.iterdir():
                    path.unlink()
                count = iter(range(99))

                def fail(real, *args):
                    if next(count) == stop:
                        raise OSError(f"disk full: {args}")
                    return real(*args)

                with ExitStack() as stack:
                    for module, name in WRITERS:
                        call = partial(fail, getattr(module, name))
                        stack.enter_context(patch.object(module, name, call))
                    messages = " ".join(upgrade_settings(self.root, names, self.root))
                self.assertNotIn("secret", messages)
                self.assertNotIn(str(self.root.parent), messages)
        upgrade_settings(self.root, names, self.root)
        self.assertNotIn("secret", (self.root / DONE).read_text())

    def test_a_full_disk_says_nothing_without_old_settings(self):
        with patch.object(upgrade, "write_json", side_effect=OSError("disk full")):
            self.assertEqual(upgrade_settings(self.root, {}, self.root), [])

    def test_an_interrupted_upgrade_loses_nothing(self):
        """The process ends at any write, before or after it, without cleaning up."""
        old, old_tagger = self.old_files()
        names = {"COMFY_WORKFLOW": str(old), "COMFY_TAG_WORKFLOW": str(old_tagger)}
        mine = {
            "workflow.local.json": b'{"nodes": [], "mine": 1}',
            "tagger.local.json": b'{"nodes": [], "mine": 2}',
        }
        for stop, after in product(range(7), (False, True)):
            with self.subTest(stop=stop, after=after):
                for path in self.root.iterdir():
                    path.unlink()
                for name, data in mine.items():
                    (self.root / name).write_bytes(data)
                count = iter(range(99))

                def interrupted(real, *args):
                    last = next(count) == stop
                    if last and not after:
                        raise KeyboardInterrupt
                    real(*args)
                    if last:
                        raise KeyboardInterrupt

                with ExitStack() as stack, self.assertRaises(KeyboardInterrupt):
                    for module, name in WRITERS:
                        call = partial(interrupted, getattr(module, name))
                        stack.enter_context(patch.object(module, name, call))
                    upgrade_settings(self.root, names, self.root)
                for data in mine.values():
                    self.assertIn(data, self.local_files().values())
                upgrade_settings(self.root, names, self.root)
                self.assertEqual(
                    json.loads((self.root / DONE).read_text()),
                    dict.fromkeys(upgrade.PARTS),
                )
                self.assertEqual(bot.load_workflow(self.workflow), self.example)
                self.assertEqual(
                    bot.load_workflow(self.tagger), json.loads(old_tagger.read_bytes())
                )
                for data in mine.values():
                    self.assertIn(data, self.local_files().values())

    def test_the_models_in_use_are_written_into_the_workflow(self):
        setup = {
            "COMFY_SETUP_CHECKPOINT": "setup.safetensors",
            "COMFY_SETUP_UPSCALER": "setup.pth",
        }
        gone = {"COMFY_SETUP_MISSING_CHECKPOINT": "gone.safetensors"}
        chosen = {"COMFY_UPSCALE_MODEL": "chosen.pth"}
        for current, values, expected in (
            (
                (CHECKPOINT_PLACEHOLDER, UPSCALER_PLACEHOLDER),
                setup,
                ("setup.safetensors", "setup.pth"),
            ),
            (
                ("gone.safetensors", UPSCALER_PLACEHOLDER),
                {**setup, **gone, **chosen},
                ("setup.safetensors", "chosen.pth"),
            ),
            (
                ("own.safetensors", "own.pth"),
                {**setup, "COMFY_SETUP_MISSING_CHECKPOINT": ""},
                ("own.safetensors", "own.pth"),
            ),
            # This setting came before the model in the workflow.
            (
                ("own.safetensors", "own.pth"),
                {**setup, **gone, **chosen},
                ("own.safetensors", "chosen.pth"),
            ),
        ):
            with self.subTest(current=current, values=values):
                workflow = json.loads(json.dumps(self.example))
                fill_models(workflow, checkpoint=current[0], upscaler=current[1])
                self.workflow.write_text(json.dumps(workflow))
                self.upgrade(**values)
                self.assertEqual(self.models(), expected)

    def test_a_workflow_without_hires_keeps_the_upscaler_for_the_button(self):
        omit_example_hires(self.example)
        self.workflow.write_text(json.dumps(self.example))
        upgrade_settings(self.root, {"COMFY_SETUP_UPSCALER": "setup.pth"}, self.root)
        workflow = bot.load_workflow(self.workflow)
        self.assertEqual(workflow["extra"][HIRES_UPSCALER], "setup.pth")
        with (
            patch.object(bot, "WORKFLOW", self.workflow),
            patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"),
            patch.object(bot.Bot, "queue_job") as queue,
        ):
            group = bot.Bot("", -101, None, None, SimpleQueue())
            self.assertEqual(
                group.upscale_effective(None),
                (("setup.pth",), "upscale_source_workflow"),
            )
            # An image has no such note, and still offers the button.
            image = {"1": {"class_type": "SaveImage", "inputs": {}}}
            group.queue_image_reply({}, image, Mock())
            self.assertTrue(queue.call_args.args[1].keywords["can_upscale"])

    def test_every_removed_setting_is_listed(self):
        names = {
            "COMFY_WORKFLOW",
            "COMFY_TAG_WORKFLOW",
            "COMFY_UPSCALE_MODEL",
            "COMFY_SETUP_BACKEND",
            "TELECOMFY_SETUP_ADMINS",
            "TELECOMFY_TELEGRAM_TRANSPORT",
            "COMFY_SETUP_CHECKPOINT",
            "COMFY_SETUP_MISSING_CHECKPOINT",
            "COMFY_SETUP_UPSCALER",
            "COMFY_SETUP_WITH_UPSCALE",
            "COMFY_SETUP_WITH_TAGGER",
            "COMFY_INPUT_DIR",
            "COMFY_OUTPUT_DIR",
        }
        self.assertEqual(set(REMOVED), names)

    def test_nothing_happens_without_old_settings(self):
        self.workflow.write_text(json.dumps(self.example))
        before = self.workflow.read_bytes()
        self.assertEqual(self.upgrade(COMFYUI_DIR="/x"), "")
        self.assertEqual(self.workflow.read_bytes(), before)
        self.assertTrue((self.root / DONE).is_file())

    def test_a_broken_workflow_does_not_stop_the_start(self):
        for text in ("{", "[]", '{"nodes": [], "links": []}', '{"nodes": [{}]}'):
            with self.subTest(text=text):
                self.workflow.write_text(text)
                messages = upgrade_settings(
                    self.root, {"COMFY_SETUP_CHECKPOINT": "a.safetensors"}, self.root
                )
                self.assertIn("Could not take over", messages[-1])
                self.assertEqual(self.workflow.read_text(), text)
                self.assertEqual(self.upgrade(COMFYUI_DIR="/x"), "")
                (self.root / DONE).unlink()

    def test_the_bot_and_the_installer_both_upgrade_first(self):
        env = {"TELEGRAM_BOT_TOKEN": "x", "COMFY_IDLE_MINUTES": "no"}
        env |= dict.fromkeys(REMOVED, "")
        with (
            patch.dict(os.environ, env, clear=True),
            bot_files(self.root),
            patch.object(bot, "startup_issues", return_value=[]),
            patch.object(bot, "comfy_configured", return_value=False),
            self.assertLogs(level="WARNING") as logs,
            self.assertRaises(SystemExit),
        ):
            bot.main()
        for name in REMOVED:
            self.assertIn(name, logs.output[0])

        order = Mock()
        with (
            patch.object(setup_host, "ROOT", self.root),
            patch.object(setup_host, "HOST_LOCK", self.root / "lock"),
            patch("upgrade.upgrade_settings", order.upgrade),
            patch.object(setup_host, "setup", order.setup),
            patch("sys.argv", ["setup_host.py", "--yes"]),
            patch.dict(os.environ, {"COMFY_WORKFLOW": "/x"}, clear=True),
        ):
            order.upgrade.return_value = []
            order.setup.return_value.failures = {}
            setup_host.main()
        self.assertEqual([call[0] for call in order.mock_calls], ["upgrade", "setup"])
        self.assertEqual(order.upgrade.call_args.args[1]["COMFY_WORKFLOW"], "/x")


class ComfyFolderTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.workspace = self.root / "ComfyUI"

    def test_folders_follow_the_launch_arguments(self):
        base = self.workspace
        for args, expected in (
            ([], (base / "input", base / "output")),
            (["--listen", "--cpu"], (base / "input", base / "output")),
            (
                ["--output-directory", str(self.root / "o"), "--cpu"],
                (base / "input", self.root / "o"),
            ),
            (
                [f"--input-directory={self.root / 'i'}"],
                (self.root / "i", base / "output"),
            ),
            (["--output-directory", "own"], (base / "input", base / "own")),
            (
                ["--base-directory", str(self.root / "b"), "--input-directory", "i"],
                (base / "i", self.root / "b" / "output"),
            ),
            (["--output-directory"], (base / "input", base / "output")),
        ):
            with self.subTest(args=args):
                self.assertEqual(comfy_launch.comfy_folders(base, args), expected)

    def test_folders_and_python_agree_about_a_portable_bundle(self):
        bundle = self.workspace.parent
        (bundle / "python_embeded").mkdir()
        (bundle / "python_embeded" / "python.exe").touch()
        for name, system in product(
            ("ComfyUI", "Other"), ("Windows", "Linux", "Darwin")
        ):
            workspace = bundle / name
            for python in ("bin/python", "Scripts/python.exe"):
                path = workspace / ".venv" / python
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            portable = comfy_launch.interpreter(workspace, system, {})[2]
            self.assertEqual(portable, (name, system) == ("ComfyUI", "Windows"))
            with (
                self.subTest(name=name, system=system),
                patch.object(comfy_launch.platform, "system", return_value=system),
            ):
                start = bundle if portable else workspace
                self.assertEqual(
                    comfy_launch.comfy_folders(workspace, ["--base-directory", "b"]),
                    (start / "b" / "input", start / "b" / "output"),
                )
                self.assertEqual(
                    comfy_launch.model_folders(workspace, ["--base-directory", "b"]),
                    (start / "b", False),
                )

    def use_folders(self, answer, args=()):
        """Return the output and input folders after one look at ComfyUI."""
        with (
            patch.multiple(
                bot,
                COMFY_DIR=self.workspace,
                COMFY_ARGS=list(args),
                COMFY_FOLDERS=self.root / "folders.json",
                INPUT=None,
                OUTPUT=None,
            ),
            patch.object(bot, "request_json", side_effect=[answer]),
        ):
            bot.use_comfy_folders()
            return bot.OUTPUT, bot.INPUT

    def test_the_running_comfyui_decides_and_is_remembered(self):
        own, running = self.root / "own", self.root / "running"
        args = ["--output-directory", str(own)]
        inputs = self.workspace / "input"
        off = OSError("off")
        report = {"system": {"argv": ["main.py", "--output-directory", str(running)]}}
        for answer in (off, {"system": {}}, {"system": {"argv": "main.py"}}, {}):
            with self.subTest(answer=answer):
                self.assertEqual(self.use_folders(answer, args), (own, inputs))
        self.assertEqual(self.use_folders(report, args), (running, inputs))
        # It stays after ComfyUI stops, but not for another configuration.
        self.assertEqual(self.use_folders(off, args), (running, inputs))
        self.assertEqual(self.use_folders(off), (self.workspace / "output", inputs))
        default = {"system": {"argv": ["main.py"]}}
        self.use_folders(default, args)
        self.assertEqual(
            self.use_folders(off, args), (self.workspace / "output", inputs)
        )
        (self.root / "folders.json").write_text("{")
        self.assertEqual(self.use_folders(off, args), (own, inputs))
        with (
            patch.object(bot, "remember_folders", side_effect=PermissionError),
            self.assertLogs(level="WARNING"),
        ):
            self.assertEqual(self.use_folders(report, args), (running, inputs))

    def test_the_folders_are_read_whenever_comfyui_appears(self):
        idle = {"queue_running": [], "queue_pending": []}
        with (
            patch.object(bot, "COMFY_RUNNING", False),
            patch.object(bot, "use_comfy_folders") as look,
            patch.object(bot, "request_json") as api,
        ):
            for answer, looks in (
                (OSError("off"), 0),
                (idle, 1),
                (idle, 1),
                (OSError("off"), 1),
                (idle, 2),
            ):
                api.side_effect = [answer]
                bot.comfy_queue()
                self.assertEqual(look.call_count, looks)

    def test_jobs_start_comfyui_before_they_use_its_folders(self):
        right, wrong, used = self.root / "right", self.root / "wrong", []
        right.mkdir()

        def start(_progress):
            bot.INPUT = bot.OUTPUT = right

        def tag(name, *_):
            self.assertTrue((right / name).is_file())
            return "cat"

        group = bot.Bot("", -101, None, None, SimpleQueue())
        with (
            patch.multiple(bot, INPUT=wrong, OUTPUT=wrong),
            patch.object(bot, "start_comfy", start),
            patch.object(bot, "tag_image", tag),
            patch.object(bot, "place_images"),
            patch.object(bot, "render", side_effect=bot.Cancelled),
            patch.object(bot.Bot, "output_folder", lambda *_: used.append(bot.OUTPUT)),
        ):
            self.assertEqual(bot.describe(b"x", 0.3, Mock()), "cat")
            bot.OUTPUT = wrong
            group.render_and_reply({}, {}, Mock())
        self.assertEqual(used, [right])

    def test_the_old_folders_are_used_until_comfyui_reports(self):
        root = self.root / "TeleChant"
        root.mkdir()
        old = {"COMFYUI_DIR": str(self.workspace), "COMFY_OUTPUT_DIR": str(self.root)}
        upgrade_settings(root, old, root)
        saved = comfy_launch.known_folders(
            root / comfy_launch.FOLDERS,
            self.workspace,
            comfy_launch.parse_launch_args(comfy_launch.DEFAULT_ARGS),
        )
        self.assertEqual(saved, (self.workspace / "input", self.root))

    def test_old_folder_settings_have_no_effect(self):
        idle = Mock(pending=Mock(return_value=0))
        env = {"COMFY_OUTPUT_DIR": "/nowhere", "COMFY_INPUT_DIR": "/nowhere"}
        names = ("COMFY_DIR", "COMFY_ARGS", "INPUT", "OUTPUT", "CHECKPOINTS")
        with (
            patch.multiple(bot, **{name: getattr(bot, name) for name in names}),
            patch.object(bot, "COMFY_FOLDERS", self.root / "folders.json"),
            patch.dict(os.environ, env),
            patch.object(bot, "request_json", side_effect=OSError),
        ):
            values = {"COMFYUI_DIR": self.workspace, "COMFY_LAUNCH_ARGS": "--cpu"}
            self.assertTrue(bot.apply_setup_config(values, idle))
            self.assertEqual(bot.OUTPUT, self.workspace / "output")
            self.assertEqual(bot.COMFY_ARGS, ["--cpu"])
            idle.pending.return_value = 1
            self.assertTrue(bot.apply_setup_config(values, idle))
            values["COMFY_LAUNCH_ARGS"] = "--listen"
            self.assertFalse(bot.apply_setup_config(values, idle))


if __name__ == "__main__":
    unittest.main()
