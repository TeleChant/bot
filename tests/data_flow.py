"""Use a copy of the program from the first start on, with a made-up Telegram and host.

Run by test_data_files.py in another process, because the places are fixed on import.
"""

import json
import os
import runpy
import signal
import subprocess
import sys
import types
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
from unittest.mock import patch

PROGRAM = Path(sys.argv[1])
ROOT = Path(sys.argv[2]) if len(sys.argv) > 2 else PROGRAM
sys.path.insert(0, str(PROGRAM))
for name in [name for name in os.environ if name.startswith(("COMFY", "TELE"))]:
    del os.environ[name]


def listing():
    return sorted(entry.name for entry in os.scandir(ROOT) if entry.name[0] != "_")


before = listing()
from tests import guard  # noqa: E402  It stops every request that is not replaced.

if ROOT != PROGRAM:
    os.environ["TELECHANT_HOME"] = str(ROOT)

from app import main as bot  # noqa: E402
from app.chat import commands, private_prompts  # noqa: E402
from app.chat.bot import Bot  # noqa: E402
from app.chat.bot import messages as bot_messages  # noqa: E402
from app.chat.bot import panels as bot_panels  # noqa: E402
from app.chat.bot import settings_control as bot_settings
from app.chat.bot import rooms as bot_rooms  # noqa: E402
from app.comfy import comfy_launch, state  # noqa: E402
from app.comfy import folders as comfy_folders  # noqa: E402
from app.comfy import models as comfy_models  # noqa: E402
from app.comfy import process as comfy_process  # noqa: E402
from app.setup import owner as setup_owner  # noqa: E402
from app.setup import assets, repair, setup_host, space, tagger_node  # noqa: E402
from app.setup.telegram_setup import TelegramSetup, host_run, restarts  # noqa: E402
from app.workflow import settings as workflow_settings  # noqa: E402
from tests.patches import patch_comfy_requests, patch_users  # noqa: E402

assert listing() == before, "Importing the program wrote something"
assert state.DIRECTORY == ROOT
assert state.DATA == ROOT / "data"
assert state.COMFY_DIR == ROOT / "ComfyUI"
assert state.OUTPUT == state.COMFY_DIR / "output"

OWNER, GROUP, BOT = 7, -100123, 42
WORKSPACE = ROOT / "ComfyUI"
sent, clicks, queue = [], 0, []
registration = None


def catalog(workspace, flags, port, *, data=None):
    def models(kind):
        folder = WORKSPACE / "models" / kind
        return {path.name: str(path) for path in folder.glob("*")}

    return (
        WORKSPACE / ".venv/bin/python",
        WORKSPACE,
        {},
        {
            "models": str(WORKSPACE / "models"),
            "input": str(WORKSPACE / "input"),
            "output": str(WORKSPACE / "output"),
            "custom_nodes": [str(WORKSPACE / "custom_nodes")],
            "disabled_nodes": False,
            "whitelist": [],
            "loaders": {k: models(k) for k in ("checkpoints", "upscale_models")},
        },
    )


def install_comfy(
    workspace,
    backend,
    environment,
    restore=False,
    git=None,
    *,
    progress=None,
    warn=None,
):
    for folder in ("models/checkpoints", "models/upscale_models", "models/wd_tagger"):
        (workspace / folder).mkdir(parents=True)
    node = workspace / "custom_nodes/own/__init__.py"
    node.parent.mkdir(parents=True)
    node.write_text("class WDTagger: pass")
    (workspace / "main.py").touch()


def install_asset(asset, target):
    header = b'{"a": {"shape": [1], "dtype": "U8", "data_offsets": [0, 1]}}'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(len(header).to_bytes(8, "little") + header + b"\0")


def message(text, chat=GROUP, **extra):
    kind = {"id": chat, "type": "supergroup", "is_forum": True}
    if chat > 0:
        kind = {"id": chat, "type": "private"}
    return {
        "message": {
            "message_id": 5,
            "date": 1,
            "chat": kind,
            "from": {"id": OWNER, "language_code": "en"},
            "text": text,
            **extra,
        }
    }


