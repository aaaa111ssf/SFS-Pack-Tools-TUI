#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import hashlib
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Iterable

SCRIPT_DIR = Path(__file__).resolve().parent
# 单文件 EXE 运行时解压到临时目录；AssetRipper 需放在 EXE 旁而非临时目录。
RUNTIME_DATA_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else SCRIPT_DIR


def cache_root() -> Path:
    """可写缓存目录：优先用户应用数据目录，程序装到只读目录也能用。"""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME")
    if base:
        return Path(base) / "SFS_Pack_Tool"
    return Path.home() / ".sfs_pack_tool"
ASSET_RIPPER_REPOSITORY = "https://github.com/AssetRipper/AssetRipper/releases/latest/download"
ASSET_RIPPER_CRASH_CODES = {3221226505, -1073740791}
BUILD_KEYS = ("WindowsBuild", "AndroidBuild", "MacBuild", "IOS_Build")
# 下载默认固定到与内置版一致的版本，避免 latest 漂移
ASSET_RIPPER_DEFAULT_VERSION = "1.1.4"
ASSET_RIPPER_VERSION_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
MAX_PACK_BYTES = 256 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 400 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 20000
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024
OUTPUT_MARKER = ".sfs_pack_tool_output"


def normalize_ripper_version(version: str | None) -> str | None:
    """校验 AssetRipper 版本号，只允许 x.y.z 或 vx.y.z，防止路径/URL 注入。"""
    if version is None or str(version).strip() == "":
        return None
    match = ASSET_RIPPER_VERSION_RE.fullmatch(str(version).strip())
    if not match:
        raise ExportError(
            f"AssetRipper 版本号不合法 {version!r} 只允许形如 1.1.4 或 v1.1.4")
    return match.group(1)


class ExportError(RuntimeError):
    """导出过程中的可预期错误（嵌套影响链上的代码缩进）。"""


class AssetRipperExitError(ExportError):
    def __init__(self, returncode: int, log_path: Path):
        self.returncode = returncode
        self.log_path = log_path
        super().__init__(
            f"AssetRipper 启动后立即退出 退出码 {returncode} 日志 {log_path}\n"
            f"日志末尾\n{log_tail(log_path)}"
        )


def log(message: str) -> None:
    print(message, flush=True)


def platform_asset_name() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    arm64 = machine in {"arm64", "aarch64"}

    if system == "windows":
        return "AssetRipper_win_arm64.zip" if arm64 else "AssetRipper_win_x64.zip"
    if system == "darwin":
        return "AssetRipper_mac_arm64.tar.xz" if arm64 else "AssetRipper_mac_x64.tar.xz"
    if system == "linux":
        return "AssetRipper_linux_arm64.tar.xz" if arm64 else "AssetRipper_linux_x64.tar.xz"
    raise ExportError(f"暂不支持的操作系统 {platform.system()} 请使用 --asset-ripper 指定 AssetRipper 可执行文件")


RIPPER_EXE_NAMES = (
    "assetripper.gui.free.exe", "assetripper.gui.free",
    "assetripper.gui.exe", "assetripper.gui",
    "assetripper.exe",
)


def executable_candidates(directory: Path) -> Iterable[Path]:
    """在目录（含子目录）里找 AssetRipper 的 GUI 可执行文件。

    用户自己解压的包可能多套一层目录，所以是递归找；名字按小写比对，避免大小写差异。
    """
    for candidate in directory.rglob("*"):
        if candidate.is_file() and candidate.name.lower() in RIPPER_EXE_NAMES:
            yield candidate


def cli_only_builds(directory: Path) -> list[Path]:
    """用户可能下成 CLI 版（AssetRipper.CLI.exe）——那个不提供网页界面，本工具用不了。"""
    return [p for p in directory.rglob("*.exe")
            if p.is_file() and "cli" in p.name.lower()]


def bundled_asset_ripper_candidates() -> list[Path]:
    """在【打包内置】与【工程 third_party】里查找自带 AssetRipper，避免联网下载卡死。

    优先级：exe/_MEIPASS 内 third_party -> 源码目录 third_party -> 旧约定 .assetripper。
    """
    roots: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))          # 单文件 EXE 解压目录（spec datas 里的 third_party）
    if not getattr(sys, "frozen", False):
        roots.append(SCRIPT_DIR)             # 源码模式：build_kit/third_party/...
    roots.append(RUNTIME_DATA_DIR)           # 旧版约定 exe/脚本旁 .assetripper
    roots.append(cache_root())               # 用户可写缓存目录

    result: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        for sub in ("third_party/assetripper-1.1.4", "third_party/assetripper", ".assetripper"):
            directory = root / sub
            if not directory.is_dir():
                continue
            for candidate in executable_candidates(directory):
                key = str(candidate.resolve())
                if key not in seen:
                    seen.add(key)
                    result.append(candidate)
    return result


def _validate_archive_count_and_size(names: list[str], sizes: list[int]) -> None:
    """限制归档成员数量和总展开大小，防压缩炸弹。"""
    if len(names) > MAX_ARCHIVE_MEMBERS:
        raise ExportError(f"压缩包成员过多 {len(names)} 超过上限 {MAX_ARCHIVE_MEMBERS}")
    total = sum(max(0, n) for n in sizes)
    if total > MAX_ARCHIVE_BYTES:
        raise ExportError(f"压缩包展开后过大 {total} 字节 超过上限 {MAX_ARCHIVE_BYTES}")


def _validate_zip_members(archive: zipfile.ZipFile, root: Path) -> None:
    """校验 zip 内所有成员都在 root 之下，拒绝绝对路径 / .. / 符号链接。"""
    root = root.resolve()
    infos = archive.infolist()
    _validate_archive_count_and_size([i.filename for i in infos], [i.file_size for i in infos])
    for info in infos:
        name = info.filename
        if name.startswith("/") or name.startswith("\\") or ":" in name.split("/", 1)[0]:
            raise ExportError(f"压缩包含非法绝对路径成员 {name}")
        mode = (info.external_attr >> 16) & 0xFFFF
        if stat.S_ISLNK(mode):
            raise ExportError(f"压缩包含符号链接成员 {name} 已拒绝")
        dest = (root / name).resolve()
        if dest != root and root not in dest.parents:
            raise ExportError(f"压缩包成员路径越界 路径穿越 {name}")


