"""Compare the filter's dynamic prompt evaluation with the public CLI."""

import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.comfy import process, state
from app.comfy.comfy_launch import LaunchPlan
from app.comfy.process import preview_workflow, public_manager_state
from app.workflow.prompts import process_dynamic_prompt, settle_prompt
from tests.public_comfy import catalog_server, read_only_server

TEXT_WIDGET = {
    "CLIPTextEncode": {
        "name": "CLIPTextEncode",
        "input": {"required": {"text": ["STRING", {"dynamicPrompts": True}]}},
        "input_order": {"required": ["text"]},
        "output": ["CONDITIONING"],
        "output_node": True,
    }
}


def canvas(nodes):
    return {
        "nodes": [
            {
                "id": index,
                "type": "CLIPTextEncode",
                "mode": 0,
                "widgets_values": [text],
                "inputs": [],
                "outputs": [],
            }
            for index, text in enumerate(nodes, 1)
        ],
        "links": [],
    }


class PromptPreviewTest(unittest.TestCase):
    def test_public_dynamic_syntax_and_settled_filter_text(self):
        phrases = [
            r"Cat {brown} /* quiet */ \{braces\} \|",
            "x// quiet\r\ny",
            r"{\{red\}\|blue}",
            "x{a{b}",
            "a}b|c",
            r"a\q",
            "a{b|b",
            "a{}b",
            "/{/}cat",
            "/{*}cat*/",
            r"a\\{b}",
            r"{x\\\}y}",
        ]
        with (
            tempfile.TemporaryDirectory() as directory,
            catalog_server(
                self,
                Path(directory) / "ComfyUI",
                TEXT_WIDGET,
            ) as calls,
        ):
            graph = preview_workflow(canvas(phrases))
            self.assertEqual(calls, [("GET", "/object_info")])
            for index, text in enumerate(phrases, 1):
                with self.subTest(index=index):
                    self.assertEqual(
                        process_dynamic_prompt(text),
                        graph[str(index)]["inputs"]["text"],
                    )
            with patch(
                "app.workflow.prompts.random.choice",
                side_effect=lambda options: options[-1],
            ) as choose:
                sent, fixed = settle_prompt("{red|blue} {red|green}, /{/} feather")
                self.assertEqual(sent, "blue green, // feather")
                self.assertEqual(choose.call_count, 2)
            preview = preview_workflow(canvas([fixed]))
            self.assertEqual(preview["1"]["inputs"]["text"], sent)
            raw = {"1": {"class_type": "CLIPTextEncode", "inputs": {"text": fixed}}}
            self.assertEqual(preview_workflow(raw), raw)
            self.assertEqual(calls, [("GET", "/object_info")] * 2)

    def test_public_manager_diagnostics_do_not_query_any_running_listener(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            read_only_server(self, {"/history": {}}) as (other_port, other_calls),
            catalog_server(
                self, Path(directory) / "ComfyUI", {}, extra={"/history": {}}
            ) as calls,
            patch.dict(
                os.environ,
                {
                    "COMFY_LOCAL_URL": f"http://127.0.0.1:{other_port}",
                    "HTTP_PROXY": f"http://127.0.0.1:{other_port}",
                    "NO_PROXY": "",
                    "no_proxy": "",
                },
            ),
        ):
            workspace = Path(directory) / "ComfyUI"
            selected = LaunchPlan(workspace, Path("python"), None, False, ())
            real_comfy = process.comfy

            def diagnose(*args, **options):
                chosen, port = options["inspection"]
                self.assertEqual(chosen, workspace)
                self.assertNotIn(str(port), {"8188", other_port, state.COMFY_PORT})
                with socket.socket() as contender, self.assertRaises(OSError):
                    contender.bind(("127.0.0.1", port))
                result = real_comfy(*args, **options)
                self.assertTrue(result["ok"])
                self.assertFalse(result["data"]["server"]["running"])
                self.assertEqual(Path(result["data"]["workspace"]["path"]), workspace)
                return result

            with patch.object(process, "comfy", side_effect=diagnose):
                self.assertEqual(
                    public_manager_state(selected), ("not-installed", "none")
                )
            self.assertEqual(calls, [])
            self.assertEqual(other_calls, [])
