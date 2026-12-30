"""Convert an image to a comma-separated prompt using WD EVA02-Large Tagger v3."""

import csv
from pathlib import Path

import comfy.model_management
import comfy.utils
import folder_paths
import timm
import torch.nn.functional as F
from comfy_api.latest import ComfyExtension, io

MODEL = (
    Path(folder_paths.models_dir) / "wd_tagger" / "wd-eva02-large-tagger-v3.safetensors"
)
SIZE = 448
GENERAL = "0"


def load_tags():
    with MODEL.with_suffix(".csv").open(encoding="utf-8") as file:
        return [(row["name"], row["category"]) for row in csv.DictReader(file)]


def prepare(image):
    image = image[:, :, :3].movedim(-1, 0)
    _, height, width = image.shape
    side = max(height, width)
    top, left = (side - height) // 2, (side - width) // 2
    image = F.pad(
        image, (left, side - width - left, top, side - height - top), value=1.0
    )
    image = F.interpolate(
        image[None], (SIZE, SIZE), mode="bicubic", antialias=True
    ).clamp(0, 1)
    return (image[:, [2, 1, 0]] - 0.5) / 0.5


def to_prompt(name):
    # Preserve emoticon tags, and escape the prompt syntax for weights.
    if any(letter.isalnum() for letter in name) and len(name) > 3:
        name = name.replace("_", " ")
    return name.replace("(", r"\(").replace(")", r"\)")


def build_model(tag_count):
    return timm.create_model(
        "eva02_large_patch14_448",
        num_classes=tag_count,
        img_size=SIZE,
        ref_feat_shape=(32, 32),
        global_pool="avg",
    )


class WDTagger(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="WDTagger",
            display_name="Image to Prompt (WD Tagger)",
            category="image/text",
            inputs=[
                io.Image.Input("image"),
                io.Float.Input("threshold", default=0.35, min=0.05, max=1.0, step=0.05),
            ],
            outputs=[io.String.Output(display_name="prompt")],
        )

    @classmethod
    def execute(cls, image, threshold):
        tags = load_tags()
        device = comfy.model_management.get_torch_device()
        model = build_model(len(tags))
        model.load_state_dict(comfy.utils.load_torch_file(str(MODEL), safe_load=True))
        model.eval().to(device)
        scores = model(prepare(image[0]).to(device)).sigmoid()[0].cpu().tolist()
        found = sorted(
            (
                (score, name)
                for score, (name, category) in zip(scores, tags, strict=True)
                if category == GENERAL and score >= threshold
            ),
            reverse=True,
        )
        return io.NodeOutput(", ".join(to_prompt(name) for _, name in found))


class WDTaggerExtension(ComfyExtension):
    async def get_node_list(self):
        return [WDTagger]


async def comfy_entrypoint():
    return WDTaggerExtension()