def _validate_tar_members(archive: tarfile.TarFile, root: Path) -> None:
    """校验 tar 成员：只允许普通文件和目录，全程在 root 内，且限制数量与大小。"""
    root = root.resolve()
    members = archive.getmembers()
    _validate_archive_count_and_size([m.name for m in members], [m.size for m in members])
    for member in members:
        name = member.name
        if not name or name.startswith(("/", "\\")) or ":" in name.split("/", 1)[0]:
            raise ExportError(f"压缩包含非法绝对路径成员 {name}")
        if ".." in Path(name).parts:
            raise ExportError(f"压缩包成员路径越界 路径穿越 {name}")
        if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
            raise ExportError(f"压缩包含不支持的成员类型（链接/设备等） {name} 已拒绝")
        dest = (root / name).resolve()
        if dest != root and root not in dest.parents:
            raise ExportError(f"压缩包成员路径越界 路径穿越 {name}")


def install_asset_ripper(tool_directory: Path, version: str | None = None) -> Path:
    """下载官方发行包，解压后返回 GUI Free 可执行文件。"""
    version = normalize_ripper_version(version) or ASSET_RIPPER_DEFAULT_VERSION
    asset_name = platform_asset_name()
    url = f"https://github.com/AssetRipper/AssetRipper/releases/download/{version}/{asset_name}"
    download_path = tool_directory.parent / f"v{version}_{asset_name}"

    tool_directory.mkdir(parents=True, exist_ok=True)
    log(f"[*] 未找到 AssetRipper 正在下载兼容版 {version} {asset_name}")
    part_path = download_path.with_name(download_path.name + ".part")
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(url, timeout=60) as response, part_path.open("wb") as output:
            total = 0
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise ExportError(
                        f"AssetRipper 发行包超过 {MAX_DOWNLOAD_BYTES // 1024 // 1024} MB 已中止下载")
                digest.update(chunk)
                output.write(chunk)
        os.replace(part_path, download_path)
        log(f"[*] 已下载 {asset_name} {total:,} 字节 sha256={digest.hexdigest()}")
    except (urllib.error.URLError, OSError) as exc:
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass
        raise ExportError(f"下载 AssetRipper 失败 {exc} 可手动下载后使用 --asset-ripper 指定可执行文件") from exc

    try:
        if asset_name.endswith(".zip"):
            root = tool_directory.resolve()
            with zipfile.ZipFile(download_path) as archive:
                _validate_zip_members(archive, root)
                archive.extractall(root)
        else:
            with tarfile.open(download_path, mode="r:xz") as archive:
                # 旧 Python 也走同一套安全校验，不依赖 3.12 的 filter
                _validate_tar_members(archive, tool_directory.resolve())
                archive.extractall(tool_directory)
    except (OSError, tarfile.TarError, zipfile.BadZipFile) as exc:
        raise ExportError(f"解压 AssetRipper 失败 {exc}") from exc
    finally:
        if download_path.exists():
            download_path.unlink()

    candidates = list(executable_candidates(tool_directory))
    if not candidates:
        raise ExportError("AssetRipper 已下载 但未找到 AssetRipper.GUI.Free 可执行文件")

    executable = candidates[0]
    if os.name != "nt":
        executable.chmod(executable.stat().st_mode | 0o111)
    return executable


def resolve_asset_ripper(
    user_value: str | None, auto_download: bool, version: str | None = None,
) -> Path:
    """定位 AssetRipper 可执行文件。

    优先级：显式指定 → （给了版本）该版本缓存/下载 → 内置版 → 最新版下载。

    `version` 用于「内置版反编译效果不好」时换版本；给了 version 就**跳过内置版**，
    否则"指定版本"会被内置版静默顶掉、用户以为换了其实没换——这种静默失败必须避免。
    """
    version = normalize_ripper_version(version)
    if user_value:
        candidate = Path(user_value).expanduser().resolve()
        if not candidate.is_file():
            raise ExportError(f"指定的 AssetRipper 不存在 {candidate}")
        return candidate

    if version:
        # 1) 已下载缓存优先（重复导出同一版本不必再下一遍）
        target = cache_root() / ".assetripper" / f"v{version}"
        cached = list(executable_candidates(target)) if target.is_dir() else []
        if cached:
            log(f"[*] 复用已下载的 AssetRipper {version}")
            return cached[0]

        # 2) 与**内置那份**同版本 → 直接用内置，别为了"换版本"再下一遍同样的东西。
        #    必须精确比对 third_party/assetripper-<ver> 目录名：
        #    用子串匹配的话 "1.1" 会命中 "assetripper-1.1.4"，"1.0.1" 也可能
        #    命中缓存目录，导致"指定版本"名不副实。
        for cand in bundled_asset_ripper_candidates():
            parts = {part.lower() for part in Path(cand).parts}
            if f"assetripper-{version}".lower() in parts:
                log(f"[*] AssetRipper {version} 与内置版一致，直接使用内置版")
                return cand

        # 3) 需要下载
        if not auto_download:
            raise ExportError(
                f"指定了 AssetRipper {version} 但本地没有缓存，且已禁用自动下载")
        return install_asset_ripper(target, version=version)

    bundled = bundled_asset_ripper_candidates()
    if bundled:
        executable = bundled[0]
        if os.name != "nt":
            executable.chmod(executable.stat().st_mode | 0o111)
        return executable
    if not auto_download:
        hint = Path(getattr(sys, "_MEIPASS", RUNTIME_DATA_DIR)) / "third_party" / "assetripper-1.1.4"
        raise ExportError(
            f"未找到 AssetRipper 内置版本缺失 请确认以下位置存在"
            f"AssetRipper.GUI.Free.exe {hint} 或使用 --asset-ripper 指定其它可执行文件"
        )
    return install_asset_ripper(cache_root() / ".assetripper")


