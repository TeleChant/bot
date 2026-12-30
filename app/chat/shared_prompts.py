"""Shared prompts and their on-disk storage."""

import json
import os
import tempfile
from pathlib import Path


class SharedPrompts:
    """Forced prompts that the Bot owner applies to every group.

    Only sides the owner has edited are saved. An empty string means cleared.
    """

    DEFAULTS = {"positive": "", "negative": "NSFW"}

    def __init__(self, path):
        self.path = path
        self.forced_prompts = {}
        try:
            if path.is_symlink():
                raise ValueError("Links are not supported")
            saved = json.loads(path.read_bytes(), object_pairs_hook=self.unique_keys)
            if (
                not isinstance(saved, dict)
                or not saved.keys() <= self.DEFAULTS.keys()
                or not all(isinstance(text, str) for text in saved.values())
            ):
                raise ValueError("Unexpected forced prompts")
            "".join(saved.values()).encode()  # Reject text that cannot be saved again.
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError):
            # These prompts can restrict content, so never continue without them.
            raise SystemExit(
                f"Could not read the forced prompts for all groups in {path}. "
                "Restore it as a regular file, or delete it to return to the defaults, "
                "then restart."
            ) from None
        self.forced_prompts = saved

    @staticmethod
    def unique_keys(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("Repeated key")
        return dict(pairs)

    def prompt(self, side):
        return self.forced_prompts.get(side, self.DEFAULTS[side])

    def forced_title(self, tr):
        lines = [tr("forced_all")]
        for side, default in self.DEFAULTS.items():
            saved = self.forced_prompts.get(side)
            if saved is None:
                status_text = tr("forced_state_default") + " "
                status_text += default or tr("none")
            else:
                status_text = tr(f"forced_state_{'custom' if saved else 'cleared'}")
            lines.append(f"{tr(f'forced_{side}')}: {status_text}")
        return "\n".join(lines)

    def save_forced_prompts(self, prompts):
        if self.path.is_symlink():
            raise OSError("The forced prompts file must be a regular file")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                dir=self.path.parent,
                prefix=".telechant-",
                encoding="utf-8",
                delete=False,
            ) as file:
                temporary = Path(file.name)
                json.dump(prompts, file, ensure_ascii=False, indent=2)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self.forced_prompts = prompts
