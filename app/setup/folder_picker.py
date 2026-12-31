"""Run the macOS folder dialog while the setup terminal can still take keys."""

import os
import platform
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryFile

from app.comfy.comfy_launch import child_environment
from app.setup.token_screen import ESC

TIMEOUT = 300
OSASCRIPT = Path("/usr/bin/osascript")
TITLE = "Choose a ComfyUI folder"
APPLE = f"""
try
    return POSIX path of (choose folder with prompt "{TITLE}")
on error number -128
    return ""
end try
"""


def picker_command():
    """Return the dialog argv without running it."""
    if any(key in os.environ for key in ("SSH_CONNECTION", "SSH_TTY")):
        return None
    if platform.system() == "Darwin" and OSASCRIPT.is_file():
        return [str(OSASCRIPT), "-e", APPLE]
    return None


def stop(process):
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=1)


def picked_path(argv, read):
    """Return the literal path or None on cancellation. Raise OSError on failure."""
    deadline = time.monotonic() + TIMEOUT
    # A file lets the child write the original bytes without a pipe reader.
    with TemporaryFile() as output:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.DEVNULL,
            env=child_environment(os.environ),
            start_new_session=True,
        )
        try:
            while process.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                keys = read(min(0.1, remaining))
                if "\x03" in keys:
                    raise KeyboardInterrupt
                if "\x04" in keys:
                    raise SystemExit("The terminal was closed.")
                if ESC in keys:
                    return None
            if process.returncode:
                raise OSError
            output.seek(0)
            return output.read().decode("utf-8").removesuffix("\n") or None
        except KeyboardInterrupt:
            raise SystemExit(130) from None
        finally:
            if process.returncode is None:
                stop(process)