def read_pack(input_path: Path) -> dict:
    try:
        size = input_path.stat().st_size
    except OSError as exc:
        raise ExportError(f"无法读取 .pack JSON {exc}") from exc
    if size > MAX_PACK_BYTES:
        raise ExportError(
            f".pack 文件过大 {size:,} 字节 超过上限 {MAX_PACK_BYTES // 1024 // 1024} MB 已拒绝")
    try:
        with input_path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExportError(f"无法读取 .pack JSON {exc}") from exc
    if not isinstance(data, dict):
        raise ExportError(".pack 根节点必须是 JSON 对象")
    return data


def decode_pack_resources(input_path: Path, destination: Path, platforms: str = "single") -> list[Path]:
    """将 Base64 AssetBundle 和可选 CodeAssembly 写入临时目录。

    platforms="single"（默认）只解码**一个平台**的 bundle（Windows 优先，缺失时按
    Mac/Android/iOS 顺延）：四个平台包里是同一批资产的各平台序列化版本，全部解码
    会让 AssetRipper 把每个部件导出 4 份（X / X_0 / X_1 / X_2 / X_3），工程直接翻 4 倍。
    Toolkit 用 Windows 版本即可。platforms="all" 保留旧的整包解码行为。
    """
    data = read_pack(input_path)
    destination.mkdir(parents=True, exist_ok=True)
    bundles: list[Path] = []

    available: list[tuple[str, bytes]] = []
    for key in BUILD_KEYS:
        value = data.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            log(f"[!] 跳过 {key} 该字段不是 Base64 字符串")
            continue
        if len(value) > MAX_PACK_BYTES:
            raise ExportError(f"{key} 字段过大 {len(value):,} 字符 超过上限已拒绝")
        try:
            raw = base64.b64decode(value, validate=True)
        except (ValueError, UnicodeError) as exc:
            log(f"[!] 跳过 {key} Base64 解码失败 {exc}")
            continue
        if not raw.startswith(b"UnityFS"):
            log(f"[!] 跳过 {key} 解码内容不是 UnityFS AssetBundle")
            continue
        available.append((key, raw))

    if platforms == "single" and available:
        chosen = [available[0]]
        skipped = [k for k, _ in available[1:]]
        if skipped:
            log(f"[+] 单平台导出：仅解码 {chosen[0][0]}（其余 {','.join(skipped)} 平台内容相同 跳过避免重复）")
    else:
        chosen = available

    for key, raw in chosen:
        bundle_path = destination / f"{key}.bundle"
        bundle_path.write_bytes(raw)
        bundles.append(bundle_path)
        log(f"[+] 已解码 {key} {len(raw):,} 字节")

    code_assembly = data.get("CodeAssembly")
    if isinstance(code_assembly, str) and code_assembly:
        if len(code_assembly) > MAX_PACK_BYTES:
            raise ExportError(f"CodeAssembly 字段过大 {len(code_assembly):,} 字符 超过上限已拒绝")
        try:
            assembly_bytes = base64.b64decode(code_assembly, validate=True)
            assembly_path = destination / "CodeAssembly.dll"
            assembly_path.write_bytes(assembly_bytes)
            log(f"[+] 已解码 CodeAssembly {len(assembly_bytes):,} 字节")
        except (ValueError, UnicodeError) as exc:
            log(f"[!] CodeAssembly 解码失败 继续只导出资源 {exc}")

    if not bundles:
        keys = ",".join(BUILD_KEYS)
        raise ExportError(f"未在 .pack 中找到可用 UnityFS AssetBundle 检查字段 {keys}")
    return bundles


def unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def stdout_log_path(log_path: Path) -> Path:
    """进程标准输出单独一个文件，避免和 AssetRipper 自己的 --log-path 抢同一个文件。"""
    return log_path.with_name(log_path.stem + ".stdout.log")


def log_tail(log_path: Path, limit: int = 4000) -> str:
    """把标准输出和 AssetRipper 自己的日志拼起来看，两种启动模式都能排错。"""
    parts: list[str] = []
    for path in (stdout_log_path(log_path), log_path):
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if text:
            parts.append(text)
    merged = "\n".join(parts).strip()
    return merged[-limit:] if merged else "日志为空"


def has_unsupported_advanced_options(log_path: Path) -> bool:
    text = log_tail(log_path).lower()
    return ("unrecognized command or argument '--headless'" in text
            or "'--log' was not matched" in text
            or "unknown argument name" in text)


def wait_for_server(base_url: str, process: subprocess.Popen[object], log_path: Path, timeout: float = 25.0) -> None:
    deadline = time.monotonic() + timeout
    latest_error = "服务未响应"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssetRipperExitError(process.returncode, log_path)
        try:
            with urllib.request.urlopen(f"{base_url}/", timeout=2) as response:
                body = response.read(8192)
                # 确认响应确实来自 AssetRipper，避免把别的本机服务当成导出端
                if response.status == 200 and b"assetripper" in body.lower():
                    return
                latest_error = "端口返回内容不是 AssetRipper"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            latest_error = str(exc)
        time.sleep(0.4)
    raise ExportError(f"等待 AssetRipper 服务超时 {latest_error} 日志 {log_path}")


def post_path(base_url: str, endpoint: str, target_path: Path) -> None:
    body = urllib.parse.urlencode({"path": str(target_path)}).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url}{endpoint}",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        # AssetRipper 正常情况下会以 302 跳回首页；urllib 会自动跟随该跳转。
        with urllib.request.urlopen(request, timeout=900) as response:
            response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ExportError(f"AssetRipper 请求 {endpoint} 失败 {exc}") from exc


_CLI_OPTION_CACHE: dict[tuple, set[str]] = {}