def press(action):
    """Press the newest button that starts with an action."""
    for number, fields in reversed(list(shown.items())):
        for row in (fields.get("reply_markup") or {}).get("inline_keyboard", []):
            for button in row:
                data = button.get("callback_data", "")
                if data == action or (
                    data.startswith("host-setup:")
                    and data.split(":")[2].startswith(action)
                ):
                    chat = message("", fields["chat_id"])["message"]["chat"]
                    place = {
                        "message_id": number,
                        "date": 1,
                        "chat": chat,
                        "from": {"id": BOT, "is_bot": True},
                        "reply_markup": fields["reply_markup"],
                    }
                    if thread := fields.get("message_thread_id"):
                        place["message_thread_id"] = thread
                    return {
                        "callback_query": {
                            "id": "1",
                            "from": {"id": OWNER, "language_code": "en"},
                            "data": data,
                            "message": place,
                        }
                    }
    raise AssertionError(f"No button {action}: {list(shown.values())[-3:]}")


shown = {}


def telegram(api, method, fields, **kwargs):
    if method == "getMe":
        return {"result": {"id": BOT, "username": "test_bot"}}
    if method == "getWebhookInfo":
        return {"result": {"url": ""}}
    if method == "getChat" and fields["chat_id"] == GROUP:
        return {
            "result": {
                "id": GROUP,
                "type": "supergroup",
                "title": "Synthetic setup group",
                "is_forum": True,
            }
        }
    if method == "getChatMember" and fields["chat_id"] == GROUP:
        user_id = fields["user_id"]
        if user_id == BOT:
            return {
                "result": {
                    "status": "administrator",
                    "user": {"id": BOT, "is_bot": True, "first_name": "Test Bot"},
                    "can_manage_topics": True,
                    "can_delete_messages": True,
                    "is_anonymous": False,
                }
            }
        if user_id == OWNER:
            return {
                "result": {
                    "status": "creator",
                    "user": {"id": OWNER, "is_bot": False, "first_name": "Owner"},
                    "is_anonymous": False,
                }
            }
    if method == "createForumTopic":
        return {"result": {"message_thread_id": 100 + len(sent)}}
    if method == "getUpdates":
        return {"result": next_updates(fields["offset"])}
    sent.append((method, fields))
    number = fields.get("message_id") or 1000 + len(sent)
    if method in ("sendMessage", "editMessageText"):
        shown[number] = {**shown.get(number, {}), **fields}
    elif method == "deleteMessage":
        shown.pop(number, None)
    return {"result": {"message_id": number}}


def steps():
    """What the owner does. Each step returns an update, or nothing."""
    yield message(registration.code, OWNER)
    yield message("/start")
    yield from wait_for_host()
    yield press("s2")
    yield press("i2")
    yield from wait_for_host()
    assert state.WORKFLOW.exists() and state.TAG_WORKFLOW.exists()
    yield message("/settings")
    group = groups[GROUP]
    assert group.initialized
    thread = group.settings_thread()
    panel = group.current_panel(thread, "settings")
    assert set(group.rooms) == {"settings", "bot status"}
    yield press("menu:main")
    yield press("ask:Steps")
    prompt_id = group.settings_inputs[OWNER].prompt
    yield message(
        "33",
        message_id=2000,
        message_thread_id=thread,
        reply_to_message={
            "chat": message("", GROUP)["message"]["chat"],
            "message_id": prompt_id,
            "message_thread_id": thread,
            "from": {"id": BOT},
            "text": shown[prompt_id]["text"],
        },
    )
    assert group.generation_settings["steps"] == 33
    yield message("/settings")
    assert group.settings_thread() == thread
    assert group.current_panel(thread, "settings") == panel
    group.save_topic_settings(55, {"cfg": 3.5})
    group.save_forced_prompts({"positive": "made up", "negative": ""})
    group.topic_sessions.save()
    shared[0].save_forced_prompts({"negative": "nsfw"})
    comfy_launch.save_profile(state.COMFY_PROFILE, "auto")
    with patch.object(
        comfy_folders,
        "request_json",
        return_value={"system": {"argv": ["main.py", "--output-directory", "/x"]}},
    ):
        comfy_folders.use_comfy_folders()
    # ComfyUI of a Windows bundle starts without comfy-cli.
    plan = types.SimpleNamespace(
        environment=None,
        args=(),
        gpu_environment={},
        direct_command=lambda: (ROOT, ["x"]),
    )
    with (
        patch.object(comfy_process, "select_launch", return_value=plan),
        patch.object(comfy_process, "comfy_queue", side_effect=[None, False]),
        patch.object(subprocess, "Popen"),
        patch.object(subprocess, "DETACHED_PROCESS", 0, create=True),
        patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 0, create=True),
        patch.object(state, "COMFY_DIRECT_PROCESS", None),
    ):
        comfy_process.ensure_comfy()
    comfy_process.remember_process(os.getpid(), "settings")
    state.WORKFLOW.write_bytes(b"broken")
    yield message("/start")
    yield from wait_for_host()
    yield press("w")
    yield from wait_for_host()
    assert workflow_settings.workflow_works(comfy_models.load_workflow())


