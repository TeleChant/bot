"""Find, verify and install model files."""

import hashlib
import json
import os
from dataclasses import dataclass
from http.client import HTTPResponse
from math import prod
from pathlib import Path
from urllib.request import urlopen
from zipfile import is_zipfile

from app.status import status
from app.setup.install_progress import check_install_stop
from app.storage.files import SetupError, atomic_new

REMOTE = "https://huggingface.co"
# What ComfyUI lists as a model.
MODEL_FILES = {".ckpt", ".pt", ".pt2", ".bin", ".pth", ".safetensors", ".pkl", ".sft"}


@dataclass(frozen=True)
class Asset:
    kind: str
    name: str
    repo: str
    revision: str
    source: str
    size: int
    sha256: str

    @property
    def url(self):
        return f"{REMOTE}/{self.repo}/resolve/{self.revision}/{self.source}"


CHECKPOINT = Asset(
    "checkpoints",
    "sd_xl_base_1.0.safetensors",
    "stabilityai/stable-diffusion-xl-base-1.0",
    "462165984030d82259a11f4367a4eed129e94a7b",
    "sd_xl_base_1.0.safetensors",
    6938078334,
    "31e35c80fc4829d14f90153f4c74cd59c90b779f6afe05a74cd6120b893f7e5b",
)
UPSCALER = Asset(
    "upscale_models",
    "RealESRGAN_x4plus.safetensors",
    "Comfy-Org/Real-ESRGAN",
    "5fd49b7b278836f48af63ecd314d0f98ab336105",
    "RealESRGAN_x4plus.safetensors",
    66857836,
    "37f9a931c215f040aa6d50f711f2cb115f713c46df1d0d6469a8bd7bfe9a60bb",
)
TAGGER_ASSETS = (
    Asset(
        "wd_tagger",
        "wd-eva02-large-tagger-v3.safetensors",
        "SmilingWolf/wd-eva02-large-tagger-v3",
        "b25b82a03f7282e41aa2f257a52c7583b710bd1c",
        "model.safetensors",
        1260796004,
        "74f05b0aad869d9f91fbc597bc8d157d98abdead573d5c23509a195dbb8a7ef5",
    ),
    Asset(
        "wd_tagger",
        "wd-eva02-large-tagger-v3.csv",
        "SmilingWolf/wd-eva02-large-tagger-v3",
        "b25b82a03f7282e41aa2f257a52c7583b710bd1c",
        "selected_tags.csv",
        308468,
        "298633d94d0031d2081c0893f29c82eab7f0df00b08483ba8f29d1e979441217",
    ),
)


BUILTIN_MODELS = frozenset(
    asset.name for asset in (CHECKPOINT, UPSCALER, *TAGGER_ASSETS)
)


class AssetVerificationError(SetupError):
    pass


def usable_model(path):
    """Return whether a model file is complete enough to load. It can be any build."""
    path = Path(path)
    try:
        if not path.is_file():
            return False
        if path.suffix.lower() == ".safetensors":
            return safetensors_header(path) is not None
        with path.open("rb") as file:
            start = file.read(2)
        # PyTorch saves zip files, whose index is at the end.
        return is_zipfile(path) if start == b"PK" else bool(start)
    except OSError:
        return False


def missing_file(path):
    return not path.exists() and not path.is_symlink()


def check_existing(path):
    """A file that someone put there stays, so setup cannot repair a broken one."""
    if not missing_file(path) and not usable_model(path):
        raise AssetVerificationError(
            f"The existing {path.name} is incomplete. Move it away, then retry."
        )


def has_models(*folders):
    """Return whether ComfyUI may find a usable model in these folders."""
    return any(
        Path(name).suffix.lower() in MODEL_FILES and usable_model(Path(path) / name)
        for folder in folders
        for path, _, files in os.walk(folder, followlinks=True)
        for name in files
    )


def missing_files(files):
    return [(asset, target) for asset, target in files if missing_file(target)]


def total_size(files):
    return sum(asset.size for asset, _ in files)


def file_sizes(files):
    return [(target.parent, asset.size) for asset, target in files]


def install_asset(asset, target):
    if not missing_file(target):
        check_existing(target)
        return

    @status.doing("download", asset.name)
    def download(file):
        tracker = status.installation
        if tracker is not None and asset.name in BUILTIN_MODELS:
            tracker.update("model", 0, asset.size, asset.name)
        digest = hashlib.sha256()
        length = 0
        check_install_stop()
        with urlopen(asset.url, timeout=60) as stream:
            read = stream.read1 if isinstance(stream, HTTPResponse) else stream.read
            for chunk in iter(lambda: read(1024 * 1024), b""):
                check_install_stop()
                length += len(chunk)
                status.progress(length, asset.size)
                if length > asset.size:
                    raise AssetVerificationError(
                        f"Unexpected download size: {asset.name}"
                    )
                digest.update(chunk)
                file.write(chunk)
        check_install_stop()
        if length != asset.size or digest.hexdigest() != asset.sha256:
            raise AssetVerificationError(f"Download verification failed: {asset.name}")

    atomic_new(target, download)
    if (
        (tracker := status.installation) is not None
        and tracker.current
        and tracker.current.model == asset.name
    ):
        tracker.complete_model()


def safetensors_header(path):
    sizes = {
        "BOOL": 1,
        "U8": 1,
        "I8": 1,
        "F8_E4M3": 1,
        "F8_E5M2": 1,
        "U16": 2,
        "I16": 2,
        "F16": 2,
        "BF16": 2,
        "U32": 4,
        "I32": 4,
        "F32": 4,
        "U64": 8,
        "I64": 8,
        "F64": 8,
    }
    try:
        with path.open("rb") as file:
            length = int.from_bytes(file.read(8), "little")
            available = os.fstat(file.fileno()).st_size - 8 - length
            if not 0 < length <= 16 * 1024 * 1024 or available <= 0:
                return None
            header = json.loads(file.read(length))
        ranges = []
        for key, info in header.items():
            if key == "__metadata__":
                continue
            start, end = info["data_offsets"]
            shape = info["shape"]
            width = sizes.get(info["dtype"])
            if (
                type(start) is not int
                or type(end) is not int
                or not 0 <= start <= end <= available
                or not isinstance(shape, list)
                or not all(type(n) is int and n >= 0 for n in shape)
                or width is None
                or end - start != prod(shape) * width
            ):
                return None
            ranges.append((start, end))
        offset = 0
        for start, end in sorted(ranges):
            if start != offset:
                return None
            offset = end
        return header if offset == available else None
    except (AttributeError, KeyError, OSError, ValueError, TypeError):
        return None


def compatible_checkpoint(path):
    if path.suffix.lower() != ".safetensors" or not (
        header := safetensors_header(path)
    ):
        return False
    try:
        shape = header["model.diffusion_model.input_blocks.0.0.weight"]["shape"]
        return (
            shape[1] == 4
            and any(
                key.startswith(("conditioner.embedders.", "cond_stage_model."))
                for key in header
            )
            and any(key.startswith("first_stage_model.") for key in header)
        )
    except (KeyError, IndexError, TypeError):
        return False


def choose_checkpoint(loader, current, explicit=None):
    if explicit:
        if explicit not in loader or not loader[explicit]:
            raise SetupError(
                "The selected checkpoint is not on this workspace's loader list."
            )
        return explicit
    if current in loader and loader[current]:
        return current
    return next(
        (
            name
            for name, path in sorted(loader.items())
            if path and compatible_checkpoint(Path(path))
        ),
        None,
    )


def digest(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def asset_label(asset):
    return f"{asset.name} ({asset.size:,} bytes)"
