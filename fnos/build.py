#!/usr/bin/env python3
"""构建飞牛 fnOS 原生安装包（.fpk），支持 x86 / arm 平台。

与 fnos/build.sh 等价的跨平台实现：在 Windows 上使用官方 fnpack.exe 打包，
并修正 Windows 文件系统丢失的 Unix 执行权限（cmd 生命周期脚本、内置 Python
与 7zz），同时重新计算 manifest 的 app.tgz 校验和。

用法：
    python fnos/build.py
    PLATFORM=arm python fnos/build.py

环境变量：
    PLATFORM=x86|arm                目标平台（默认 x86；兼容 x86_64/amd64、arm64/aarch64）
    FNPACK=/path/to/fnpack          指定 fnpack（默认在 PATH、~/.cache/bin、~/tools 下查找）
    RUNTIME_SRC=/path/to/runtime    指定对应架构的 Python 3.12 运行时目录
    SEVENZIP_BIN=/path/to/7zz       指定对应架构的静态 7zz
"""
from __future__ import annotations

import hashlib
import io
import os
import platform as host_platform
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "fnos" / "package"
DIST = ROOT / "dist"
EXEC_INNER = {"runtime/bin/python3.12", "subhunter/subhunter/tools/7zz"}
CACHE_SUFFIXES = (".pyc", ".pyo")
RUNTIME_SLIM = [
    "lib/python3.12/site-packages",
    "lib/python3.12/ensurepip",
    "lib/python3.12/idlelib",
    "lib/python3.12/tkinter",
    "lib/python3.12/turtledemo",
    "lib/python3.12/turtle.py",
    "lib/python3.12/lib2to3",
    "lib/python3.12/pydoc_data",
    "lib/python3.12/venv",
    "lib/tcl8",
    "lib/tcl8.6",
    "lib/tk8.6",
    "lib/Tix8.4.3",
    "lib/itcl4.2.4",
    "lib/thread2.8.9",
    "lib/pkgconfig",
]


def fail(message: str) -> "NoReturn":
    print(f"错误：{message}", file=sys.stderr)
    raise SystemExit(1)


def read_elf_machine(path: Path) -> str | None:
    try:
        with path.open("rb") as fh:
            head = fh.read(20)
    except OSError:
        return None
    if len(head) < 20 or head[:4] != b"\x7fELF":
        return None
    return f"{head[18]:02x}{head[19]:02x}"


def elf_has_interp(path: Path) -> bool:
    """判定 ELF 是否带 PT_INTERP（动态链接的可执行文件会带，静态 7zzs 不带）。"""
    try:
        data = path.read_bytes()
        if len(data) < 64 or data[:4] != b"\x7fELF":
            return True
        phoff = struct.unpack_from("<Q", data, 0x20)[0]
        phentsize = struct.unpack_from("<H", data, 0x36)[0]
        phnum = struct.unpack_from("<H", data, 0x38)[0]
        for idx in range(phnum):
            off = phoff + idx * phentsize
            p_type = struct.unpack_from("<I", data, off)[0]
            if p_type == 3:  # PT_INTERP
                return True
        return False
    except (OSError, struct.error):
        return True