groups, shared = {}, []


def wait_for_host():
    for _ in range(200):
        yield None
        if route.job is None and not route.progress:
            return
        if route.job is not None:
            try:
                route.job[2].exception(timeout=10)
            except FutureTimeout:
                pass
    raise AssertionError("The host is still busy")


script, number, stop = None, 0, []


def next_updates(offset):
    global script, number
    if script is None:
        script = steps()
    try:
        update = next(script)
    except StopIteration:
        stop[0]()
        return []
    if update is None:
        return []
    number = max(number, offset) + 1
    return [{"update_id": number, **update}]


def keep(kind, found):
    def create(*args, **kwargs):
        made = kind(*args, **kwargs)
        found(made)
        return made

    return create


def note_registration(made):
    global registration
    registration = made


def note_route(made):
    global route
    route = made


def note_group(made):
    groups[made.chat_id] = made
    shared[:] = [made.shared_prompts]


with (
    patch_users(
        (
            bot,
            bot_messages,
            bot_rooms,
            bot_settings,
            bot_panels,
            commands,
            private_prompts,
        ),
        "telegram_request",
        telegram,
    ),
    patch.object(
        bot, "telegram_transport", lambda: __import__("contextlib").nullcontext()
    ),
    patch.object(
        bot, "OwnerRegistration", keep(setup_owner.OwnerRegistration, note_registration)
    ),
    patch.object(bot, "TelegramSetup", keep(TelegramSetup, note_route)),
    patch.object(bot, "Bot", keep(Bot, note_group)),
    patch.object(bot_panels, "comfy_queue", return_value=None),
    patch_comfy_requests(side_effect=ConnectionRefusedError),
    patch.object(state, "COMFY_CLI", "comfy"),
    patch.object(
        signal,
        "signal",
        lambda number, handler: (
            stop.append(handler) if number == signal.SIGTERM else None
        ),
    ),
    patch_users(
        (setup_host, host_run, restarts), "HOST_LOCK", ROOT.parent / "host.lock"
    ),
    patch.object(setup_host, "install_comfy", install_comfy),
    patch.object(setup_host.portable_git, "system_git", return_value="/fixture/git"),
    patch_users((setup_host, tagger_node), "install_asset", install_asset),
    patch.object(setup_host, "inspect_workspace", catalog),
    patch.object(setup_host, "check_workspace_start"),
    patch_users((assets, repair), "compatible_checkpoint", return_value=True),
    patch.object(setup_host, "host_backend", return_value="cpu"),
    patch.object(setup_host, "choose_environment", return_value=WORKSPACE / ".venv"),
    patch.object(
        space.shutil,
        "disk_usage",
        lambda folder: types.SimpleNamespace(free=10**12),
    ),
    patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "made-up"}),
):
    sys.argv = [str(PROGRAM / "bot.py")]
    runpy.run_path(sys.argv[0], run_name="__main__")

assert not guard.found, guard.found
print(
    json.dumps(
        {
            "root": sorted(set(listing()) - set(before)),
            "data": sorted(os.listdir(ROOT / "data")),
            "owner": oct((ROOT / "data/owner.local.json").stat().st_mode & 0o777),
            "folder": oct((ROOT / "data").stat().st_mode & 0o777),
            "texts": [f.get("text", "")[:80] for f in shown.values()],
        }
    )
)
