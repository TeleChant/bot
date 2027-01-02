"""Standalone TeleChant release installer, also served as install.py."""

import ast
import gzip
import hashlib
import json
import locale
import ntpath
import os
import posixpath
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path, PureWindowsPath
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener

REPO = "TeleChant/telechant-bot"
RELEASES = f"https://api.github.com/repos/{REPO}/releases"
ARCHIVES = f"https://codeload.github.com/{REPO}/tar.gz"
TAG = re.compile(
    r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-beta\.(0|[1-9][0-9]*))?"
)
VERSION = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:b([0-9]+))?")
CHUNK = 1024 * 1024
DOWNLOAD_LIMIT = 128 * CHUNK
EXTRACT_LIMIT = 512 * CHUNK
MARKER = "TeleChant release installer"
HOME_MARKER = ".telechant-install"
WINDOWS = os.name == "nt"

# English, Traditional Chinese, Simplified Chinese, Japanese.
MESSAGES = {
    "update_checkout": (
        "Run git pull to update this checkout.",
        "請用 git pull 更新這份原始碼。",
        "请用 git pull 更新这份源代码。",
        "このチェックアウトを更新するには git pull を実行してください。",
    ),
    "updated_running": (
        "Update complete. Restart the Bot to use the new version.",
        "更新完成，重新啟動 Bot 後生效。",
        "更新完成，重新启动 Bot 后生效。",
        "更新しました。Bot を再起動すると新しいバージョンが有効になります。",
    ),
    "backup_saved": (
        "Backup saved to {path}.",
        "備份已存到 {path}。",
        "备份已保存到 {path}。",
        "バックアップを {path} に保存しました。",
    ),
    "backup_failed": (
        "Could not back up the data to {path}.",
        "無法將資料備份到 {path}。",
        "无法将数据备份到 {path}。",
        "データを {path} にバックアップできませんでした。",
    ),
    "format_invalid": (
        "Could not determine the data format from {path}.",
        "無法判斷 {path} 的資料格式。",
        "无法判断 {path} 的数据格式。",
        "{path} のデータ形式を確認できませんでした。",
    ),
    "kept_modified": (
        "Kept the modified version at {path}.",
        "已保留修改過的版本：{path}。",
        "已保留修改过的版本：{path}。",
        "変更のあるバージョンを {path} に残しました。",
    ),
    "cleanup_failed": (
        "Could not remove the older version at {path}.",
        "無法刪除舊版本 {path}。",
        "无法删除旧版本 {path}。",
        "古いバージョンを削除できませんでした：{path}。",
    ),
    "download": (
        "Downloading TeleChant…",
        "正在下載 TeleChant…",
        "正在下载 TeleChant…",
        "TeleChant をダウンロードしています…",
    ),
    "packages": (
        "Installing required packages. The first run may take a few minutes…"
        "\ncomfy-cli 1.33.0\nSource https://pypi.org/project/comfy-cli/1.33.0/"
        "\nGPLv3 https://github.com/Comfy-Org/comfy-cli/blob/v1.33.0/LICENSE",
        "正在安裝所需套件，第一次可能要幾分鐘…"
        "\ncomfy-cli 1.33.0\n來源 https://pypi.org/project/comfy-cli/1.33.0/"
        "\nGPLv3 https://github.com/Comfy-Org/comfy-cli/blob/v1.33.0/LICENSE",
        "正在安装所需软件包，第一次可能需要几分钟…"
        "\ncomfy-cli 1.33.0\n来源 https://pypi.org/project/comfy-cli/1.33.0/"
        "\nGPLv3 https://github.com/Comfy-Org/comfy-cli/blob/v1.33.0/LICENSE",
        "必要なパッケージをインストールしています。初回は数分かかることがあります…"
        "\ncomfy-cli 1.33.0\n配布元 https://pypi.org/project/comfy-cli/1.33.0/"
        "\nGPLv3 https://github.com/Comfy-Org/comfy-cli/blob/v1.33.0/LICENSE",
    ),
    "checking": (
        "Checking that TeleChant can start…",
        "正在確認 TeleChant 可以啟動…",
        "正在确认 TeleChant 可以启动…",
        "TeleChant が起動できることを確認しています…",
    ),
    "latest": (
        "TeleChant {version} is already up to date.",
        "TeleChant {version} 已是最新版本。",
        "TeleChant {version} 已是最新版本。",
        "TeleChant {version} は既に最新です。",
    ),
    "newer": (
        "Installed version {current} is newer than {version}. Keeping {current}.",
        "已安裝的 {current} 比 {version} 更新，將保留 {current}。",
        "已安装的 {current} 比 {version} 更新，将保留 {current}。",
        "インストール済みの {current} は {version} より新しいため、{current} を維持します。",
    ),
    "plan": (
        "Install TeleChant {version} and a Python 3.13 environment in {path}.",
        "將 TeleChant {version} 和 Python 3.13 環境安裝到 {path}。",
        "将 TeleChant {version} 和 Python 3.13 环境安装到 {path}。",
        "TeleChant {version} と Python 3.13 環境を {path} にインストールします。",
    ),
    "launcher": (
        "Launcher: {path}",
        "啟動檔：{path}",
        "启动文件：{path}",
        "起動ファイル：{path}",
    ),
    "test": (" (test version)", "（測試版）", "（测试版）", "（テスト版）"),
    "ready": (
        "Enter telechant to get started.",
        "輸入 telechant 開始使用。",
        "输入 telechant 开始使用。",
        "telechant と入力して始めてください。",
    ),
    "fallback": (
        "If telechant isn't found, run: {command}",
        "若找不到 telechant，請執行：{command}",
        "如果找不到 telechant，请执行：{command}",
        "telechant が見つからない場合は、次を実行してください：{command}",
    ),
    "manual_path": (
        "If telechant isn't found, add this directory to PATH: {path}",
        "若找不到 telechant，請將這個資料夾加入 PATH：{path}",
        "如果找不到 telechant，请将此文件夹加入 PATH：{path}",
        "telechant が見つからない場合は、このフォルダーを PATH に追加してください：{path}",
    ),
    "empty": (
        "No releases have been published yet.",
        "還沒有發布版本。",
        "还没有发布版本。",
        "まだリリースされていません。",
    ),
    "rate": (
        "GitHub's rate limit was reached. Try again later.",
        "已達 GitHub 的請求上限，請稍後再試。",
        "已达到 GitHub 的请求上限，请稍后再试。",
        "GitHub のリクエスト上限に達しました。しばらくしてからお試しください。",
    ),
    "network": (
        "Could not reach GitHub: {detail}",
        "無法連到 GitHub：{detail}",
        "无法连接 GitHub：{detail}",
        "GitHub に接続できません：{detail}",
    ),
    "occupied": (
        "The install location is already occupied: {path}",
        "安裝位置已被占用：{path}",
        "安装位置已被占用：{path}",
        "インストール先は既に使われています：{path}",
    ),
    "home_occupied": (
        "The install location is already occupied: {path}. Move it or set TELECHANT_HOME to another location.",
        "安裝位置已被占用：{path}。請移走它，或設定 TELECHANT_HOME 改用其他位置。",
        "安装位置已被占用：{path}。请移走它，或设置 TELECHANT_HOME 改用其他位置。",
        "インストール先は既に使われています：{path}。移動するか、TELECHANT_HOME に別の場所を設定してください。",
    ),
    "busy": (
        "Another TeleChant installation is running.",
        "另一個 TeleChant 安裝正在執行。",
        "另一个 TeleChant 安装正在运行。",
        "別の TeleChant インストールが実行中です。",
    ),
    "collision": (
        "Another launcher already exists: {path}",
        "已有其他啟動檔：{path}",
        "已有其他启动文件：{path}",
        "別の起動ファイルが既にあります：{path}",
    ),
    "interrupted": (
        "Installation interrupted.",
        "安裝已中斷。",
        "安装已中断。",
        "インストールを中断しました。",
    ),
    "failed": (
        "Installation stopped: {detail}",
        "安裝已停止：{detail}",
        "安装已停止：{detail}",
        "インストールを停止しました：{detail}",
    ),
    "missing": (
        "TeleChant could not start. Reinstall TeleChant.",
        "無法啟動 TeleChant，請重新安裝。",
        "无法启动 TeleChant，请重新安装。",
        "TeleChant を起動できません。再インストールしてください。",
    ),
    "bad_archive": (
        "Invalid or unsafe archive entry: {entry}",
        "壓縮檔包含無效或不安全的項目：{entry}",
        "压缩包包含无效或不安全的项目：{entry}",
        "アーカイブに無効または安全でない項目があります：{entry}",
    ),
    "archive_size": (
        "The archive exceeds the {limit} MiB limit.",
        "壓縮檔超過 {limit} MiB 的上限。",
        "压缩包超过 {limit} MiB 的上限。",
        "アーカイブが上限の {limit} MiB を超えています。",
    ),
    "bad_releases": (
        "GitHub returned an invalid or oversized release list.",
        "GitHub 傳回無效或過大的發布清單。",
        "GitHub 返回无效或过大的发布列表。",
        "GitHub が無効またはサイズ上限を超えたリリース一覧を返しました。",
    ),
    "absolute_path": (
        "{name} must be an absolute path.",
        "{name} 必須是絕對路徑。",
        "{name} 必须是绝对路径。",
        "{name} には絶対パスを指定してください。",
    ),
    "bad_source": (
        "TELECHANT_SOURCE needs an absolute .tar.gz path or a 40-character commit.",
        "TELECHANT_SOURCE 必須是 .tar.gz 的絕對路徑或 40 字元的 commit。",
        "TELECHANT_SOURCE 必须是 .tar.gz 的绝对路径或 40 字符的 commit。",
        "TELECHANT_SOURCE には .tar.gz の絶対パスか 40 文字のコミットを指定してください。",
    ),
    "no_uv": ("Cannot find uv.", "找不到 uv。", "找不到 uv。", "uv が見つかりません。"),
    "verify": (
        "Expected version {expected}, got {actual}.",
        "預期版本為 {expected}，實際為 {actual}。",
        "预期版本为 {expected}，实际为 {actual}。",
        "バージョンの想定値は {expected}、実際の値は {actual} です。",
    ),
}


