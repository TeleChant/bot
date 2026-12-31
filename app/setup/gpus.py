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
from threading import Thread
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
    "driver": "Install the NVIDIA driver first.",
    "amd_windows": "Use an existing ComfyUI workspace for AMD on Windows.",
    "intel": "Use an existing ComfyUI workspace for Intel.",
}
VISIBILITY = {"nvidia": "CUDA_VISIBLE_DEVICES", "amd": "ROCR_VISIBLE_DEVICES"}
OVERRIDE_FLAGS = {"--cuda-device", "--default-device", "--cpu", "--directml"}
OVERRIDE_ENV = {*VISIBILITY.values(), "HIP_VISIBLE_DEVICES"}
ID_FORMATS = {
    "nvidia": r"GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
    "amd": r"GPU-[0-9a-f]{16}",
}
PCI = re.compile(r"([0-9a-f]{4,8}):([0-9a-f]{2}):([0-9a-f]{2})\.([0-7])")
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
        $bus = $null
        try {
            $props = Get-PnpDeviceProperty -InstanceId $id -KeyName 'DEVPKEY_Device_BusNumber','DEVPKEY_Device_Address'
            $number = ($props | Where-Object KeyName -eq 'DEVPKEY_Device_BusNumber').Data
            $address = ($props | Where-Object KeyName -eq 'DEVPKEY_Device_Address').Data
            if ($null -ne $number -and $null -ne $address) {
                $bus = '0000:{0:x2}:{1:x2}.{2:x}' -f $number, ($address -shr 16), ($address -band 0xffff)
            }
        } catch {}
        @{Name=$_.Name; PNPDeviceID=$id; Memory=$memory; Bus=$bus}
    }
})
ConvertTo-Json -InputObject $cards -Compress
"""


def clean_name(name, vendor):
    name = "".join(c for c in name if category(c)[0] != "C").strip()
    # Host-reported names are also displayed in Telegram.
    if re.search(
        r"(?:^|\s)(?:[A-Za-z]:[\\/]|\\\\|/\S)|[0-9]{5,}:[-A-Za-z0-9_]{20,}|"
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
    pci: tuple[int, ...] | None = None

    @property
    def display_name(self):
        vendor = LABELS[self.vendor]
        name = self.name
        if name.casefold() != vendor.casefold() and not name.casefold().startswith(
            vendor.casefold() + " "
        ):
            name = f"{vendor} {name}"
        return name

    def label(self, language="en"):
        if self.memory is None:
            return self.display_name
        from app.translations import translate

        return translate(
            language,
            "gpu_memory",
            name=self.display_name,
            gb=(self.memory + GIB // 2) // GIB,
        )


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


def read_choice(data):
    path = data / GPU_FILE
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
            or choice.name != clean_name(choice.name, choice.vendor)
        ):
            raise ValueError
        return choice
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        logging.warning("Saved GPU selection is invalid.")
        return None


def remember_choice(data, result, card):
    if (
        len(result.usable) < 2
        or card not in result.usable
        or not valid_id(card.vendor, card.id)
    ):
        return
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_json(data / GPU_FILE, asdict(GPUChoice(card.vendor, card.id, card.name)))


def pci_address(value):
    match = PCI.fullmatch((value or "").lower())
    return tuple(int(part, 16) for part in match.groups()) if match else None


def program(name, preferred=None):
    cwd = Path.cwd().resolve()
    for candidate in (
        *([preferred] if preferred else []),
        *(directory / name for directory in program_directories()),
    ):
        if (
            candidate.is_absolute()
            and candidate.parent.resolve() != cwd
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


def nvidia(system):
    if system == "Windows":
        system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        executable = program("nvidia-smi.exe", system32 / "nvidia-smi.exe")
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
            "--query-gpu=uuid,name,memory.total,pci.bus_id",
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
        name, memory, bus = name.rsplit(",", 2)
        identifier = identifier.strip()
        pci = pci_address(bus.strip())
        if not valid_id("nvidia", identifier) or pci is None:
            raise ValueError
        memory = memory.strip()
        cards[identifier.casefold()] = GPU(
            "nvidia",
            clean_name(name.strip().strip('"'), "nvidia"),
            int(memory) * 1024**2 if memory.isascii() and memory.isdecimal() else None,
            identifier,
            pci=pci,
        )
    return GPUResult(tuple(cards.values()))


def windows_cards():
    executable = program("powershell.exe")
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
                pci=pci_address(row.get("Bus")),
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
        pci = pci_address(device.name)
        memory = identifier = None
        if vendor == "amd":
            if ids is None:
                ids = kfd_ids(sys)
            identifier = ids.get(pci)
            raw = read_sysfs(path / "mem_info_vram_total", optional=True)
            if raw.isascii() and raw.isdecimal():
                memory = int(raw)
        cards[device] = GPU(
            vendor,
            clean_name(read_sysfs(path / "product_name", optional=True), vendor),
            memory,
            identifier,
            {"nvidia": "driver", "intel": "intel"}.get(vendor),
            pci,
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
        pci = pool.submit(scan, other, *args)
        found, other = smi.result(), pci.result()

    # Pair one PCI row with each SMI card. Fall back to the name when a
    # Windows driver does not expose PCI location through PnP properties.
    smi_reason = found.reason or "failed"
    cards = [
        replace(card, reason=smi_reason) if card.vendor == "nvidia" else card
        for card in other.cards
    ]
    for card in found.cards:
        for match in (
            lambda row: row.pci == card.pci,
            lambda row: row.pci is None
            and row.display_name.casefold() == card.display_name.casefold(),
        ):
            index = next(
                (
                    i
                    for i, row in enumerate(cards)
                    if row.vendor == "nvidia" and match(row)
                ),
                None,
            )
            if index is not None:
                cards.pop(index)
                break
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