def probe_cli_options(executable: Path) -> set[str]:
    """问一次 --help，看这个版本的 AssetRipper 认哪些参数。

    1.x 只有 --port/--launch-browser，2.x 换成了 --headless/--log/--log-path，
    混用会直接被判"未知参数"退出，所以必须先问清楚再拼命令。
    """
    try:
        stat = executable.stat()
    except OSError:
        return set()
    key = (str(executable), stat.st_mtime_ns, stat.st_size)
    cached = _CLI_OPTION_CACHE.get(key)
    if cached is not None:
        return cached
    options: set[str] = set()
    try:
        proc = subprocess.run(
            [str(executable), "--help"], capture_output=True, text=True,
            timeout=40, cwd=str(executable.parent),
        )
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        for name in ("--headless", "--log-path", "--log", "--port", "--launch-browser"):
            if name in text:
                options.add(name)
    except (OSError, subprocess.SubprocessError):
        pass
    _CLI_OPTION_CACHE[key] = options
    return options


def build_ripper_command(
    executable: Path, port: int, log_path: Path, options: set[str], mode: str
) -> list[str]:
    """按探到的参数拼启动命令；探不到就只给 --port，最保守。"""
    if mode == "headless" and "--headless" in options:
        command = [str(executable), "--headless", "--port", str(port)]
        if "--log" in options:
            command.append("--log")
        if "--log-path" in options:
            command += ["--log-path", str(log_path)]
        return command
    if mode == "compat" and "--launch-browser" in options:
        return [str(executable), "--port", str(port), "--launch-browser", "false"]
    return [str(executable), "--port", str(port)]


def start_asset_ripper(
    executable: Path, port: int, log_path: Path,
    options: set[str] | None = None, mode: str = "headless",
) -> subprocess.Popen[object]:
    if options is None:
        options = probe_cli_options(executable)
    command = build_ripper_command(executable, port, log_path, options, mode)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # 标准输出另存一份：--log-path 那个文件由 AssetRipper 自己独占，我们不能同时占着
    out_path = stdout_log_path(log_path)
    out_file = out_path.open("w", encoding="utf-8")
    try:
        return subprocess.Popen(
            command,
            stdout=out_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            cwd=str(executable.parent),
        )
    except OSError as exc:
        out_file.close()
        raise ExportError(f"无法启动 AssetRipper {exc}") from exc


