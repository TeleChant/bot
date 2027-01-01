"""Discover host GPUs and store an explicitly selected device."""

import json
import logging
import os
import re
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Lock, Thread
from unicodedata import category

from app.setup.releases import is_link, program_directories
from app.storage.files import write_json

GIB = 1024**3
TIMEOUT = 30
GPU_FILE = "gpu.local.json"
VENDORS = {"10de": "nvidia", "1002": "amd", "8086": "intel"}
LABELS = {"nvidia": "NVIDIA", "amd": "AMD", "intel": "Intel"}
REASONS = {
    "timeout": "The NVIDIA query timed out.",
    "failed": "The NVIDIA query failed.",
    "driver": "Install the NVIDIA driver.",
    "amd_windows": "Use an existing ComfyUI workspace for AMD on Windows.",
    "intel": "Use an existing ComfyUI workspace for Intel.",
}
VISIBILITY = {"nvidia": "CUDA_VISIBLE_DEVICES", "amd": "ROCR_VISIBLE_DEVICES"}
OVERRIDE_FLAGS = {"--cuda-device", "--default-device", "--cpu", "--directml"}
OVERRIDE_ENV = {*VISIBILITY.values(), "HIP_VISIBLE_DEVICES"}
WINDOWS_DEVICE_SETTINGS = OVERRIDE_ENV | {"COMFY_LAUNCH_ARGS"}


def device_variables(env, system):
    if system == "Windows":
        env = {key.upper(): value for key, value in env.items()}
    return {key: value for key, value in env.items() if key in OVERRIDE_ENV}


def device_override(args, env, system):
    variables = device_variables(env, system)
    nvidia = "CUDA_VISIBLE_DEVICES" in variables
    amd = bool(variables.keys() & {"ROCR_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES"})
    vendor = ("nvidia" if nvidia else "amd") if nvidia != amd else None
    active = bool(variables) or any(
        arg.split("=", 1)[0] in OVERRIDE_FLAGS for arg in args
    )
    return active, vendor


def installation_vendor(cards, hint):
    vendors = {card.vendor for card in cards}
    return (
        next(iter(vendors)) if len(vendors) == 1 else hint if hint in vendors else None
    )