def find_fnpack() -> Path:
    candidates: list[Path] = []
    env = os.environ.get("FNPACK")
    if env:
        candidates.append(Path(env))
    for name in ("fnpack", "fnpack.exe", "fnpack133", "fnpack123"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    home = Path.home()
    candidates.extend([
        home / ".cache/bin/fnpack133",
        home / ".cache/fn-fpk-builder-skill/fnpack/1.2.3/linux-amd64/fnpack",
        home / "tools/fnpack-bin/fnpack.exe",
    ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    fail("找不到 fnpack，可用 FNPACK=/path/to/fnpack 指定。")
    raise AssertionError


def copy_filtered(src: Path, dst: Path, skip=None) -> None:
    for path in sorted(src.rglob("*")):
        rel = path.relative_to(src)
        if "__pycache__" in rel.parts or path.suffix in CACHE_SUFFIXES:
            continue
        if skip and skip(rel, path):
            continue
        target = dst / rel
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


def stage_runtime(runtime_src: Path, dest: Path) -> None:
    src_bin = runtime_src / "bin" / "python3.12"
    (dest / "bin").mkdir(parents=True, exist_ok=True)
    (dest / "lib").mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_bin, dest / "bin" / "python3.12")
    needs_libpython = b"libpython3.12.so" in src_bin.read_bytes()
    src_lib = runtime_src / "lib"
    for path in sorted(src_lib.rglob("*")):
        rel = path.relative_to(src_lib)
        if "__pycache__" in rel.parts or path.suffix in CACHE_SUFFIXES:
            continue
        if path.is_symlink():
            continue
        target = dest / "lib" / rel
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if not path.is_file():
            continue
        name = path.name
        if name.startswith(("libpython3.12.so", "libpython3.so")) and not needs_libpython:
            continue
        if name.startswith(("libtcl", "libtk")):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    if needs_libpython:
        real = dest / "lib" / "libpython3.12.so.1.0"
        if not real.is_file():
            fail(f"运行时依赖 libpython，但缺少 {real}。")
        for alias in ("libpython3.12.so", "libpython3.so"):
            link = dest / "lib" / alias
            if not link.exists():
                shutil.copy2(real, link)
    for rel in RUNTIME_SLIM:
        target = dest / rel
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        elif target.exists():
            target.unlink()
    lib_dir = dest / "lib"
    for pattern in ("tcl*", "tk*", "Tix*", "itcl*", "thread*", "tdbc*"):
        for target in lib_dir.glob(pattern):
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink()
    for config_dir in (dest / "lib/python3.12").glob("config-3.12-*"):
        shutil.rmtree(config_dir, ignore_errors=True)
    for tk_ext in (dest / "lib/python3.12/lib-dynload").glob("_tkinter*"):
        tk_ext.unlink()


def rebuild_inner(payload: bytes) -> bytes:
    entries: list[tuple[str, bytes | None, int, float]] = []
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as inner:
        for member in inner.getmembers():
            if member.isdir():
                entries.append((member.name, None, 0o755, member.mtime))
            elif member.isfile():
                data = inner.extractfile(member).read()
                mode = 0o755 if member.name in EXEC_INNER else 0o644
                entries.append((member.name, data, mode, member.mtime))
            else:
                fail(f"app.tgz 中出现不支持的条目类型：{member.name}")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as out:
        for name, data, mode, mtime in entries:
            info = tarfile.TarInfo(name)
            info.mtime = int(mtime)
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mode = mode
            if data is None:
                info.type = tarfile.DIRTYPE
                info.size = 0
                out.addfile(info)
            else:
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def normalize_fpk(path: Path, work: Path) -> Path:
    """修正 Windows 版 fnpack 写入的 0666/0777 权限并更新 manifest checksum。"""
    with tarfile.open(path, "r:gz") as outer:
        members = []
        for member in outer.getmembers():
            data = outer.extractfile(member).read() if member.isfile() else b""
            members.append((member.name, member, data))
    names = [name for name, _, _ in members]
    if "app.tgz" not in names or "manifest" not in names:
        fail("fnpack 生成的安装包缺少 app.tgz 或 manifest。")
    new_app = rebuild_inner(next(data for name, _, data in members if name == "app.tgz"))
    checksum = hashlib.md5(new_app).hexdigest()
    manifest_text = next(data for name, _, data in members if name == "manifest").decode("utf-8")
    manifest_text = manifest_text.replace("\r\n", "\n").replace("\r", "\n")
    manifest_text = re.sub(
        r"(?m)^[ \t]*checksum[ \t]*=.*$", f"checksum                   = {checksum}", manifest_text
    )
    if not manifest_text.endswith("\n"):
        manifest_text += "\n"
    output = work / "normalized.fpk"
    with tarfile.open(output, "w:gz") as out:
        for name, member, data in members:
            info = tarfile.TarInfo(name)
            info.mtime = int(member.mtime)
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            if member.isdir():
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                info.size = 0
                out.addfile(info)
            elif member.isfile():
                if name == "app.tgz":
                    data = new_app
                elif name == "manifest":
                    data = manifest_text.encode("utf-8")
                info.mode = 0o755 if name.startswith(("cmd/", "wizard/")) else 0o644
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
            else:
                fail(f"安装包中出现不支持的条目类型：{name}")
    return output


def main() -> None:
    raw_platform = os.environ.get("PLATFORM") or os.environ.get("TARGET_PLATFORM") or "x86"
    if raw_platform in ("x86", "x64", "x86_64", "amd64"):
        platform, arch_label, expect_machine = "x86", "x86_64", "3e00"
    elif raw_platform in ("arm", "arm64", "aarch64"):
        platform, arch_label, expect_machine = "arm", "arm64", "b700"
    else:
        fail(f"不支持的目标平台：{raw_platform}（可用 PLATFORM=x86 或 PLATFORM=arm）。")

    fnpack = find_fnpack()

    runtime_env = os.environ.get("RUNTIME_SRC")
    if runtime_env:
        runtime_src = Path(runtime_env)
    elif platform == "arm":
        runtime_src = next(
            (p for p in (ROOT / "fnos/runtime-arm64", ROOT / "fnos/runtime-arm", ROOT / "fnos/runtime") if p.is_dir()),
            ROOT / "fnos/runtime-arm64",
        )
    else:
        runtime_src = ROOT / "fnos/runtime"
    if not (runtime_src / "bin/python3.12").is_file() or not (runtime_src / "lib/python3.12").is_dir():
        fail(f"找不到适用于 {arch_label} 的内置 Python 3.12 运行时：{runtime_src}，可用 RUNTIME_SRC= 指定。")
    machine = read_elf_machine(runtime_src / "bin/python3.12")
    if machine != expect_machine:
        fail(f"Python 运行时架构与目标平台不匹配：{runtime_src}（ELF machine={machine or '非 ELF'}，期望 {expect_machine} / {arch_label}）。")

    sevenzip_env = os.environ.get("SEVENZIP_BIN")
    if sevenzip_env:
        sevenzip = Path(sevenzip_env)
    else:
        tools = ROOT / "app/subhunter/tools"
        candidates = (
            [tools / "7zz-arm64", tools / "7zz-arm", tools / "7zz"]
            if platform == "arm"
            else [tools / "7zz", tools / "7zz-x86_64", tools / "7zz-x64"]
        )
        sevenzip = next((p for p in candidates if p.is_file() and read_elf_machine(p) == expect_machine), candidates[0])
    if not sevenzip.is_file():
        fail(f"找不到 7zz 解压工具：{sevenzip}。请先执行 scripts/fetch-7zz.sh（arm 平台加 --arch arm64 --output app/subhunter/tools/7zz-arm64）。")
    if read_elf_machine(sevenzip) != expect_machine:
        fail(f"7zz 架构与目标平台不匹配：{sevenzip}（期望 {expect_machine} / {arch_label}）。")
    if elf_has_interp(sevenzip):
        fail(f"7zz 解压工具必须是静态链接版本（不能依赖动态库）：{sevenzip}。")

    manifest_src = (PKG / "manifest").read_text(encoding="utf-8")
    version_match = re.search(r"(?m)^[ \t]*version[ \t]*=[ \t]*(\S+)", manifest_src)
    if not version_match:
        fail(f"无法从 {PKG / 'manifest'} 读取 version。")
    version = version_match.group(1)

    build_root = ROOT / "fnos" / "build"
    build_root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"{arch_label}.", dir=build_root))
    try:
        stage = work / "SubHunter"
        for rel in (
            "config",
            "cmd",
            "app/ui/images",
            "app/subhunter/subhunter/tools",
            "app/subhunter/web",
            "app/runtime/bin",
            "app/runtime/lib",
        ):
            (stage / rel).mkdir(parents=True, exist_ok=True)

        # 1. 元数据、权限、生命周期脚本、UI 配置、图标、许可证与向导
        manifest = manifest_src.replace("\r\n", "\n").replace("\r", "\n")
        manifest = re.sub(r"(?m)^[ \t]*platform[ \t]*=.*$", f"platform                   = {platform}", manifest)
        if not manifest.endswith("\n"):
            manifest += "\n"
        (stage / "manifest").write_text(manifest, encoding="utf-8", newline="\n")
        shutil.copy2(PKG / "config/privilege", stage / "config/privilege")
        shutil.copy2(PKG / "config/resource", stage / "config/resource")
        for item in (PKG / "cmd").iterdir():
            if item.is_file():
                shutil.copy2(item, stage / "cmd" / item.name)
        shutil.copy2(PKG / "ICON.PNG", stage / "ICON.PNG")
        shutil.copy2(PKG / "ICON_256.PNG", stage / "ICON_256.PNG")
        if (ROOT / "LICENSE").is_file():
            shutil.copy2(ROOT / "LICENSE", stage / "LICENSE")
        copy_filtered(PKG / "app/ui", stage / "app/ui")
        copy_filtered(ROOT / "fnos/wizard", stage / "wizard")

        # 2. 应用源码、前端静态资源与目标架构 7zz
        def skip_tools(rel: Path, path: Path) -> bool:
            if rel.parts and rel.parts[0] == "tools":
                name = path.name
                return name in ("7z", "7zz", "unrar") or name.startswith("7zz-")
            return False

        copy_filtered(ROOT / "app/subhunter", stage / "app/subhunter/subhunter", skip=skip_tools)
        copy_filtered(ROOT / "app/web", stage / "app/subhunter/web")
        shutil.copy2(sevenzip, stage / "app/subhunter/subhunter/tools/7zz")

        # 3. 内置 Python 3.12 运行时与精简
        stage_runtime(runtime_src, stage / "app/runtime")

        if sys.platform.startswith("linux"):
            host_machine = host_platform.machine().lower()
            same_arch = (platform == "x86" and host_machine in ("x86_64", "amd64")) or (
                platform == "arm" and host_machine in ("aarch64", "arm64")
            )
            if same_arch:
                env = dict(os.environ, PYTHONPATH=str(stage / "app/subhunter"))
                probe = subprocess.run(
                    [str(stage / "app/runtime/bin/python3.12"), "-B", "-s", "-c", "import sqlite3, ssl, subhunter.server, subhunter.watcher"],
                    env=env, capture_output=True, text=True,
                )
                if probe.returncode != 0:
                    fail(f"内置运行时自检失败：{probe.stderr.strip()}")
                subprocess.run([str(stage / "app/subhunter/subhunter/tools/7zz"), "i"], capture_output=True, check=True)

        # 4. 调用官方 fnpack 打包并规范化权限与校验和
        result = subprocess.run(
            [str(fnpack), "build", "--directory", str(stage), "--nosign"],
            cwd=str(work), capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if result.returncode != 0:
            print(result.stdout)
            print(result.stderr, file=sys.stderr)
            fail("fnpack 打包失败。")
        built = work / "SubHunter.fpk"
        if not built.is_file():
            fail("fnpack 未生成 .fpk 安装包。")
        final_fpk = normalize_fpk(built, work)
        DIST.mkdir(parents=True, exist_ok=True)
        target = DIST / f"SubHunter-{version}-fnos-{arch_label}.fpk"
        shutil.copy2(final_fpk, target)
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        print(f"已生成（platform={platform} / {arch_label}）：{target}")
        print(f"大小：{target.stat().st_size} 字节")
        print(f"SHA-256：{digest}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