def message(key, **values):
    name = next(
        (
            os.environ[key]
            for key in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE")
            if os.environ.get(key)
        ),
        None,
    )
    if not os.environ.get("LC_ALL") and sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["/usr/bin/defaults", "read", "-g", "AppleLanguages"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
            )
            match = re.search(r'\(\s*"?([\w-]+)', result.stdout)
            name = match[1] if match else name
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not name and WINDOWS:
        import ctypes

        buffer = ctypes.create_unicode_buffer(85)
        if ctypes.windll.kernel32.GetUserDefaultLocaleName(buffer, len(buffer)):
            name = buffer.value
    code = (name or locale.getlocale()[0] or "").lower().replace("_", "-")
    parts = re.split(r"[-.:@]", code)
    index = 0
    if parts[0] == "zh":
        index = 1 if {"hant", "tw", "hk", "mo"}.intersection(parts) else 2
    elif parts[0] == "ja":
        index = 3
    return MESSAGES[key][index].format(**values)


class InstallError(Exception):
    pass


@dataclass(frozen=True)
class Release:
    version: str
    tag: str | None
    url: str | None = None


def version_key(version):
    match = VERSION.fullmatch(version) if len(version) <= 100 else None
    if match:
        major, minor, patch, beta = match.groups()
        return int(major), int(minor), int(patch), beta is None, int(beta or 0)


