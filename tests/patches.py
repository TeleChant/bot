"""Patch a shared dependency at the modules that use it."""

from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from app.chat import panels, private_prompts, settings_views
from app.chat.bot import rooms
from app.comfy import api, folders, jobs, models, process, tagger
from app.setup import startup_checks


@contextmanager
def patch_users(modules, name, *args, **kwargs):
    first, *others = modules
    with ExitStack() as stack:
        replacement = stack.enter_context(patch.object(first, name, *args, **kwargs))
        for module in others:
            stack.enter_context(patch.object(module, name, replacement))
        yield replacement


def patch_comfy_requests(*args, **kwargs):
    return patch_users(
        (panels, api, folders, jobs, models, process, tagger, startup_checks),
        "request_json",
        *args,
        **kwargs,
    )


def patch_private_prompt_requests(*args, **kwargs):
    return patch_users((rooms, private_prompts), "telegram_request", *args, **kwargs)


def patch_settings_checkpoints(handler, *args, **kwargs):
    return patch_users((handler, settings_views), "checkpoints", *args, **kwargs)
