"""A pinned Git distribution for fresh ComfyUI installs."""

import hashlib
import os
import platform
import shutil
import stat
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.request import build_opener
from uuid import uuid4

from app.comfy.comfy_launch import child_environment
from app.paths import HOME
from app.setup.releases import (
    CHUNK,
    EXTRACT_LIMIT,
    HTTPSRedirects,
    archive_parts,
    find_program,
    is_link,
    unpack,
)
from app.storage.files import SetupError

DUGITE = "https://github.com/desktop/dugite-native/releases/download/v2.56.1-1/dugite-native-v2.56.1-43cd244-macOS-"
MINGIT = "https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/MinGit-2.56.1.2-"
WORKSPACE_MARKER = ".telechant-portable-git"


@dataclass(frozen=True)
class Package:
    url: str
    size: int
    sha256: str
    prefix: str = ""

    def destination(self, home):
        version = "2.56.1.windows.2" if self.prefix else "2.56.1-1"
        return home / "tools" / "git" / version

    def executable(self, folder):
        return folder / ("cmd/git.exe" if self.prefix else "bin/git")

    def environment(self, env, folder):
        base = folder / self.prefix
        paths = [str(self.executable(folder).parent)]
        if self.prefix:
            paths.extend((str(base / "bin"), str(folder / "usr/bin")))
        if inherited := env.get("PATH", os.defpath):
            paths.append(inherited)
        prepared = {
            **env,
            "PATH": os.pathsep.join(paths),
            "GIT_EXEC_PATH": str(base / "libexec/git-core"),
            "GIT_TEMPLATE_DIR": str(base / "share/git-core/templates"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_PYTHON_GIT_EXECUTABLE": str(self.executable(folder)),
        }
        if not self.prefix:
            ca = base / "ssl/cacert.pem"
            prepared["GIT_SSL_CAINFO"] = str(
                ca if ca.is_file() else Path("/etc/ssl/cert.pem")
            )
        return prepared


PACKAGES = {
    ("Darwin", "arm64"): Package(
        DUGITE + "arm64.tar.gz",
        63505301,
        "50d3cc0c2370304a137f52083912607b458fd05b2e1fed323379a8d264b5582a",
    ),
    ("Darwin", "x64"): Package(
        DUGITE + "x64.tar.gz",
        67474483,
        "4522e2bdcc52c8f205f5fe561d337a24fa0a16d190ac47eb85fcc09a5fdb9da4",
    ),
    ("Windows", "x64"): Package(
        MINGIT + "64-bit.zip",
        52686313,
        "e9a9cad9be796c049d2bf709aadb728d85615011675b8e0c67548bda66f30d28",
        "ucrt64",
    ),
    ("Windows", "arm64"): Package(
        MINGIT + "arm64.zip",
        50605000,
        "84ae1d8b39131a6ad363004a3681cc9fa7490ce8eb82bc4f956fa047a2701caf",
        "clangarm64",
    ),
}


class GitRequired(SetupError):
    pass


class GitDownloadError(SetupError):
    key = "host_git_failed"


class GitChecksumError(GitDownloadError):
    key = "host_git_checksum"


class GitCancelled(Exception):
    pass


def package_for(system=None, machine=None):
    machine = (machine or platform.machine()).lower()
    arch = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(machine, machine)
    return PACKAGES.get((system or platform.system(), arch))


def git_works(executable, env=None):
    try:
        result = subprocess.run(
            [executable, "--version"],
            env=child_environment(os.environ if env is None else env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
        )
        return result.returncode == 0 and result.stdout.startswith(b"git version ")
    except (OSError, subprocess.SubprocessError):
        return False


def apple_git_available(git, env):
    if platform.system() != "Darwin" or Path(git).resolve() != Path("/usr/bin/git"):
        return True
    try:
        result = subprocess.run(
            ["/usr/bin/xcode-select", "-p"],
            env=child_environment(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=True,
            encoding="utf-8",
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return False
    developer = Path(result.stdout.strip())
    return developer.is_absolute() and (developer / "usr/bin/git").is_file()


def system_git():
    git = find_program("git.exe" if os.name == "nt" else "git")
    if git is None or not apple_git_available(git, os.environ):
        return None
    return git if git_works(git) else None


def comfy_cli_environment(env, data):
    """Let comfy-cli recognize a workspace by its files when Git is unavailable."""
    if "GIT_PYTHON_GIT_EXECUTABLE" in env:
        return env
    name = "git.exe" if os.name == "nt" else "git"
    for folder in os.get_exec_path(env):
        directory = Path(folder)
        candidate = directory / name
        if (
            directory.is_absolute()
            and os.path.isfile(candidate)  # Skips a folder that cannot be opened.
            and os.access(candidate, os.X_OK)
        ):
            if apple_git_available(candidate, env):
                return env
            break
    missing = data.absolute() / "no-git"
    while os.path.lexists(missing):
        missing = missing.with_name(f"no-git-{uuid4().hex}")
    return {
        **env,
        "GIT_PYTHON_REFRESH": "quiet",
        "GIT_PYTHON_GIT_EXECUTABLE": str(missing),
    }


def check_git(home):
    """Use an available system Git, or return the verified portable package."""
    if system_git():
        return None
    package = package_for()
    if package is not None:
        destination = package.destination(home)
        git = package.executable(destination)
        if git.is_file() and git_works(
            git, package.environment(os.environ, destination)
        ):
            return package
    raise GitRequired("ComfyUI installation needs Git. Run setup in the host terminal.")


def workspace_environment(env, workspace, home=HOME):
    # Only look for a bundled Git in workspaces installed with one.
    if not (workspace / WORKSPACE_MARKER).is_file() or not (package := package_for()):
        return env

    def installed_layout(folder):
        if not package.executable(folder).is_file():
            return None
        if not package.prefix:
            return package
        prefixes = (package.prefix,)
        if package.prefix in ("ucrt64", "mingw64"):
            prefixes += ("mingw64" if package.prefix == "ucrt64" else "ucrt64",)
        for prefix in prefixes:
            if (folder / prefix / "bin/git.exe").is_file():
                return replace(package, prefix=prefix)

    preferred = package.destination(home)
    if layout := installed_layout(preferred):
        return layout.environment(env, preferred)
    try:
        candidates = sorted(preferred.parent.iterdir(), reverse=True)
    except OSError:
        return env
    for folder in candidates:
        if folder != preferred and (layout := installed_layout(folder)):
            return layout.environment(env, folder)
    return env


def linux_install_command(path=Path("/etc/os-release")):
    try:
        fields = dict(
            line.split("=", 1)
            for line in path.read_text(encoding="utf-8").splitlines()
            if "=" in line
        )
    except (OSError, UnicodeError):
        return None
    names = (
        (fields.get("ID", "") + " " + fields.get("ID_LIKE", ""))
        .replace('"', "")
        .replace("'", "")
        .split()
    )
    for name in names:
        for distros, command in (
            (("debian", "ubuntu"), "apt install git"),
            (("fedora", "rhel", "centos", "rocky", "almalinux"), "dnf install git"),
            (("arch", "manjaro"), "pacman -S git"),
            (
                ("suse", "opensuse", "opensuse-leap", "opensuse-tumbleweed", "sles"),
                "zypper install git",
            ),
            (("alpine",), "apk add git"),
        ):
            if name in distros:
                return "sudo " + command


def unzip(source, destination, check):
    size = 0
    with zipfile.ZipFile(source) as archive:
        for member in archive.infolist():
            check()
            target = destination.joinpath(*archive_parts(member.filename))
            mode = stat.S_IFMT(member.external_attr >> 16)
            size += member.file_size
            if mode not in (0, stat.S_IFREG, stat.S_IFDIR) or size > EXTRACT_LIMIT:
                raise GitDownloadError("Unsafe Git archive.")
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source_file, target.open("xb") as output:
                    shutil.copyfileobj(source_file, output, CHUNK)


def download(package, destination, progress):
    destination = Path(destination).absolute()
    try:
        for folder in (destination, destination.parent, destination.parent.parent):
            if is_link(folder):
                raise GitDownloadError("Unsafe Git destination.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
            temporary = Path(temporary).resolve()
            archive = temporary / "archive"
            opener = build_opener(HTTPSRedirects())
            if not package.url.startswith("https://"):
                raise GitDownloadError("Git download must use HTTPS.")
            digest, size = hashlib.sha256(), 0
            progress(0)
            with (
                opener.open(package.url, timeout=10) as source,
                archive.open("xb") as output,
            ):
                while chunk := source.read1(CHUNK):
                    size += len(chunk)
                    if size > package.size:
                        raise GitChecksumError("Unexpected Git download size.")
                    digest.update(chunk)
                    output.write(chunk)
                    progress(size)
            if size != package.size or digest.hexdigest() != package.sha256:
                raise GitChecksumError("Git download checksum did not match.")
            payload = temporary / "git"
            payload.mkdir()

            def check():
                progress(size)

            if package.prefix:
                unzip(archive, payload, check)
            else:
                unpack(archive, payload, wrapped=False, check=check)
                if not package.executable(payload).is_file():
                    contents = list(payload.iterdir())
                    if (
                        len(contents) == 1
                        and contents[0].is_dir()
                        and not is_link(contents[0])
                    ):
                        payload = contents[0]
            if not git_works(
                package.executable(payload), package.environment(os.environ, payload)
            ):
                raise GitDownloadError("The downloaded Git could not start.")
            check()
            if destination.exists():
                if is_link(destination) or not destination.is_dir():
                    raise GitDownloadError("Unsafe Git destination.")
                if git_works(
                    package.executable(destination),
                    package.environment(os.environ, destination),
                ):
                    return
                shutil.rmtree(destination)
            payload.rename(destination)
    except (GitCancelled, KeyboardInterrupt, GitDownloadError):
        raise
    except Exception as error:
        raise GitDownloadError(str(error)) from None