def display_version(version):
    match = VERSION.fullmatch(version)
    if match and match[4] is not None:
        return ".".join(match.groups()[:3]) + f" beta {match[4]}"
    return version


def select_release(entries):
    best = None
    for entry in entries:
        tag = entry.get("tag_name")
        match = TAG.fullmatch(tag) if isinstance(tag, str) else None
        if entry.get("draft") or not match:
            continue
        major, minor, patch, beta = match.groups()
        if len(tag) > 100 or (beta is None and entry.get("prerelease")):
            continue
        version = f"{major}.{minor}.{patch}" + (f"b{beta}" if beta else "")
        key = (beta is None, version_key(version))
        if best is None or key > best[0]:
            best = key, Release(version, tag, f"{ARCHIVES}/refs/tags/{tag}")
    return best[1] if best else None


class HTTPSRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise InstallError(message("network", detail=newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@contextmanager
def github(url):
    request = Request(url, headers={"User-Agent": "TeleChant installer"})
    try:
        with build_opener(HTTPSHandler(), HTTPSRedirects()).open(
            request, timeout=30
        ) as response:
            yield response
    except HTTPError as error:
        if error.code in (403, 429):
            raise InstallError(message("rate")) from None
        raise InstallError(message("network", detail=f"HTTP {error.code}")) from None
    except (URLError, TimeoutError, ConnectionError, HTTPException) as error:
        raise InstallError(message("network", detail=error)) from None


def github_releases():
    for page in range(1, 1001):
        with github(f"{RELEASES}?per_page=100&page={page}") as response:
            limit = 8 * CHUNK
            data = response.read(limit + 1)
            if len(data) > limit:
                raise InstallError(message("bad_releases"))
            entries = json.loads(data)
            if not isinstance(entries, list) or any(
                not isinstance(entry, dict) for entry in entries
            ):
                raise InstallError(message("bad_releases"))
            next_page = re.search(r'\brel="next"', response.headers.get("Link", ""))
        yield from entries
        if not next_page:
            return
    raise InstallError(message("bad_releases"))


def copy_archive(source, destination):
    digest = hashlib.sha256()
    size = 0
    with destination.open("xb") as output:
        while block := source.read(CHUNK):
            size += len(block)
            if size > DOWNLOAD_LIMIT:
                raise InstallError(
                    message("archive_size", limit=DOWNLOAD_LIMIT // CHUNK)
                )
            digest.update(block)
            output.write(block)
    return digest.hexdigest()


class LimitedTar:
    def __init__(self, stream):
        self.stream = stream
        self.left = EXTRACT_LIMIT

    def read(self, size):
        block = self.stream.read(min(size, self.left + 1))
        self.left -= len(block)
        if self.left < 0:
            raise InstallError(message("archive_size", limit=EXTRACT_LIMIT // CHUNK))
        return block

    @contextmanager
    def open_tar(self):
        with tarfile.open(fileobj=self, mode="r|") as tar:
            yield tar
        while self.read(CHUNK):
            pass


def reserved_name(name):
    return (
        ntpath.isreserved(name)
        if hasattr(ntpath, "isreserved")
        else PureWindowsPath(name).is_reserved()
    )


def archive_parts(name):
    parts = name.rstrip("/").split("/")
    for part in parts:
        if (
            part in ("", ".", "..")
            or any(char in part for char in '\\:<>|?*"')
            or any(ord(char) < 32 for char in part)
            or part.endswith((" ", "."))
            or reserved_name(part)
        ):
            raise InstallError(message("bad_archive", entry=repr(name)))
    return parts


def tar_name(name):
    while name.startswith("./"):
        name = name[2:]
    return name


def unpack(archive, destination, *, wrapped=True, check=lambda: None):
    root = None
    seen = set()
    links = []
    with gzip.open(archive, "rb") as stream, LimitedTar(stream).open_tar() as tar:
        for member in tar:
            check()
            name = tar_name(member.name)
            if member.isdir() and name in ("", "."):
                continue
            parts = archive_parts(name)
            if root is None:
                root = parts[0]
            if (wrapped and parts[0] != root) or len(seen) >= 50_000:
                raise InstallError(message("bad_archive", entry=repr(member.name)))
            if wrapped and len(parts) == 1 and member.isdir():
                continue
            if wrapped and (
                len(parts) == 1 or parts[1].lower() in (".complete", ".venv")
            ):
                raise InstallError(message("bad_archive", entry=repr(member.name)))
            relative = Path(*(parts[1:] if wrapped else parts))
            if relative in seen:
                raise InstallError(message("bad_archive", entry=repr(member.name)))
            seen.add(relative)
            target = destination / relative
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile() and not member.issparse():
                target.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output, CHUNK)
                if member.mode & 0o111:
                    target.chmod(target.stat().st_mode | 0o111)
            elif member.issym() or member.islnk():
                links.append((member, target))
            else:
                raise InstallError(message("bad_archive", entry=repr(member.name)))

    # Create links last so files cannot be written through archive links.
    hardlinks = {target: member for member, target in links if member.islnk()}
    for member, target in links:
        check()
        if target.parent.resolve() != target.parent:
            raise InstallError(message("bad_archive", entry=repr(member.name)))
        target.parent.mkdir(parents=True, exist_ok=True)
        link = member.linkname
        if member.islnk():
            pending = {target}
            source = target
            while source in hardlinks:
                parts = archive_parts(tar_name(hardlinks[source].linkname))
                if wrapped and parts[0] != root:
                    raise InstallError(message("bad_archive", entry=repr(member.name)))
                source = destination.joinpath(*(parts[1:] if wrapped else parts))
                if source in pending:
                    raise InstallError(message("bad_archive", entry=repr(member.name)))
                pending.add(source)
            if source.resolve() != source or not source.is_file():
                raise InstallError(message("bad_archive", entry=repr(member.name)))
            target.hardlink_to(source)
            continue
        relative = target.relative_to(destination).parent.as_posix()
        if not link or link.startswith("/") or "\\" in link or ":" in link:
            raise InstallError(message("bad_archive", entry=repr(member.name)))
        resolved = posixpath.normpath(posixpath.join(relative, link))
        if resolved == ".." or resolved.startswith("../"):
            raise InstallError(message("bad_archive", entry=repr(member.name)))
        if resolved != ".":
            archive_parts(resolved)
        target.symlink_to(link, target_is_directory=(destination / resolved).is_dir())

    for member, target in links:
        if not target.resolve().is_relative_to(destination):
            raise InstallError(message("bad_archive", entry=repr(member.name)))
    for file in ("bot.py", "pyproject.toml") if wrapped else ():
        if not (destination / file).is_file():
            raise InstallError(message("bad_archive", entry=file))


def file_hashes(directory):
    hashes = {}

    def fail(error):
        raise error

    for folder, dirs, files in directory.walk(on_error=fail):
        files.extend(name for name in dirs if is_link(folder / name))
        dirs[:] = [
            name
            for name in dirs
            if name not in (".venv", "__pycache__") and not is_link(folder / name)
        ]
        for name in files:
            path = folder / name
            relative = path.relative_to(directory)
            if (
                relative == Path(".complete")
                or name in (".venv", "__pycache__")
                or path.suffix == ".pyc"
            ):
                continue
            if is_link(path):
                digest = hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
            elif path.is_file():
                with path.open("rb") as file:
                    digest = hashlib.file_digest(file, "sha256").hexdigest()
            else:
                raise ValueError(f"Not a regular release file: {path}")
            hashes[relative.as_posix()] = digest
    return dict(sorted(hashes.items()))


def is_link(path):
    if path.is_symlink():
        return True
    if WINDOWS:
        try:
            return bool(
                path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        except FileNotFoundError:
            pass
    return False


def install_home():
    override = os.environ.get("TELECHANT_HOME")
    home = Path(override) if override is not None else Path.home() / "TeleChant"
    if not home.is_absolute():
        raise InstallError(message("absolute_path", name="TELECHANT_HOME"))
    if is_link(home):
        raise InstallError(message("home_occupied", path=home))
    marker = home / HOME_MARKER
    try:
        home.mkdir(parents=True, exist_ok=True)
    except FileExistsError:
        raise InstallError(message("home_occupied", path=home)) from None
    if is_link(home):
        raise InstallError(message("home_occupied", path=home))
    entries = list(home.iterdir())
    if not entries:
        try:
            file = marker.open("xb")
        except FileExistsError:
            raise InstallError(message("busy")) from None
        try:
            with file:
                file.write(MARKER.encode("ascii"))
        except BaseException:
            marker.unlink(missing_ok=True)
            raise
    elif not owned_home(marker):
        if (
            entries != [marker]
            or is_link(marker)
            or not marker.is_file()
            or marker.stat().st_size
        ):
            raise InstallError(message("home_occupied", path=home))
        with install_lock(home):
            if not owned_home(marker):
                if list(home.iterdir()) != [marker] or marker.stat().st_size:
                    raise InstallError(message("home_occupied", path=home))
                marker.write_bytes(MARKER.encode("ascii"))
    return home.resolve()


def owned_home(marker):
    return (
        not is_link(marker)
        and marker.is_file()
        and marker.read_bytes() == MARKER.encode("ascii")
    )


def clean_install_temps(home):
    for path in home.iterdir():
        # TemporaryDirectory appends eight lowercase letters, digits or underscores.
        if (
            re.fullmatch(r"\.telechant-tmp-[a-z0-9_]{8}", path.name)
            and not is_link(path)
            and path.is_dir()
        ):
            shutil.rmtree(path)


@contextmanager
def install_lock(home):
    with (home / HOME_MARKER).open("r+b") as lock:
        try:
            if WINDOWS:
                import msvcrt

                # Lock beyond EOF so another process can still read the ownership marker.
                lock.seek(65536)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise InstallError(message("busy")) from None
        yield


def outside_active_environment(path):
    for value in (os.environ.get("VIRTUAL_ENV"), os.environ.get("CONDA_PREFIX")):
        if (
            value
            and (root := Path(value)).is_absolute()
            and (
                path.is_relative_to(root)
                or path.resolve().is_relative_to(root.resolve())
            )
        ):
            return False
    return True


def program_directories():
    """Yield absolute PATH entries outside active Python environments."""
    for folder in os.get_exec_path():
        directory = Path(folder)
        if directory.is_absolute() and outside_active_environment(directory):
            yield directory


def find_program(name):
    for directory in program_directories():
        candidate = directory / name
        # Unlike Path.is_file(), this skips a folder that cannot be opened.
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return str(candidate)


def find_uv():
    filename = "uv.exe" if WINDOWS else "uv"
    for candidate in (
        os.environ.get("UV"),
        find_program(filename),
        Path.home() / ".local" / "bin" / filename,
        Path.home() / ".cargo" / "bin" / filename,
    ):
        if (
            candidate
            and Path(candidate).is_absolute()
            and outside_active_environment(Path(candidate).parent)
            and Path(candidate).is_file()
            and os.access(candidate, os.X_OK)
        ):
            return Path(candidate)
    raise InstallError(message("no_uv"))


def run(arguments, *, live=False, timeout=None, **options):
    stream = None if live else subprocess.PIPE
    with subprocess.Popen(
        arguments,
        stdin=subprocess.DEVNULL,
        stdout=stream,
        stderr=stream,
        encoding="utf-8",
        errors="replace",
        **options,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except (KeyboardInterrupt, subprocess.TimeoutExpired):
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise
    if process.returncode:
        operation = (
            Path(options["executable"]).name
            if isinstance(arguments, str)
            else " ".join(str(arg) for arg in arguments[1:3])
        )
        lines = (stderr or stdout or "").strip().splitlines()
        detail = lines[-1][:1000] if lines else ""
        raise InstallError(f"{operation}: exit {process.returncode}\n{detail}".rstrip())
    return (stdout or "").rstrip("\r\n")


def uv_environment(source):
    return {
        key: value
        for key, value in source.items()
        if (not key.upper().startswith("UV_") or key.upper() == "UV_CACHE_DIR")
        and key.upper()
        not in ("VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONHOME", "PYTHONPATH")
    }


def release_environment():
    env = uv_environment(os.environ)
    env.update(
        UV_NO_CONFIG="1",
        # Variables, because uv before 0.8 rejects the matching options.
        UV_PYTHON_PREFERENCE="only-managed",
        UV_PYTHON_INSTALL_BIN="0",
        UV_PYTHON_INSTALL_REGISTRY="0",
        PYTHONIOENCODING="utf-8",
        LC_ALL="en",
    )
    return env


START_ERRORS = (InstallError, OSError, subprocess.TimeoutExpired)

CHECK_PACKAGES = """
import csv
import io
import re
import stat
import sys
from importlib import import_module, metadata

sys.stderr.reconfigure(encoding="utf-8")
installed = set()
comfy_version = None
for dist in metadata.distributions():
    name = dist.name or "unknown distribution"
    key = re.sub(r"[-_.]+", "-", name).lower()
    installed.add(key)
    if key == "comfy-cli":
        comfy_version = dist.version
        if not comfy_version:
            sys.exit("comfy-cli: missing installed version metadata")
    try:
        # Distribution.files can omit entries whose files are already missing.
        record = dist.read_text("RECORD")
        files = [
            (file, int(size) if size else None)
            for file, _, size in csv.reader(io.StringIO(record or "", newline=""))
        ]
    except (OSError, ValueError, csv.Error) as error:
        sys.exit(f"{name}: cannot read installed file record: {error}")
    for file, size in files:
        path = dist.locate_file(file)
        try:
            info = path.stat()
        except FileNotFoundError:
            if file.endswith(".pyc"):
                continue
            sys.exit(f"{name}: missing {file}")
        except OSError as error:
            sys.exit(f"{name}: cannot check {file}: {error}")
        if not stat.S_ISREG(info.st_mode):
            sys.exit(f"{name}: not a file: {file}")
        if size is not None and info.st_size != size:
            sys.exit(f"{name}: wrong size for {file}: expected {size}, got {info.st_size}")

# An older installer may check a release that no longer uses some of these.
for name, module in (
    ("python-telegram-bot", "telegram"),
    ("pillow", "PIL.Image"),
    ("python-dotenv", "dotenv"),
    ("segno", "segno"),
    ("psutil", "psutil"),
):
    if name in installed:
        try:
            import_module(module)
        except Exception as error:
            sys.exit(f"{name}: could not import {module}: {type(error).__name__}: {error}")
print(comfy_version or "")
"""


def managed_python(uv, home, env):
    try:
        run(
            [
                uv,
                "python",
                "install",
                "--no-config",
                "3.13",
            ],
            cwd=home,
            env=env,
            live=True,
        )
        python = Path(
            run(
                [
                    uv,
                    "python",
                    "find",
                    "--no-config",
                    "--no-project",
                    "--system",
                    "3.13",
                ],
                cwd=home,
                env=env,
            )
        )
    except InstallError as error:
        raise InstallError(
            f"{error}\nCheck your connection, or update uv from astral.sh and retry."
        ) from None
    if not python.is_absolute() or not python.is_file():
        raise InstallError(
            "uv did not return an absolute path to managed Python 3.13. Update uv and retry."
        )
    return python


def sync_packages(uv, directory, env, python):
    run(
        [uv, "sync", "--locked", "--no-dev", "--python", python],
        cwd=directory,
        env=env,
        live=True,
    )


def build_environment(uv, directory, release, home):
    env = release_environment()
    venv = directory / ".venv"
    if is_link(venv):
        raise InstallError(message("occupied", path=venv))
    python = managed_python(uv, home, env)
    existed = venv.exists()
    for attempt in range(2):
        print(message("packages"), flush=True)
        try:
            synced = False
            sync_packages(uv, directory, env, python)
            synced = True
            print(message("checking"), flush=True)
            check_start(directory, release, home, env)
        except START_ERRORS:
            if (
                attempt
                or not (synced or existed)
                or is_link(venv)
                or (venv.exists() and not venv.is_dir())
            ):
                raise
            if venv.is_dir():
                shutil.rmtree(venv)
        else:
            return


def check_comfy_version(python, expected, env):
    comfy = python.with_name("comfy.exe" if WINDOWS else "comfy")
    if not comfy.is_file():
        raise InstallError(
            "comfy-cli: executable missing from the TeleChant environment"
        )
    with tempfile.TemporaryDirectory(prefix="telechant-cli-verify-") as directory:
        profile = Path(directory)
        isolated = {
            key: value
            for key, value in env.items()
            if key.upper() in {"SYSTEMROOT", "WINDIR"}
        }
        isolated.update(
            HOME=directory,
            USERPROFILE=directory,
            HOMEDRIVE=profile.drive,
            HOMEPATH=directory[len(profile.drive) :],
            APPDATA=str(profile / "AppData" / "Roaming"),
            LOCALAPPDATA=str(profile / "AppData" / "Local"),
            XDG_CONFIG_HOME=str(profile / ".config"),
            XDG_CACHE_HOME=str(profile / ".cache"),
            XDG_DATA_HOME=str(profile / ".local" / "share"),
            TMPDIR=directory,
            TEMP=directory,
            TMP=directory,
            DO_NOT_TRACK="1",
            PYTHONIOENCODING="utf-8",
        )
        actual = run(
            [comfy, "--no-json", "--version"], cwd=profile, env=isolated, timeout=30
        )
    if actual != expected:
        raise InstallError(
            "comfy-cli: executable version differs from the installed package"
        )


def check_start(directory, release, home, env):
    env = dict(env)
    env.pop("TELECHANT_VERSION", None)
    env.update(TELECHANT_HOME=str(home), TELECHANT_COMMAND="telechant")
    expected = display_version(release.version)
    if release.tag is None:
        env["TELECHANT_VERSION"] = release.version
        expected += MESSAGES["test"][0]
    python = directory / ".venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")
    comfy_version = run(
        [python, "-I", "-B", "-c", CHECK_PACKAGES],
        cwd=directory,
        env=env,
        timeout=60,
    )
    if comfy_version:
        check_comfy_version(python, comfy_version, env)
    actual = run(
        [python, "-B", directory / "bot.py", "--version"],
        cwd=directory,
        env=env,
        timeout=60,
    )
    if actual != expected:
        raise InstallError(
            message("verify", expected=repr(expected), actual=repr(actual))
        )


def atomic_write(path, content, mode=None):
    temporary = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    staged = Path(temporary.name)
    try:
        with temporary:
            temporary.write(content)
        if mode is not None:
            staged.chmod(mode)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


POSIX_LAUNCHER = """#!/bin/sh
# TeleChant release installer
home={home}
missing() {{
    printf '%s\\n' {missing} >&2
    exit 1
}}
version=$(cat "$home/current" 2>/dev/null && printf .) || missing
version=${{version%.}}
version=${{version%'
'}}
case "$version" in
    ''|[!a-zA-Z0-9]*|*[!a-zA-Z0-9._-]*) missing ;;
esac
folder=$home/versions/$version
[ -f "$folder/.complete" ] && [ -x "$folder/.venv/bin/python" ] &&
    [ -f "$folder/bot.py" ] || missing
exec "$folder/.venv/bin/python" -E -B "$folder/bot.py" "$@"
"""

WINDOWS_LAUNCHER = r"""@echo off
@rem TeleChant release installer
setlocal DisableDelayedExpansion
set "root={home}"
set "version="
2>nul <"%root%\current" set /p "version="
if not defined version goto missing
for %%F in ("%root%\current") do set "size=%%~zF"
setlocal EnableDelayedExpansion
set "bad=!version!"
for %%C in (a b c d e f g h i j k l m n o p q r s t u v w x y z 0 1 2 3 4 5 6 7 8 9 . _ -) do if defined bad set "bad=!bad:%%C=!"
if defined bad goto missing
if "!version:~0,1!"=="." goto missing
if "!version:~0,1!"=="_" goto missing
if "!version:~0,1!"=="-" goto missing
if "!version:~-1!"=="." goto missing
set "length=2"
for /l %%I in (0,1,99) do if not "!version:~%%I,1!"=="" set /a length+=1
if not "!length!"=="!size!" goto missing
endlocal
set "folder=%root%\versions\%version%"
if not exist "%folder%\.complete" goto missing
if not exist "%folder%\.venv\Scripts\python.exe" goto missing
if not exist "%folder%\bot.py" goto missing
endlocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%folder%\.venv\Scripts\python.exe" -E -B "%folder%\bot.py" %*
:missing
echo TeleChant could not start. Reinstall TeleChant. 1>&2
exit /b 1
"""


def launcher_bytes(path):
    if not path.exists() and not is_link(path):
        return None
    if not is_link(path) and path.is_file():
        with path.open("rb") as file:
            prefix = file.read(256).splitlines()
            if len(prefix) > 1 and prefix[1] in (
                f"# {MARKER}".encode("ascii"),
                f"@rem {MARKER}".encode("ascii"),
            ):
                file.seek(0)
                return file.read()
    raise InstallError(message("collision", path=path))


def windows_home(home, launcher):
    if home == (Path.home() / "TeleChant").resolve():
        return r"%USERPROFILE%\TeleChant", None
    # A junction lets cmd use a custom Unicode path without parsing it as batch text.
    suffix = hashlib.sha256(os.fsencode(str(home))).hexdigest()[:16]
    junction = launcher.with_name(f".telechant-home-{suffix}")
    if junction.is_junction():
        if junction.resolve() != home:
            raise InstallError(message("collision", path=junction))
        return f"%~dp0{junction.name}", None
    if junction.exists() or junction.is_symlink():
        raise InstallError(message("collision", path=junction))
    env = {
        **os.environ,
        "_TELECHANT_JUNCTION": str(junction),
        "_TELECHANT_TARGET": str(home),
    }
    cmd = Path(os.environ["SystemRoot"]) / "System32/cmd.exe"
    try:
        run(
            f'"{cmd}" /d /v:off /c mklink /j "%_TELECHANT_JUNCTION%" "%_TELECHANT_TARGET%"',
            executable=cmd,
            env=env,
        )
    except BaseException:
        if junction.is_junction() and junction.resolve() == home:
            junction.rmdir()
        raise
    return f"%~dp0{junction.name}", junction


def switch(home, release, launcher, manifest=None):
    """Publish a verified version and make it the active one."""
    old_launcher = launcher_bytes(launcher)
    current = home / "current"
    if is_link(current) or (current.exists() and not current.is_file()):
        raise InstallError(message("occupied", path=current))
    previous = current.read_bytes() if current.exists() else None
    newline = "\r\n" if WINDOWS else "\n"
    selected = (release.version + newline).encode("ascii")
    complete = home / "versions" / release.version / ".complete"
    junction = None
    replacement = None
    try:
        if WINDOWS:
            location, junction = windows_home(home, launcher)
            replacement = (
                WINDOWS_LAUNCHER.format(home=location)
                .replace("\n", "\r\n")
                .encode("ascii")
            )
        else:
            replacement = POSIX_LAUNCHER.format(
                home=shlex.quote(str(home)), missing=shlex.quote(message("missing"))
            ).encode("utf-8")
        if manifest is not None:
            atomic_write(
                complete, json.dumps(manifest, indent=2).encode("utf-8") + b"\n"
            )
        if previous != selected:
            atomic_write(current, selected)
        if old_launcher != replacement or not os.access(launcher, os.X_OK):
            atomic_write(launcher, replacement, 0o755)
    except BaseException:
        if manifest is not None:
            complete.unlink(missing_ok=True)
        if (
            previous != selected
            and current.is_file()
            and current.read_bytes() == selected
        ):
            if previous is None:
                current.unlink()
            else:
                atomic_write(current, previous)
        if (
            replacement is not None
            and old_launcher != replacement
            and launcher_bytes(launcher) == replacement
        ):
            if old_launcher is None:
                launcher.unlink()
            else:
                atomic_write(launcher, old_launcher, 0o755)
        if junction is not None:
            junction.rmdir()
        raise


def data_format(path, *, program=False):
    try:
        if is_link(path):
            raise ValueError
        source = path.read_text(encoding="utf-8")
        if program:
            value = next(
                ast.literal_eval(item.value)
                for item in ast.parse(source).body
                if isinstance(item, ast.Assign)
                and any(
                    isinstance(target, ast.Name) and target.id == "DATA_FORMAT"
                    for target in item.targets
                )
            )
        else:
            value = int(source.strip())
        if type(value) is int and value > 0:
            return value
    except FileNotFoundError:
        if not program:
            return 1
    except (OSError, ValueError, SyntaxError, StopIteration):
        pass
    raise InstallError(message("format_invalid", path=path))


def copy_private(source, destination):
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode) or is_link(source):
        raise OSError("Not a regular file")
    fd = os.open(
        source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    )
    with os.fdopen(fd, "rb") as incoming:
        if not os.path.samestat(info, os.fstat(incoming.fileno())):
            raise OSError("Source changed before copying")
        fd = os.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o600,
        )
        with os.fdopen(fd, "wb") as outgoing:
            shutil.copyfileobj(incoming, outgoing)


def copy_data(source, destination):
    if is_link(source):
        raise OSError("Not a regular data directory")
    destination.mkdir(mode=0o700)
    for path in source.iterdir():
        if is_link(path) or path.name == "bot.lock":
            continue
        if path.is_dir():
            copy_data(path, destination / path.name)
        elif path.is_file():
            copy_private(path, destination / path.name)


def backup(home):
    backups = home / "backups"
    destination = backups / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S-%fZ")
    created = False
    try:
        if is_link(backups):
            raise OSError("Not a regular backup directory")
        backups.mkdir(mode=0o700, exist_ok=True)
        destination.mkdir(mode=0o700)
        created = True
        data, env = home / "data", home / ".env"
        if not is_link(data) and data.is_dir():
            copy_data(data, destination / "data")
        if not is_link(env) and env.is_file():
            copy_private(env, destination / ".env")
    except BaseException as error:
        if created:
            shutil.rmtree(destination, ignore_errors=True)
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        raise InstallError(message("backup_failed", path=destination)) from None
    print(message("backup_saved", path=destination))


def version_folder(versions, name):
    if (
        not name
        or any(separator in name for separator in "/\\:")
        or name in (".", "..")
    ):
        raise InstallError(message("occupied", path=versions / name))
    folder = versions / name
    if is_link(versions) or is_link(folder) or not folder.is_dir():
        raise InstallError(message("occupied", path=folder))
    return folder


def unmodified(folder):
    complete = folder / ".complete"
    try:
        if is_link(complete) or not complete.is_file():
            return False
        saved = json.loads(complete.read_text(encoding="utf-8"))
        return saved["version"] == folder.name and saved["files"] == file_hashes(folder)
    except (OSError, ValueError, TypeError, KeyError):
        return False


def switch_release(home, release, launcher, manifest, current):
    previous = None
    modified = False
    if current and current != release.version:
        versions = home / "versions"
        previous = version_folder(versions, current)
        directory = version_folder(versions, release.version)
        modified = not unmodified(previous)
        new_format = data_format(directory / "app/storage/data_files.py", program=True)
        if new_format > data_format(home / "data/format.local"):
            backup(home)
    launcher.parent.mkdir(parents=True, exist_ok=True)
    switch(home, release, launcher, manifest)
    if modified:
        print(message("kept_modified", path=previous))
    return previous


def on_path(directory):
    directory = directory.resolve()
    return any(
        Path(item).is_absolute() and Path(item).resolve() == directory
        for item in os.get_exec_path()
    )


def update_path(uv, directory):
    try:
        if not on_path(directory):
            env = uv_environment(os.environ)
            env["UV_TOOL_BIN_DIR"] = str(directory)
            run([uv, "tool", "update-shell"], env=env, timeout=30)
    except (Exception, KeyboardInterrupt):
        return False
    return True


def resolve_release(archive):
    source = os.environ.get("TELECHANT_SOURCE")
    if source is None:
        return select_release(github_releases())
    if re.fullmatch(r"[0-9a-fA-F]{40}", source):
        commit = source.lower()
        return Release(f"test-{commit[:12]}", None, f"{ARCHIVES}/{commit}")
    source = Path(source)
    if (
        not source.is_absolute()
        or not source.is_file()
        or not source.name.endswith(".tar.gz")
    ):
        raise InstallError(message("bad_source"))
    with source.open("rb") as file:
        digest = copy_archive(file, archive)
    return Release(f"test-{digest[:12]}", None)


def current_version(home):
    current = home / "current"
    if is_link(current) or (current.exists() and not current.is_file()):
        raise InstallError(message("occupied", path=current))
    return current.read_text(encoding="ascii").strip() if current.exists() else ""


def install_release(home, uv, release, archive, launcher):
    """Prepare a release and return its manifest for switch, or None if installed."""
    versions = home / "versions"
    if is_link(versions) or (versions.exists() and not versions.is_dir()):
        raise InstallError(message("occupied", path=versions))
    versions.mkdir(exist_ok=True)
    directory = versions / release.version
    if (
        is_link(directory)
        or directory.parent.resolve() != versions
        or (directory.exists() and not directory.is_dir())
    ):
        raise InstallError(message("occupied", path=directory))
    complete = directory / ".complete"
    if is_link(complete) or (complete.exists() and not complete.is_file()):
        raise InstallError(message("occupied", path=complete))
    if complete.is_file():
        saved = json.loads(complete.read_text(encoding="utf-8"))
        if (
            not isinstance(saved, dict)
            or saved.get("version") != release.version
            or saved.get("tag") != release.tag
        ):
            raise InstallError(f"Invalid installation marker: {complete}")
        build_environment(uv, directory, release, home)
        return None

    label = display_version(release.version)
    if release.tag is None:
        label += message("test")
    print(message("plan", version=label, path=directory), flush=True)
    print(message("launcher", path=launcher), flush=True)
    if not archive.exists():
        print(message("download"), flush=True)
        with github(release.url) as response:
            copy_archive(response, archive)
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir()
    unpack(archive, directory)
    manifest = {
        "version": release.version,
        "tag": release.tag,
        "files": file_hashes(directory),
    }
    build_environment(uv, directory, release, home)
    return manifest


def prepare_release(home, uv, launcher, *, updating=False):
    with tempfile.TemporaryDirectory(prefix=".telechant-tmp-", dir=home) as temporary:
        archive = Path(temporary) / "release.tar.gz"
        release = resolve_release(archive)
        if release is None:
            print(message("empty"))
            return
        current = current_version(home)
        if updating and current == release.version:
            return release, current, None
        installed, selected = version_key(current), version_key(release.version)
        if installed is not None and selected is not None and installed > selected:
            print(
                message(
                    "newer",
                    current=display_version(current),
                    version=display_version(release.version),
                )
            )
            return
        manifest = install_release(home, uv, release, archive, launcher)
    return release, current, manifest


def fixed_launcher():
    launcher = (
        Path.home() / ".local" / "bin" / ("telechant.cmd" if WINDOWS else "telechant")
    )
    launcher_bytes(launcher)
    return launcher


def install(home, uv):
    launcher = fixed_launcher()
    launcher_dir = launcher.parent
    if (prepared := prepare_release(home, uv, launcher)) is None:
        return
    release, current, manifest = prepared

    latest = manifest is None and current == release.version and launcher.is_file()
    # A run stopped halfway can leave the launcher or PATH unfinished.
    switch_release(home, release, launcher, manifest, current)
    path_updated = update_path(uv, launcher_dir)
    if latest:
        print(message("latest", version=display_version(release.version)))
    print(message("ready"))
    command = (
        "& '" + str(launcher).replace("'", "''") + "'"
        if WINDOWS
        else shlex.quote(str(launcher))
    )
    print(message("fallback", command=command))
    if not path_updated:
        print(message("manual_path", path=launcher_dir))


def report_failure(text):
    print(text, file=sys.stderr, flush=True)
    marker = os.environ.get("TELECHANT_INSTALL_STATUS")
    if marker and Path(marker).is_absolute():
        try:
            Path(marker).touch(exist_ok=False)
        except OSError:
            pass


class Terminated(KeyboardInterrupt):
    pass


def configure_output():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def run_installer(action, home=None):
    configure_output()

    def terminate(_signum, _frame):
        raise Terminated

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        if home is None:
            home = install_home()
        elif not home.is_absolute() or is_link(home):
            raise InstallError(message("home_occupied", path=home))
        else:
            home = home.resolve()
        marker = home / HOME_MARKER
        if not owned_home(marker):
            raise InstallError(message("home_occupied", path=home))
        with install_lock(home):
            clean_install_temps(home)
            action(home, find_uv())
    except KeyboardInterrupt as error:
        report_failure(message("interrupted"))
        return 143 if isinstance(error, Terminated) else 130
    except Exception as error:
        text = str(error) or type(error).__name__
        report_failure(message("failed", detail=text))
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous)
    return 0


def main():
    return run_installer(install)


if __name__ == "__main__":
    sys.exit(main())
