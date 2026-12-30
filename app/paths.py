import os
from pathlib import Path

ASSETS = Path(__file__).resolve().parent
PROJECT = ASSETS.parent
_requested_home = Path(os.environ.get("TELECHANT_HOME", ""))
HOME = _requested_home if _requested_home.is_absolute() else PROJECT
COMMAND = "telechant" if os.environ.get("TELECHANT_COMMAND") == "telechant" else None


def command(action=""):
    if COMMAND == "telechant":
        return f"telechant {action}" if action else "telechant"
    if action == "install":
        return "bot.py --install"
    start = "uv run --locked --no-dev bot.py"
    return f"{start} --{action}" if action else start


def action_hint(action):
    return command(action) if COMMAND == "telechant" else f"--{action}"


def require_home():
    try:
        if HOME.is_dir():
            return
    except OSError:
        pass
    raise SystemExit("TELECHANT_HOME must point to an existing directory.")
