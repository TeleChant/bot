import os
from pathlib import Path

ASSETS = Path(__file__).resolve().parent
PROJECT = ASSETS.parent
INSTALLED = PROJECT.parent.name == "versions" and (PROJECT / ".complete").is_file()
HOME = Path(
    os.environ.get("TELECHANT_HOME")
    or (PROJECT.parent.parent if INSTALLED else PROJECT)
)
COMMAND = os.environ.get("TELECHANT_COMMAND", "telechant" if INSTALLED else None)
COMMAND = "telechant" if COMMAND == "telechant" else None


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
        if HOME.is_absolute() and HOME.is_dir():
            return
    except OSError:
        pass
    raise SystemExit("TELECHANT_HOME must be the full path of an existing directory.")