ID_FORMATS = {
    "nvidia": r"GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
    "amd": r"GPU-[0-9a-f]{16}",
}
PCI = re.compile(r"([0-9a-f]{4,8}):([0-9a-f]{2}):([0-9a-f]{2})\.([0-7])")
RX_MODEL = r"[0-9]{3,4}(?: ?(?:XTX|XT|GRE|M(?: ?XT)?|S))?"
ARC_MODEL = r"[AB][0-9]{3}M?"
SLASH_NAMES = {
    "amd": re.compile(
        rf"(?:(?:AMD )?Radeon )?RX {RX_MODEL}(?: ?/ ?(?:RX )?{RX_MODEL})+|"
        r"(?:AMD )?Radeon RX[0-9]{3,4}(?: ?/ ?[0-9]{3,4})+ Series",
        re.IGNORECASE | re.ASCII,
    ),
    "intel": re.compile(
        rf"(?:Intel )?Arc {ARC_MODEL}(?: ?/ ?(?:Arc )?{ARC_MODEL})+|"
        r"Intel G[0-9]{2}/G[0-9]{2} Express Chipset Family"
        r"(?: \(Microsoft Corporation - WDDM [0-9]+\.[0-9]+\))?",
        re.IGNORECASE | re.ASCII,
    ),
}
WINDOWS_QUERY = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$enum = 'HKLM:\SYSTEM\CurrentControlSet\Enum'
$class = 'HKLM:\SYSTEM\CurrentControlSet\Control\Class'
$cards = @(Get-CimInstance Win32_VideoController | ForEach-Object {
    $id = $_.PNPDeviceID
    if ($id -match '^PCI\\VEN_(10DE|1002|8086)&') {
        $memory = $null
        try {
            $driver = (Get-ItemProperty -LiteralPath "$enum\$id" -Name Driver).Driver
            $value = (Get-ItemProperty -LiteralPath "$class\$driver" -Name HardwareInformation.qwMemorySize).'HardwareInformation.qwMemorySize'
            if ($value -is [byte[]] -and $value.Length -eq 8) {
                $memory = [BitConverter]::ToUInt64($value, 0)
            } elseif ($value -is [int64] -or $value -is [uint64] -or $value -is [int] -or $value -is [uint32]) {
                $memory = $value
            }
        } catch {}
        @{Name=$_.Name; PNPDeviceID=$id; Memory=$memory}
    }
})
ConvertTo-Json -InputObject $cards -Compress
"""


def tidy_name(name):
    name = re.sub(r"\((?:R|TM)\)|[®™]", "", name, flags=re.IGNORECASE)
    return " ".join(name.split())


def clean_name(name, vendor):
    name = tidy_name("".join(c for c in name if category(c)[0] != "C"))
    # Allow slashes only in complete model names for the detected vendor.
    if "/" in name:
        pattern = SLASH_NAMES.get(vendor)
        if pattern is None or not pattern.fullmatch(name):
            return LABELS[vendor]
    if re.search(
        r"\\|"
        r"[0-9]{5,}:[-A-Za-z0-9_]{20,}|"
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|GPU-[0-9a-f]{16}",
        name,
        re.IGNORECASE,
    ):
        return LABELS[vendor]
    return name[:120] or LABELS[vendor]


def valid_id(vendor, value):
    return (
        vendor in ID_FORMATS
        and isinstance(value, str)
        and re.fullmatch(ID_FORMATS[vendor], value, re.IGNORECASE) is not None
    )


@dataclass(frozen=True)
class GPU:
    vendor: str
    name: str
    memory: int | None = None
    id: str | None = None
    reason: str | None = None

    @property
    def display_name(self):
        vendor = LABELS[self.vendor]
        name = tidy_name(self.name)
        if name.casefold() != vendor.casefold() and not name.casefold().startswith(
            vendor.casefold() + " "
        ):
            name = f"{vendor} {name}"
        return name

    def label(self, language="en", *, columns=None):
        name = self.display_name
        suffix = ""
        if self.memory is not None and self.memory >= GIB:
            from app.translations import translate

            suffix = translate(
                language, "gpu_memory", name="", gb=(self.memory + GIB // 2) // GIB
            )
        if columns is not None:
            from app.host.live import shorten, width

            name = shorten(name, max(1, columns - width(suffix)))
        return name + suffix


@dataclass(frozen=True)
class GPUResult:
    cards: tuple[GPU, ...] = ()
    reason: str | None = None
    incomplete: bool = False

    @property
    def usable(self):
        return tuple(card for card in self.cards if card.reason is None)


@dataclass(frozen=True)
class GPUChoice:
    vendor: str
    id: str
    name: str

    def matches(self, card):
        return (
            card.vendor == self.vendor
            and card.id is not None
            and card.id.casefold() == self.id.casefold()
        )


INVALID_CHOICE = object()
_choice_lock = Lock()
_unsaved = {}  # A failed write or removal still takes effect in this process.
_install_vendors = {}  # Terminal confirmation can precede Telegram installation.


def terminal_install_vendor(data, vendor=None):
    with _choice_lock:
        key = data.absolute()
        if vendor is not None:
            _install_vendors[key] = vendor
        return _install_vendors.get(key)


def forget_terminal_install_vendor(data):
    with _choice_lock:
        _install_vendors.pop(data.absolute(), None)


def read_choice(data, *, invalid=None):
    path = data / GPU_FILE
    with _choice_lock:
        key = path.absolute()
        if key in _unsaved:
            return _unsaved[key]
        return _read_choice(path, invalid)


def _read_choice(path, invalid):
    try:
        if is_link(path) or not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or set(value) != {"vendor", "id", "name"}:
            raise ValueError
        choice = GPUChoice(**value)
        if (
            not isinstance(choice.vendor, str)
            or not valid_id(choice.vendor, choice.id)
            or not isinstance(choice.name, str)
            or tidy_name(choice.name) != clean_name(choice.name, choice.vendor)
        ):
            raise ValueError
        return replace(choice, name=tidy_name(choice.name))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        logging.warning("Saved GPU selection is invalid.")
        return invalid


def remember_choice(data, result, card, *, explicit=False):
    if card not in result.usable or (len(result.usable) < 2 and not explicit):
        return
    path = data / GPU_FILE
    known = valid_id(card.vendor, card.id)
    choice = GPUChoice(card.vendor, card.id, card.name) if known else None
    key = path.absolute()
    with _choice_lock:
        try:
            if choice is None:
                path.unlink(missing_ok=True)
            else:
                data.mkdir(mode=0o700, parents=True, exist_ok=True)
                write_json(path, asdict(choice))
        except OSError:
            _unsaved[key] = choice
            raise
        _unsaved.pop(key, None)


def pci_address(value):
    match = PCI.fullmatch((value or "").lower())
    return tuple(int(part, 16) for part in match.groups()) if match else None


def program(name, preferred=None):
    # The fixed system location is trusted, even when it is the current folder:
    # an elevated Windows terminal starts in System32.
    if (
        preferred
        and preferred.is_absolute()
        and os.path.isfile(preferred)
        and os.access(preferred, os.X_OK)
    ):
        return str(preferred)
    cwd = Path.cwd().resolve()
    for directory in program_directories():
        candidate = directory / name
        if (
            candidate.parent.resolve() != cwd
            and candidate.resolve().parent != cwd
            and os.path.isfile(candidate)
            and os.access(candidate, os.X_OK)
        ):
            return str(candidate)


def run_query(command):
    from app.comfy.comfy_launch import child_environment

    return subprocess.run(
        command,
        env=child_environment(os.environ),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=TIMEOUT,
    )


def windows_system32():
    return Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"


def nvidia(system):
    if system == "Windows":
        executable = program("nvidia-smi.exe", windows_system32() / "nvidia-smi.exe")
    else:
        preferred = (
            Path("/usr/lib/wsl/lib/nvidia-smi") if Path("/dev/dxg").exists() else None
        )
        executable = program("nvidia-smi", preferred)
    if executable is None:
        return GPUResult(reason="driver")
    result = run_query(
        [
            executable,
            "--query-gpu=uuid,name,memory.total",
            "--format=csv,noheader,nounits",
        ]
    )
    output = result.stdout.strip()
    diagnostic = (output + b"\n" + result.stderr).lower()
    if b"no devices were found" in diagnostic:
        return GPUResult()
    if b"couldn't communicate with the nvidia driver" in diagnostic:
        return GPUResult(reason="driver")
    if result.returncode:
        return GPUResult(reason="failed")
    try:
        output = output.decode("utf-8-sig")
    except UnicodeDecodeError:
        output = output.decode("cp950", errors="replace")
    cards = {}
    for line in output.split("\n") if output else ():
        # A model name may contain commas without CSV quoting.
        identifier, name = line.split(",", 1)
        name, memory = name.rsplit(",", 1)
        identifier = identifier.strip()
        if not valid_id("nvidia", identifier):
            raise ValueError
        memory = memory.strip()
        cards[identifier.casefold()] = GPU(
            "nvidia",
            clean_name(name.strip().strip('"'), "nvidia"),
            int(memory) * 1024**2 if memory.isascii() and memory.isdecimal() else None,
            identifier,
        )
    return GPUResult(tuple(cards.values()))


def windows_cards():
    executable = program(
        "powershell.exe", windows_system32() / "WindowsPowerShell/v1.0/powershell.exe"
    )
    if executable is None:
        return GPUResult(reason="failed")
    result = run_query(
        [executable, "-NoProfile", "-NonInteractive", "-Command", WINDOWS_QUERY]
    )
    if result.returncode:
        return GPUResult(reason="failed")
    rows = json.loads(result.stdout.decode("utf-8-sig"))
    if not isinstance(rows, list):
        raise ValueError
    cards = []
    for row in rows:
        match = re.match(
            r"PCI\\VEN_(10DE|1002|8086)&", row["PNPDeviceID"], re.IGNORECASE
        )
        if not match:
            continue
        vendor = VENDORS[match[1].lower()]
        memory = row.get("Memory")
        cards.append(
            GPU(
                vendor,
                clean_name(row["Name"] or "", vendor),
                memory if type(memory) is int and memory > 0 else None,
                reason={"nvidia": "driver", "amd": "amd_windows", "intel": "intel"}[
                    vendor
                ],
            )
        )
    return GPUResult(tuple(cards))


def read_sysfs(path, *, optional=False):
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except FileNotFoundError:
        return ""
    except OSError:
        if optional:
            return ""
        raise


def kfd_ids(sys):
    ids = {}
    for path in (sys / "class/kfd/kfd/topology/nodes").glob("*/properties"):
        props = dict(
            parts
            for line in read_sysfs(path, optional=True).splitlines()
            if len(parts := line.split(None, 1)) == 2
        )
        try:
            domain = int(props.get("domain", 0))
            location = int(props["location_id"])
            unique = int(props["unique_id"])
        except (KeyError, ValueError):
            continue
        if 0 < unique < 2**64:
            ids[domain, location >> 8, (location >> 3) & 31, location & 7] = (
                f"GPU-{unique:016x}"
            )
    return ids


def linux_cards(sys, only=None):
    cards = {}
    ids = None
    for path in sorted((sys / "class/drm").glob("card*/device")):
        if not re.fullmatch(r"card\d+", path.parent.name):
            continue
        vendor = VENDORS.get(read_sysfs(path / "vendor").lower().removeprefix("0x"))
        if vendor is None or (only and vendor != only):
            continue
        device = path.resolve()
        memory = identifier = None
        if vendor == "amd":
            if ids is None:
                ids = kfd_ids(sys)
            identifier = ids.get(pci_address(device.name))
            raw = read_sysfs(path / "mem_info_vram_total", optional=True)
            if raw.isascii() and raw.isdecimal():
                memory = int(raw)
        cards[device] = GPU(
            vendor,
            clean_name(read_sysfs(path / "product_name", optional=True), vendor),
            memory,
            identifier,
            {"nvidia": "driver", "intel": "intel"}.get(vendor),
        )
    return GPUResult(tuple(cards.values()))


def scan(query, *args):
    try:
        return query(*args)
    except subprocess.TimeoutExpired:
        return GPUResult(reason="timeout")
    except (OSError, ValueError, AttributeError, KeyError, TypeError, RuntimeError):
        return GPUResult(reason="failed")


def query_gpus(system, *, vendor=None, sys=Path("/sys")):
    if system not in {"Windows", "Linux"}:
        return GPUResult()
    if vendor == "nvidia":
        return scan(nvidia, system)
    if vendor == "amd":
        return (
            bounded_linux(sys, vendor)
            if system == "Linux"
            else GPUResult(reason="failed")
        )
    other = windows_cards if system == "Windows" else bounded_linux
    args = () if system == "Windows" else (sys,)
    with ThreadPoolExecutor(max_workers=2) as pool:
        smi = pool.submit(scan, nvidia, system)
        inventory = pool.submit(scan, other, *args)
        found, other = smi.result(), inventory.result()

    cards = [
        (
            replace(card, reason=found.reason or "failed")
            if card.vendor == "nvidia"
            else card
        )
        for card in other.cards
        if card.vendor != "nvidia" or not found.cards
    ]
    errors = {found.reason, other.reason} & {"timeout", "failed"}
    if not cards and not found.cards and errors:
        return GPUResult(reason="timeout" if "timeout" in errors else "failed")
    return GPUResult(
        found.cards + tuple(cards),
        reason=("timeout" if "timeout" in errors else "failed") if errors else None,
        incomplete=bool(errors),
    )


def bounded_linux(sys, vendor=None):
    # A blocked kernel read in sysfs must not delay the caller or shutdown.
    result = SimpleQueue()
    Thread(
        target=lambda: result.put(scan(linux_cards, sys, vendor)), daemon=True
    ).start()
    try:
        return result.get(timeout=TIMEOUT)
    except Empty:
        return GPUResult(reason="timeout")