def stop_process(process: subprocess.Popen[object]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def count_files(root: Path, extensions: set[str]) -> int:
    if not root.is_dir():
        return 0
    return sum(1 for item in root.rglob("*") if item.is_file() and item.suffix.lower() in extensions)


def list_project_files(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted(str(item.relative_to(directory)) for item in directory.rglob("*") if item.is_file())


# SFS 把零件自己的贴图/音频以 byte[] 塞进 "Pack Data" ScriptableObject，导出后就是
# .asset 文件里的一段 base64/hex 载荷——它**不会**自动变成可播放的 .wav/.ogg。
# 这里把它们识别出来，让用户能一眼确认「音频 Pack Data 确实保留下来了」。
AUDIO_SIGNATURES = (
    (b"RIFF", ".wav"),
    (b"OggS", ".ogg"),
    (b"ID3", ".mp3"),
    (b"fLaC", ".flac"),
    (b"\xff\xfb", ".mp3"),
    (b"\xff\xf3", ".mp3"),
    (b"\xff\xf2", ".mp3"),
)
TEXTURE_SIGNATURES = (
    (b"\x89PNG", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"DDS ", ".dds"),
    (b"GIF8", ".gif"),
    (b"BM", ".bmp"),
)
# 超过这个大小的 .asset 不逐字节扫，避免异常文件拖垮导出
PACK_DATA_SCAN_LIMIT = 64 * 1024 * 1024


def _payload_candidates(text: str):
    """从 Unity YAML 里取出可能的二进制载荷：byte[] 会被写成 base64 或 hex 长串。"""
    for m in re.finditer(r"[A-Za-z0-9+/]{64,}={0,2}", text):
        try:
            data = base64.b64decode(m.group(), validate=True)
        except (ValueError, UnicodeError):
            continue
        if len(data) >= 64:
            yield data
    for m in re.finditer(r"[0-9a-fA-F]{128,}", text):
        raw = m.group()
        if len(raw) % 2:
            raw = raw[:-1]
        try:
            data = bytes.fromhex(raw)
        except ValueError:
            continue
        if len(data) >= 64:
            yield data


def classify_payload(data: bytes) -> str:
    """判断一段字节是什么：'audio:wav' / 'texture:png' / '' 表示认不出。"""
    head = data[:64]
    for sig, ext in AUDIO_SIGNATURES:
        if head.startswith(sig):
            return f"audio:{ext}"
    for sig, ext in TEXTURE_SIGNATURES:
        if head.startswith(sig):
            return f"texture:{ext}"
    return ""


def scan_pack_data_payloads(assets_dir: Path) -> dict:
    """扫 .asset（SFS 的 Pack Data 就落在这些文件里）内嵌的音频/贴图字节流。

    返回 {"asset_files","pack_data_files","audio_pack_files","audio_kinds",
          "audio_samples","texture_pack_files","texture_samples"}
    """
    assets = Path(assets_dir)
    result: dict = {
        "asset_files": 0,
        "pack_data_files": 0,
        "audio_pack_files": 0,
        "audio_kinds": {},
        "audio_samples": [],
        "texture_pack_files": 0,
        "texture_samples": [],
    }
    if not assets.is_dir():
        return result
    for f in assets.rglob("*.asset"):
        result["asset_files"] += 1
        try:
            if f.stat().st_size > PACK_DATA_SCAN_LIMIT:
                continue
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        kinds: set[str] = set()
        for data in _payload_candidates(text):
            kind = classify_payload(data)
            if kind:
                kinds.add(kind)
        if not kinds:
            continue
        result["pack_data_files"] += 1
        rel = str(f.relative_to(assets))
        audios = sorted(k for k in kinds if k.startswith("audio:"))
        textures = sorted(k for k in kinds if k.startswith("texture:"))
        if audios:
            result["audio_pack_files"] += 1
            for k in audios:
                key = k.split(":", 1)[1]
                result["audio_kinds"][key] = result["audio_kinds"].get(key, 0) + 1
            if len(result["audio_samples"]) < 20:
                result["audio_samples"].append({"file": rel, "kinds": [k.split(":", 1)[1] for k in audios]})
        if textures:
            result["texture_pack_files"] += 1
            if len(result["texture_samples"]) < 20:
                result["texture_samples"].append({"file": rel, "kinds": [k.split(":", 1)[1] for k in textures]})
    return result


def validate_project(project_dir: Path) -> dict:
    assets_dir = project_dir / "Assets"
    if not assets_dir.is_dir():
        raise ExportError("AssetRipper 完成后未生成 Assets 目录")

    texture_extensions = {".png", ".jpg", ".jpeg", ".tga", ".bmp", ".gif", ".psd", ".exr", ".hdr", ".dds"}
    audio_extensions = {".wav", ".mp3", ".ogg", ".aiff", ".flac"}
    material_extensions = {".mat"}
    shader_extensions = {".shader", ".shadergraph"}
    script_extensions = {".cs", ".dll"}
    asset_extensions = {".asset"}
    prefab_extensions = {".prefab"}
    meta_extensions = {".meta"}

    prefabs: list[Path] = []
    yaml_prefabs = 0
    counts = {k: 0 for k in ("texture", "material", "shader", "script", "audio", "asset_file", "meta_file")}
    total_files = 0
    for item in assets_dir.rglob("*"):
        if not item.is_file():
            continue
        total_files += 1
        suffix = item.suffix.lower()
        if suffix in prefab_extensions:
            prefabs.append(item)
            try:
                if item.read_bytes().startswith(b"%YAML 1.1"):
                    yaml_prefabs += 1
            except OSError:
                pass
        if suffix in texture_extensions:
            counts["texture"] += 1
        elif suffix in material_extensions:
            counts["material"] += 1
        elif suffix in shader_extensions:
            counts["shader"] += 1
        elif suffix in script_extensions:
            counts["script"] += 1
        elif suffix in audio_extensions:
            counts["audio"] += 1
        elif suffix in asset_extensions:
            counts["asset_file"] += 1
        elif suffix in meta_extensions:
            counts["meta_file"] += 1

    if not prefabs:
        raise ExportError("AssetRipper 完成后未找到任何 .prefab 文件")
    if yaml_prefabs == 0:
        raise ExportError("已找到 .prefab 文件 但均未包含 Unity YAML 头")

    packages_dir = project_dir / "Packages"
    settings_dir = project_dir / "ProjectSettings"
    inventory = {
        "prefab_count": len(prefabs),
        "unity_yaml_prefab_count": yaml_prefabs,
        "texture_count": counts["texture"],
        "material_count": counts["material"],
        "shader_count": counts["shader"],
        "script_count": counts["script"],
        "audio_count": counts["audio"],
        "asset_file_count": counts["asset_file"],
        "meta_file_count": counts["meta_file"],
        "asset_total_file_count": total_files,
        "has_packages_directory": packages_dir.is_dir(),
        "has_project_settings_directory": settings_dir.is_dir(),
        "package_files": list_project_files(packages_dir),
        "project_settings_files": list_project_files(settings_dir),
    }
    # Pack Data：SFS 把零件自己的贴图/音频以 byte[] 塞进 .asset，这里确认它们还在
    try:
        inventory["pack_data"] = scan_pack_data_payloads(assets_dir)
    except Exception:
        inventory["pack_data"] = {}
    return inventory


def write_export_manifest(project_dir: Path, input_path: Path, inventory: dict) -> None:
    """将资源类型统计写入工程根目录，便于确认贴图与配置文件是否导出。"""
    pack = inventory.get("pack_data") or {}
    audio_packs = int(pack.get("audio_pack_files", 0) or 0)
    texture_packs = int(pack.get("texture_pack_files", 0) or 0)
    audio_kinds = pack.get("audio_kinds") or {}
    kinds_text = ", ".join(f"{k}×{v}" for k, v in sorted(audio_kinds.items())) or "无"
    manifest = {
        "source_pack": input_path.name,
        "exporter": "sfs_project_exporter.py",
        "inventory": inventory,
        "notes": [
            "Assets 目录包含实际 Prefab 贴图 材质和其他可恢复资源",
            "请保留 .meta 文件 以维持导出项目内的 GUID 引用",
            "自定义脚本可能仍依赖原游戏程序集 因此不能保证能编译",
            f"音频 Pack Data 已保留 共 {audio_packs} 个 .asset 内含音频字节流（{kinds_text}）"
            " 音频以 byte[] 内嵌在 .asset 里 不会自动变成可播放的 .wav/.ogg 提取后才可试听",
        ],
    }
    (project_dir / "EXPORT_MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    readme = f'''# SFS .pack 导出工程\n\n该目录由 `sfs_project_exporter.py` 从 `{input_path.name}` 导出 `Assets/` 下保存真实 Unity YAML Prefab 及其依赖资源\n\n| 资源类别 | 数量 |\n| --- | ---: |\n| Prefab | {inventory["prefab_count"]} |\n| 已验证 YAML Prefab | {inventory["unity_yaml_prefab_count"]} |\n| 贴图 | {inventory["texture_count"]} |\n| 材质 | {inventory["material_count"]} |\n| Shader | {inventory["shader_count"]} |\n| 脚本/程序集导出 | {inventory["script_count"]} |\n| 音频 | {inventory["audio_count"]} |\n| Unity `.asset` 文件 | {inventory["asset_file_count"]} |\n| `.meta` 文件 | {inventory["meta_file_count"]} |\n| 含音频字节流的 Pack Data `.asset` | {audio_packs} |\n| 含贴图字节流的 Pack Data `.asset` | {texture_packs} |\n\n`Packages/` {"已导出" if inventory["has_packages_directory"] else "未生成"} `ProjectSettings/` {"已导出" if inventory["has_project_settings_directory"] else "未生成"} 完整机器可读清单见 `EXPORT_MANIFEST.json`\n\n音频 Pack Data {kinds_text} SFS 把零件音频以 byte[] 内嵌在 `.asset` 里 文件已完整保留 但需提取字节才能变成可播放音频\n\n请使用 Unity Hub 打开此文件夹 或将整个 `Assets/` 复制至已有项目 不要省略 `.meta` 文件\n'''
    (project_dir / "EXPORT_README.md").write_text(readme, encoding="utf-8")


def validate_output_location(input_path: Path, output_dir: Path, zip_path: Path) -> None:
    if output_dir == input_path or input_path.is_relative_to(output_dir):
        raise ExportError(
            "工程输出目录不能是输入 .pack 所在目录或其上级目录"
            "请选择一个独立子文件夹 例如 Starship V3_UnityProject"
        )
    if zip_path == input_path:
        raise ExportError("输出 ZIP 不能与输入 .pack 使用同一路径")


def numbered_directory(path: Path) -> Path:
    candidate = path
    index = 2
    while candidate.exists() or Path(str(candidate) + ".zip").exists():
        candidate = path.parent / f"{path.name}_{index}"
        index += 1
    return candidate


def numbered_file(path: Path) -> Path:
    candidate = path
    index = 2
    while candidate.exists():
        # 直接用目录名 + 序号 + 原扩展名，避开模组名里含点号导致的 with_suffix 误删
        candidate = path.parent / f"{path.name.rsplit('.', 1)[0]}_{index}{path.suffix}"
        index += 1
    return candidate


def _dot_safe_zip(path: Path) -> Path:
    """返回 path 对应的 .zip 路径；模组名里含点号时 with_suffix 会误删，故此手动生成。"""
    return Path(str(path) + ".zip")


def unity_assets_project_root(path: Path) -> Path | None:
    """路径在 Unity 工程的 Assets 里就返回工程根，否则返回 None。"""
    parts = path.resolve().parts
    for i, part in enumerate(parts):
        if part == "Assets" and i > 0:
            return Path(*parts[:i])
    return None


def safe_zip_path(output_dir: Path, requested_zip: Path | None) -> Path:
    """导出目录在 Assets 内时，默认 ZIP 改放工程外，免得被 Unity 当资源导入。"""
    fallback = _dot_safe_zip(output_dir)
    if requested_zip is not None:
        return requested_zip
    root = unity_assets_project_root(output_dir)
    if root is None:
        return fallback
    out = root.parent / f"{root.name}_导出包" / fallback.name
    log(f"[*] 导出目录在 Unity 工程内 ZIP 改存到工程外 {out}")
    return out


def resolve_output_paths(
    input_path: Path, requested_output: Path, requested_zip: Path | None, overwrite: bool,
) -> tuple[Path, Path, bool]:
    """决定最终输出目录与 ZIP 路径，落实 `--overwrite` 的语义。

    overwrite=False（默认）时沿用编号策略，绝不覆盖既有产物；
    overwrite=True 时才用请求的路径本身，并且**只删我们自己上一轮生成的东西**
    （请求目录 / ZIP），绝不触碰路径外的任何文件。

    返回 (output_dir, zip_path, cleared)。
    """
    requested_zip_path = requested_zip or _dot_safe_zip(requested_output)
    if not overwrite:
        output_dir = numbered_directory(requested_output)
        zip_path = numbered_file(requested_zip) if requested_zip else _dot_safe_zip(output_dir)
        if output_dir != requested_output:
            log(f"[*] 为保护已有文件 工程将导出到新目录 {output_dir}")
        if requested_zip and zip_path != requested_zip:
            log(f"[*] 为保护已有文件 ZIP 将保存为 {zip_path}")
        return output_dir, zip_path, False

    # --overwrite：只删本工具生成且带标记的目录，绝不删用户自有目录
    cleared = False
    if requested_output.exists():
        if not requested_output.is_dir():
            raise ExportError(f"--overwrite 目标不是目录 {requested_output}")
        if any(requested_output.iterdir()):
            marker = requested_output / OUTPUT_MARKER
            if not marker.is_file():
                raise ExportError(
                    f"--overwrite 拒绝删除非本工具生成的目录 {requested_output}"
                    f"（缺少标记 {OUTPUT_MARKER}，请手动清理或换输出目录）")
        log(f"[*] --overwrite 已启用 清理旧输出目录 {requested_output}")
        try:
            shutil.rmtree(requested_output)
        except OSError as exc:
            raise ExportError(f"清理旧输出目录失败 {exc} 请关闭占用进程后重试") from exc
        cleared = True
    if requested_zip_path.is_file():
        try:
            requested_zip_path.unlink()
            log(f"[*] --overwrite 已启用 删除旧 ZIP {requested_zip_path}")
            cleared = True
        except OSError as exc:
            log(f"[!] 旧 ZIP 删除失败 将改用新文件名 {exc}")
    output_dir = requested_output
    zip_path = requested_zip_path
    if output_dir.exists():
        raise ExportError(f"旧输出目录仍存在 无法清理 {output_dir}")
    if zip_path.exists():
        zip_path = numbered_file(zip_path)
        log(f"[!] 旧 ZIP 无法清理 改保存为 {zip_path}")
    return output_dir, zip_path, cleared


def write_output_marker(output_dir: Path, input_path: Path) -> None:
    """写入输出目录标记，供下次 --overwrite 判断是否可以安全清理。"""
    payload = {
        "tool": "SFS-Pack-Tools",
        "purpose": "export-output",
        "source": str(input_path),
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    (output_dir / OUTPUT_MARKER).write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def export_prefabs(args: argparse.Namespace) -> None:
    input_path = Path(args.input).expanduser().resolve()
    if not input_path.is_file():
        raise ExportError(f"输入 .pack 不存在 {input_path}")

    requested_output = Path(args.output_dir).expanduser().resolve()
    requested_zip = Path(args.zip).expanduser().resolve() if args.zip else None
    # 用户没指定 ZIP 时，按导出目录位置决定落点：在 Assets 内就放工程外
    effective_zip = safe_zip_path(requested_output, requested_zip)
    validate_output_location(input_path, requested_output, effective_zip)
    output_dir, zip_path, _cleared = resolve_output_paths(
        input_path, requested_output, effective_zip,
        bool(getattr(args, "overwrite", False)))
    # safe_zip_path 基于请求目录算的，编号后目录变了要跟着重算文件名
    if not args.zip and output_dir != requested_output:
        zip_path = safe_zip_path(output_dir, None)

    executable = resolve_asset_ripper(
        args.asset_ripper,
        auto_download=not args.no_download,
        version=getattr(args, "asset_ripper_version", None),
    )
    log(f"[*] 使用 AssetRipper {executable}")

    with tempfile.TemporaryDirectory(prefix="sfs_prefab_export_") as temporary_directory:
        temporary = Path(temporary_directory)
        source_dir = temporary / "decoded_pack"
        export_root = temporary / "assetripper_export"
        log_path = temporary / "assetripper.log"
        decode_pack_resources(input_path, source_dir, platforms=getattr(args, "platforms", "single"))

        port = unused_local_port()
        base_url = f"http://127.0.0.1:{port}"
        options = probe_cli_options(executable)
        modes = []
        if "--headless" in options:
            modes.append("headless")
        if "--launch-browser" in options:
            modes.append("compat")
        if not modes:
            modes = ["port"]

        log("[*] 正在启动 AssetRipper...")
        process = None
        last_error: Exception | None = None
        try:
            for mode in modes:
                for attempt in (1, 2):
                    port = unused_local_port()
                    base_url = f"http://127.0.0.1:{port}"
                    log_path = temporary / f"assetripper_{mode}_{attempt}.log"
                    process = start_asset_ripper(executable, port, log_path, options, mode)
                    try:
                        wait_for_server(base_url, process, log_path)
                        last_error = None
                        break
                    except (AssetRipperExitError, ExportError) as exc:
                        last_error = exc
                        stop_process(process)
                        process = None
                        retryable = (not isinstance(exc, AssetRipperExitError)
                                     or exc.returncode in ASSET_RIPPER_CRASH_CODES
                                     or has_unsupported_advanced_options(exc.log_path))
                        if not retryable:
                            break
                        log(f"[!] AssetRipper 启动失败（{mode} 参数 第 {attempt} 次）改用重试")
                if process is not None:
                    break
            if process is None:
                raise last_error or ExportError("AssetRipper 无法启动")

            log("[*] 正在加载解码后的 AssetBundle...")
            post_path(base_url, "/LoadFolder", source_dir)
            log("[*] 正在导出 Unity 工程与 Prefab 资源较多时请耐心等待 ...")
            export_root.mkdir(parents=True, exist_ok=True)
            post_path(base_url, "/Export/UnityProject", export_root)
        finally:
            if process is not None:
                stop_process(process)

        project_dir = export_root / "ExportedProject"
        if not project_dir.is_dir():
            log_copy = output_dir.parent / f"{output_dir.name}_assetripper.log"
            texts: list[str] = []
            for path in (stdout_log_path(log_path), log_path):
                try:
                    texts.append(path.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
            log_copy.write_text("\n".join(t for t in texts if t.strip()), encoding="utf-8")
            raise ExportError(f"AssetRipper 未生成 ExportedProject 日志已复制到 {log_copy}")

        inventory = validate_project(project_dir)
        write_export_manifest(project_dir, input_path, inventory)
        shutil.copytree(project_dir, output_dir)
        write_output_marker(output_dir, input_path)
        # 确认 .asset（Pack Data 音频就在这些文件里）拷贝后一个不少
        src_assets = count_files(project_dir / "Assets", {".asset"})
        dst_assets = count_files(output_dir / "Assets", {".asset"})
        pack = inventory.get("pack_data") or {}
        audio_packs = int(pack.get("audio_pack_files", 0) or 0)
        if dst_assets < src_assets:
            log(f"[!] .asset 数量不一致 源 {src_assets} 目标 {dst_assets} 请检查磁盘空间或权限")
        else:
            log(f"[+] .asset 已保留 {dst_assets} 个 其中含音频字节流的 Pack Data {audio_packs} 个")
        log(
            f"[+] 已导出 {inventory['prefab_count']} 个 Prefab YAML {inventory['unity_yaml_prefab_count']}"
            f"贴图 {inventory['texture_count']} 材质 {inventory['material_count']}"
            f".meta {inventory['meta_file_count']}"
        )
        log(
            f"[+] 工程文件 Packages={'是' if inventory['has_packages_directory'] else '否'}"
            f"ProjectSettings={'是' if inventory['has_project_settings_directory'] else '否'}"
        )

    if not args.no_zip:
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        _base = str(zip_path)
        if _base.lower().endswith(".zip"):
            _base = _base[:-4]  # make_archive 会自动补 .zip，这里去掉避免 .zip.zip
        shutil.make_archive(_base, "zip", output_dir.parent, output_dir.name)
        log(f"[+] 已生成 ZIP {zip_path}")
    log(f"[✔] 完成 Unity 工程目录 {output_dir}")
    return output_dir


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="从 SFS .pack 一键导出真实 Unity Prefab 调用官方 AssetRipper",
        formatter_class=argparse.RawTextHelpFormatter,
        epilog=(
            "批量导出（与 GUI 的批量能力对齐）：\n"
            "  python sfs_project_exporter.py -i a.pack\n"
            "  python sfs_project_exporter.py -i a.pack b.pack c.pack -o out\n"
            "\n"
            "其它子命令：\n"
            "  --preview  <合并包目录> <Toolkit>   只比较不写入\n"
            "  --backups  <Toolkit>               列出现有备份\n"
            "  --restore  <Toolkit> <时间戳>       回滚（默认预演，加 --apply 才写）\n"
        ),
    )
    parser.add_argument(
        "-i", "--input", required=False, nargs="+", default=[],
        help="原始 .pack 文件路径（可给多个，逐个导出）",
    )
    parser.add_argument(
        "-o", "--output-dir", default="SFS_Prefab_Export",
        help="导出的 Unity 工程目录 默认 SFS_Prefab_Export",
    )
    parser.add_argument("--zip", help="输出 ZIP 文件路径 默认与 --output-dir 同名")
    parser.add_argument("--asset-ripper", help="AssetRipper.GUI.Free 或 .exe 可执行文件路径")
    parser.add_argument(
        "--asset-ripper-version", metavar="VER",
        help="改用指定版本的 AssetRipper（如 1.1.4 / 1.0.1）。\n"
             "内置版反编译效果不好时用它换版本；会跳过内置版、优先用已下载缓存",
    )
    parser.add_argument("--no-download", action="store_true", help="未找到 AssetRipper 时不自动从官方发布页下载")
    parser.add_argument("--no-zip", action="store_true", help="仅导出目录 不额外生成 ZIP")
    parser.add_argument(
        "--overwrite", action="store_true",
        help="允许覆盖已有输出目录和 ZIP（只清理本工具生成的那一份，不动其它文件）",
    )
    parser.add_argument(
        "--platforms", choices=["single", "all"], default="single",
        help="解码平台 single=仅首选平台(Windows优先 默认 防止4平台部件重复) all=全部平台",
    )
    parser.add_argument(
        "--batch", action="store_true",
        help="批量模式：多个 -i 逐个导出 单项失败不中断 结束时汇总",
    )
    parser.add_argument(
        "--stop-on-error", action="store_true",
        help="批量模式遇错立即停止（默认继续跑完剩余的）",
    )
    # ---- 与 GUI 对齐的辅助子命令 ----
    parser.add_argument("--preview", nargs=2, metavar=("PACKAGE_DIR", "TOOLKIT_ROOT"),
                        help="合并前预览：比较合并包与 Toolkit 现状，不写任何文件")
    parser.add_argument("--backups", metavar="TOOLKIT_ROOT", help="列出该 Toolkit 下的全部备份")
    parser.add_argument("--restore", nargs=2, metavar=("TOOLKIT_ROOT", "TIMESTAMP"),
                        help="回滚到指定备份（默认只预演）")
    parser.add_argument("--apply", action="store_true", help="配合 --restore：真正写入")
    parser.add_argument("--probe", metavar="TOOLKIT_ROOT", help="探测 Toolkit 的 Unity/Toolkit 版本与脚本指纹")
    return parser


def _cmd_preview(package_dir: str, toolkit_root: str) -> int:
    import sfs_pack_toolbox as toolbox
    result = toolbox.preview_merge(package_dir, toolkit_root)
    for line in toolbox.format_preview(result):
        print(line)
    return 0 if result.get("ok") else 1


def _cmd_backups(toolkit_root: str) -> int:
    import sfs_pack_toolbox as toolbox
    backups = toolbox.list_backups(toolkit_root)
    if not backups:
        print("没有找到任何备份（_PackToolBackup 为空）")
        return 0
    print(f"共 {len(backups)} 条备份（新的在前）：")
    for b in backups:
        print(f"  {b.display}")
    return 0


def _cmd_restore(toolkit_root: str, timestamp: str, apply: bool) -> int:
    import sfs_pack_toolbox as toolbox
    result = toolbox.restore_backup(
        toolkit_root, timestamp, dry_run=not apply, safety_backup=True,
        log=lambda m: print(m),
    )
    if not result.get("ok"):
        print(f"❌ {result.get('error', '回滚失败')}", file=sys.stderr)
        return 1
    if not apply:
        print(f"预演完成：将还原 {result.get('would_restore', 0)} 个文件。"
              f"确认无误后加 --apply 真正写入。")
    else:
        print(f"已还原 {result.get('restored', 0)} 个文件，跳过 {result.get('skipped', 0)} 个。")
        if result.get("pre_backup"):
            print(f"回滚前的现状已备份到 {result['pre_backup']}")
    return 0


def _cmd_probe(toolkit_root: str) -> int:
    import sfs_pack_toolbox as toolbox
    info = toolbox.probe_toolkit_version(toolkit_root)
    if not info.get("ok"):
        print(f"❌ {info.get('error', '探测失败')}", file=sys.stderr)
        return 1
    print(f"Unity 版本   : {info['unity_version'] or '未知'}")
    print(f"Toolkit 版本 : {info['toolkit_version'] or '未知'}")
    print(f"脚本文件数   : {info['script_files']}")
    print(f"指纹         : {info['fingerprint'] or '未知'}")
    return 0


def _run_batch(args) -> int:
    """批量导出多个 .pack；单项失败不中断。"""
    import sfs_pack_toolbox as toolbox
    inputs = [Path(p).expanduser().resolve() for p in args.input]
    out_root = Path(args.output_dir).expanduser().resolve()
    plan = toolbox.BatchPlan(inputs, out_root, log=lambda m: print(m))

    def executor(item, log):
        sub = argparse.Namespace(
            input=str(item.pack),
            output_dir=str(item.output),
            zip=None,
            asset_ripper=args.asset_ripper,
            asset_ripper_version=getattr(args, "asset_ripper_version", None),
            no_download=args.no_download,
            no_zip=args.no_zip,
            overwrite=args.overwrite,
            platforms=args.platforms,
        )
        try:
            export_prefabs(sub)
            return True
        except ExportError as exc:
            item.message = str(exc)
            return False

    summary = plan.run(executor, stop_on_error=args.stop_on_error)
    print("")
    for line in plan.summary_lines():
        print(line)
    print(f"\n批量结果：成功 {summary['ok']} · 失败 {summary['failed']} · 跳过 {summary['skipped']}")
    return 0 if summary["failed"] == 0 else 1


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    # 辅助子命令优先（都不需要 -i）
    if args.preview:
        return _cmd_preview(*args.preview)
    if args.backups:
        return _cmd_backups(args.backups)
    if args.restore:
        return _cmd_restore(args.restore[0], args.restore[1], args.apply)
    if args.probe:
        return _cmd_probe(args.probe)

    if not args.input:
        parser.error("需要 -i/--input 指定至少一个 .pack（或用 --preview/--backups/--restore/--probe）")

    try:
        if args.batch or len(args.input) > 1:
            return _run_batch(args)
        export_prefabs(args)
        return 0
    except ExportError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n❌ 已取消", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
