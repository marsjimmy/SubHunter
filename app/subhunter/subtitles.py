"""字幕文件处理：压缩包解包、编码识别/转 UTF-8、合法性校验、压缩包内选片。"""
from __future__ import annotations

import gzip
import io
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass
from typing import Any

from .parser import SUBTITLE_EXTS
from .util import normalize_lang

TEXT_FORMATS = {"srt", "ass", "ssa", "vtt", "smi", "sbv", "lrc"}
BINARY_FORMATS = {"sup", "sub", "idx", "sst"}
ALL_FORMATS = TEXT_FORMATS | BINARY_FORMATS
FMT_EXT = {"smi": "smi", "sub": "sub", "idx": "idx", "sup": "sup", "ssa": "ass", "vtt": "vtt", "srt": "srt", "ass": "ass"}


@dataclass
class SubtitleFile:
    name: str
    data: bytes
    fmt: str = ""
    # 压缩包内的相对路径（含嵌套压缩包名），用于从整季合集里识别季集/语言，name 仍保留文件名
    rel_path: str = ""


class SubtitleError(Exception):
    pass


MAX_SUB_FILE_SIZE = 40 * 1024 * 1024
MAX_NESTED_ARCHIVE_SIZE = 120 * 1024 * 1024
MAX_ARCHIVE_DEPTH = 3
MAX_ARCHIVE_ENTRIES = 3000


class _ArchiveContext:
    def __init__(self) -> None:
        self.entries = 0
        self.errors: list[str] = []

    def take_entry(self) -> bool:
        self.entries += 1
        return self.entries <= MAX_ARCHIVE_ENTRIES


def _fmt_from_name(name: str) -> str:
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    if ext == "sami":
        return "smi"
    if ext in ("srt", "ass", "ssa", "vtt", "smi", "sup", "sub", "idx", "sbv", "lrc", "sst"):
        return "ass" if ext == "ssa" else ext
    return ext


def detect_format(data: bytes, name: str = "") -> str:
    fmt = _fmt_from_name(name)
    if fmt in ALL_FORMATS:
        return fmt
    head = data[:2048]
    if b"WEBVTT" in head:
        return "vtt"
    if b"[Script Info]" in head or b"[Events]" in head or b"Dialogue:" in head:
        return "ass"
    if b"-->" in data[:20000]:
        return "srt"
    return fmt or "srt"


def _fix_zip_name(info: zipfile.ZipInfo) -> str:
    name = info.filename
    # 未设置 UTF-8 标志的 ZIP：zipfile 用 cp437 解码，中文文件名常见为 GBK 原始字节
    if not (info.flag_bits & 0x800):
        try:
            raw = name.encode("cp437")
            for enc in ("utf-8", "gb18030", "big5"):
                try:
                    fixed = raw.decode(enc)
                    if fixed and fixed != name:
                        return fixed
                except UnicodeDecodeError:
                    continue
        except UnicodeEncodeError:
            pass
    return name


def _is_subtitle_member(name: str) -> bool:
    low = name.lower().replace("\\", "/")
    base = os.path.basename(low)
    if not base or base.startswith(".") or "__macosx" in low:
        return False
    if re.search(r"(sample|preview|readme|说明|url|广告)", base):
        return False
    if low.endswith((".srt.gz", ".ass.gz", ".ssa.gz", ".vtt.gz", ".smi.gz")):
        return True
    return any(low.endswith(ext) for ext in SUBTITLE_EXTS if ext != ".txt")


def _has_archive_ext(name: str) -> bool:
    low = (name or "").lower().replace("\\", "/")
    return low.endswith((".zip", ".rar", ".7z", ".tar", ".tgz", ".gz", ".tar.gz", ".tbz2", ".txz"))


def _archive_kind(data: bytes, name: str = "") -> str:
    if not data:
        return ""
    if data[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return "zip"
    if data[:4] == b"Rar!":
        return "rar"
    if data[:6] == b"7z\xbc\xaf\x27\x1c":
        return "7z"
    if data[:2] == b"\x1f\x8b":
        return "gzip"
    if len(data) > 265 and data[257:262] == b"ustar":
        return "tar"
    return ""


def _join_rel(prefix: str, name: str) -> str:
    p = (prefix or "").replace("\\", "/").strip("/")
    n = (name or "").replace("\\", "/").strip("/")
    if not p:
        return n
    if not n:
        return p
    return p + "/" + n


def _archive_stem(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/"))
    low = base.lower()
    for suf in (".tar.gz", ".tar.bz2", ".tar.xz", ".zip", ".rar", ".7z", ".tar", ".tgz", ".gz", ".tbz2", ".txz"):
        if low.endswith(suf):
            return base[: -len(suf)]
    return base


def _skip_archive_path(name: str) -> bool:
    low = (name or "").lower().replace("\\", "/")
    if not low or "__macosx" in low:
        return True
    parts = [x for x in low.split("/") if x]
    return any(x.startswith(".") for x in parts)


def _files_from_zip(data: bytes, ctx: _ArchiveContext, depth: int, prefix: str) -> list[SubtitleFile]:
    out: list[SubtitleFile] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as exc:
        raise SubtitleError(f"压缩包损坏，无法解压：{exc}") from exc
    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = _fix_zip_name(info).replace("\\", "/")
            if _skip_archive_path(name):
                continue
            is_arch_name = _has_archive_ext(name)
            if not is_arch_name and not _is_subtitle_member(name):
                continue
            limit = MAX_NESTED_ARCHIVE_SIZE if is_arch_name else MAX_SUB_FILE_SIZE
            if info.file_size > limit:
                if is_arch_name:
                    ctx.errors.append(f"{os.path.basename(name)} 过大（>{limit // 1024 // 1024}MB），已跳过")
                continue
            if not ctx.take_entry():
                ctx.errors.append("压缩包内文件数量过多，已停止解压")
                break
            try:
                content = zf.read(info)
            except Exception as exc:
                ctx.errors.append(f"{os.path.basename(name)} 读取失败：{exc}")
                continue
            kind = _archive_kind(content, name)
            if kind:
                if depth >= MAX_ARCHIVE_DEPTH:
                    ctx.errors.append(f"嵌套压缩包层级过深（>{MAX_ARCHIVE_DEPTH} 层），已跳过：{name}")
                    continue
                child_prefix = prefix if kind == "gzip" else _join_rel(prefix, _archive_stem(name))
                try:
                    out.extend(_extract_recursive(name, content, depth=depth + 1, prefix=child_prefix, ctx=ctx))
                except SubtitleError as exc:
                    ctx.errors.append(f"{os.path.basename(name)}：{exc}")
                continue
            if _is_subtitle_member(name):
                fmt = _fmt_from_name(name) or detect_format(content, name)
                out.append(SubtitleFile(
                    name=os.path.basename(name), data=content, fmt=fmt,
                    rel_path=_join_rel(prefix, name),
                ))
    return out


def _files_from_tar(data: bytes, ctx: _ArchiveContext, depth: int, prefix: str) -> list[SubtitleFile]:
    out: list[SubtitleFile] = []
    try:
        with tarfile.open(fileobj=io.BytesIO(data)) as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                name = member.name.replace("\\", "/")
                if _skip_archive_path(name):
                    continue
                is_arch_name = _has_archive_ext(name)
                if not is_arch_name and not _is_subtitle_member(name):
                    continue
                limit = MAX_NESTED_ARCHIVE_SIZE if is_arch_name else MAX_SUB_FILE_SIZE
                if member.size > limit:
                    continue
                if not ctx.take_entry():
                    ctx.errors.append("压缩包内文件数量过多，已停止解压")
                    break
                fh = tf.extractfile(member)
                if not fh:
                    continue
                try:
                    content = fh.read()
                except Exception as exc:
                    ctx.errors.append(f"{os.path.basename(name)} 读取失败：{exc}")
                    continue
                kind = _archive_kind(content, name)
                if kind:
                    if depth >= MAX_ARCHIVE_DEPTH:
                        ctx.errors.append(f"嵌套压缩包层级过深（>{MAX_ARCHIVE_DEPTH} 层），已跳过：{name}")
                        continue
                    child_prefix = prefix if kind == "gzip" else _join_rel(prefix, _archive_stem(name))
                    try:
                        out.extend(_extract_recursive(name, content, depth=depth + 1, prefix=child_prefix, ctx=ctx))
                    except SubtitleError as exc:
                        ctx.errors.append(f"{os.path.basename(name)}：{exc}")
                    continue
                if _is_subtitle_member(name):
                    out.append(SubtitleFile(
                        name=os.path.basename(name), data=content,
                        fmt=_fmt_from_name(name) or detect_format(content, name),
                        rel_path=_join_rel(prefix, name),
                    ))
            return out
    except tarfile.TarError as exc:
        raise SubtitleError(f"tar 压缩包损坏，无法解压：{exc}") from exc


def _files_from_gzip(filename: str, data: bytes, ctx: _ArchiveContext, depth: int, prefix: str) -> list[SubtitleFile]:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
            raw = gz.read(MAX_NESTED_ARCHIVE_SIZE + 1)
    except OSError as exc:
        raise SubtitleError(f"gzip 解压失败：{exc}") from exc
    if len(raw) > MAX_NESTED_ARCHIVE_SIZE:
        raise SubtitleError(f"gzip 解压后超过 {MAX_NESTED_ARCHIVE_SIZE // 1024 // 1024}MB，已拒绝")
    inner = filename[:-3] if filename.lower().endswith(".gz") else filename
    kind = _archive_kind(raw, inner)
    if kind:
        if depth >= MAX_ARCHIVE_DEPTH:
            ctx.errors.append("嵌套压缩包层级过深，已跳过 gzip 内容")
            return []
        return _extract_recursive(inner, raw, depth=depth + 1, prefix=prefix, ctx=ctx)
    fmt = _fmt_from_name(inner) or detect_format(raw, inner)
    base = os.path.basename(inner) or f"subtitle.{fmt}"
    return [SubtitleFile(name=base, data=raw, fmt=fmt, rel_path=_join_rel(prefix, base))]


# ELF e_machine（机器架构）取值
_ELF_MACHINES = {
    "x86_64": 62, "amd64": 62,
    "aarch64": 183, "arm64": 183,
    "armv8l": 40, "armv7l": 40, "armv7": 40, "arm": 40,
    "i386": 3, "i686": 3, "x86": 3,
    "riscv64": 243,
    "loongarch64": 258,
}


def _elf_machine(path: str) -> int | None:
    """读取 ELF 可执行文件的 e_machine；非 ELF 或读取失败返回 None（交给系统按脚本/文件本身处理）。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(20)
    except OSError:
        return None
    if len(head) < 20 or head[:4] != b"\x7fELF":
        return None
    order = {1: "little", 2: "big"}.get(head[5])
    if not order:
        return -1
    return int.from_bytes(head[18:20], order)


def _host_elf_machine() -> int | None:
    return _ELF_MACHINES.get(platform.machine().lower())


def _binary_runs_on_host(path: str) -> bool:
    """判断内置/系统二进制是否适用于当前 CPU 架构（例如 ARM 版应用里不能使用 x86_64 的 7zz）。"""
    machine = _elf_machine(path)
    if machine is None:
        return True
    if machine < 0:
        return False
    host_machine = _host_elf_machine()
    return host_machine is None or machine == host_machine


def _find_extract_tool() -> tuple[str, str] | None:
    # 优先使用随应用打包的 7zz（飞牛原生包内置，支持 ZIP / RAR / 7Z / tar 等）
    # 只选用与当前系统架构匹配的二进制（x86_64 / aarch64 等），避免装错架构时直接 Exec format error
    here = os.path.dirname(os.path.abspath(__file__))
    bundled = [
        os.path.join(here, "tools", "7zz"),
        os.path.join(here, "tools", "7z"),
        os.path.join(here, "tools", "unrar"),
    ]
    env_tool = (os.environ.get("SUBHUNTER_7Z") or "").strip()
    if env_tool and os.path.isfile(env_tool) and os.access(env_tool, os.X_OK) and _binary_runs_on_host(env_tool):
        return (os.path.basename(env_tool), env_tool)
    for path in bundled:
        if os.path.isfile(path) and os.access(path, os.X_OK) and _binary_runs_on_host(path):
            return (os.path.basename(path), path)
    for cand in ("7zz", "7z", "7za", "unar", "unrar", "unrar-free", "bsdtar"):
        path = shutil.which(cand)
        if path and _binary_runs_on_host(path):
            return (cand, path)
    return None


def _files_from_archive_with_tool(
    data: bytes, filename: str, ctx: _ArchiveContext, depth: int, prefix: str
) -> list[SubtitleFile]:
    tool = _find_extract_tool()
    if not tool:
        raise SubtitleError(f"缺少适用于当前系统架构（{platform.machine() or '未知'}）的解压工具，无法打开 RAR 或 7Z 文件")
    suffix = os.path.splitext(filename)[1] or ".rar"
    if suffix.lower() not in (".zip", ".rar", ".7z", ".tar", ".gz"):
        suffix = ".rar"
    tmpdir = tempfile.mkdtemp(prefix="subhunter_")
    try:
        archive = os.path.join(tmpdir, "archive" + suffix)
        with open(archive, "wb") as fh:
            fh.write(data)
        outdir = os.path.join(tmpdir, "out")
        os.makedirs(outdir, exist_ok=True)
        name, path = tool
        low = name.lower()
        if low.startswith("7z"):
            cmd = [path, "x", "-y", f"-o{outdir}", archive]
        elif low == "unar":
            cmd = [path, "-q", "-o", outdir, archive]
        elif low.startswith("unrar"):
            cmd = [path, "x", "-y", archive, outdir + os.sep]
        else:  # bsdtar
            cmd = [path, "-xf", archive, "-C", outdir]
        try:
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SubtitleError(f"解压失败：{exc}") from exc
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "ignore").strip().splitlines()
            raise SubtitleError("解压失败：" + (err[-1] if err else f"退出码 {proc.returncode}"))
        files: list[str] = []
        for root, _dirs, fns in os.walk(outdir):
            for fn in fns:
                files.append(os.path.join(root, fn))
        files.sort()
        out: list[SubtitleFile] = []
        for fp in files:
            rel = os.path.relpath(fp, outdir).replace("\\", "/")
            if os.path.islink(fp) or not os.path.isfile(fp) or _skip_archive_path(rel):
                continue
            is_arch_name = _has_archive_ext(rel)
            if not is_arch_name and not _is_subtitle_member(rel):
                continue
            try:
                size = os.path.getsize(fp)
            except OSError:
                continue
            limit = MAX_NESTED_ARCHIVE_SIZE if is_arch_name else MAX_SUB_FILE_SIZE
            if size > limit:
                continue
            if not ctx.take_entry():
                ctx.errors.append("压缩包内文件数量过多，已停止解压")
                break
            try:
                with open(fp, "rb") as fh:
                    content = fh.read()
            except OSError as exc:
                ctx.errors.append(f"{os.path.basename(rel)} 读取失败：{exc}")
                continue
            kind = _archive_kind(content, rel)
            if kind:
                if depth >= MAX_ARCHIVE_DEPTH:
                    ctx.errors.append(f"嵌套压缩包层级过深（>{MAX_ARCHIVE_DEPTH} 层），已跳过：{rel}")
                    continue
                child_prefix = prefix if kind == "gzip" else _join_rel(prefix, _archive_stem(rel))
                try:
                    out.extend(_extract_recursive(rel, content, depth=depth + 1, prefix=child_prefix, ctx=ctx))
                except SubtitleError as exc:
                    ctx.errors.append(f"{os.path.basename(rel)}：{exc}")
                continue
            if _is_subtitle_member(rel):
                out.append(SubtitleFile(
                    name=os.path.basename(rel), data=content,
                    fmt=_fmt_from_name(rel) or detect_format(content, rel),
                    rel_path=_join_rel(prefix, rel),
                ))
        return out
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _extract_recursive(
    filename: str, data: bytes, *, depth: int, prefix: str, ctx: _ArchiveContext
) -> list[SubtitleFile]:
    kind = _archive_kind(data, filename)
    if kind == "zip":
        return _files_from_zip(data, ctx, depth, prefix)
    if kind == "gzip":
        return _files_from_gzip(filename, data, ctx, depth, prefix)
    if kind in ("rar", "7z"):
        return _files_from_archive_with_tool(data, filename, ctx, depth, prefix)
    if kind == "tar":
        return _files_from_tar(data, ctx, depth, prefix)
    # 普通单文件
    head = data[:512].lstrip().lower()
    if head.startswith(b"<html") or head.startswith(b"<!doctype") or b"<title>" in data[:2000].lower():
        raise SubtitleError("字幕站返回的是网页而不是字幕文件（可能需要登录 Cookie 或触发了人机验证）")
    fmt = _fmt_from_name(filename) or detect_format(data, filename)
    base = os.path.basename(filename) or f"subtitle.{fmt}"
    return [SubtitleFile(name=base, data=data, fmt=fmt, rel_path=_join_rel(prefix, base))]


def extract_subtitle_files(filename: str, data: bytes) -> list[SubtitleFile]:
    """把下载到的字节流解包成字幕文件列表。

    支持 zip / gzip / rar / 7z / tar / 纯文本，并会递归解压嵌套压缩包（例如整季合集 zip 里每集一个 zip/rar），
    返回的每个 SubtitleFile 都带 rel_path（压缩包内相对路径），供 choose_best_file 识别具体剧集与语言。
    """
    if not data:
        raise SubtitleError("下载到的文件为空")
    ctx = _ArchiveContext()
    try:
        out = _extract_recursive(filename, data, depth=0, prefix="", ctx=ctx)
    except SubtitleError as exc:
        # 顶层 RAR/7Z 缺工具等直接报明确原因
        if "解压工具" in str(exc):
            raise
        raise SubtitleError(str(exc)) from exc
    if not out:
        detail = "；".join(dict.fromkeys(ctx.errors))
        if detail and "解压工具" in detail:
            raise SubtitleError(detail)
        raise SubtitleError("压缩包内没有找到字幕文件（.srt/.ass/.vtt/.sup 等，已尝试解压嵌套压缩包）" + (f"：{detail}" if detail else ""))
    return out


def decode_text(data: bytes) -> tuple[str, str]:
    """识别文本字幕编码并解码，返回 (文本, 编码名)。"""
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace"), "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16"), "utf-16"
        except UnicodeDecodeError:
            pass
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    # 常见中文字幕编码：GBK/GB18030、Big5
    candidates = []
    for enc in ("gb18030", "big5", "shift_jis", "cp1252"):
        try:
            text = data.decode(enc)
            cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
            candidates.append((cjk, enc, text))
        except UnicodeDecodeError:
            continue
    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][2], candidates[0][1]
    return data.decode("utf-8", errors="replace"), "utf-8"


def validate_and_normalize(data: bytes, fmt: str, to_utf8: bool = True) -> bytes:
    """校验字幕内容是否合法，并把文本字幕统一转为 UTF-8。"""
    if not data:
        raise SubtitleError("字幕文件为空")
    fmt = (fmt or "").lower()
    if fmt in BINARY_FORMATS:
        if len(data) < 64:
            raise SubtitleError("字幕文件内容过小，可能不是有效字幕")
        return data
    if len(data) > 30 * 1024 * 1024:
        raise SubtitleError("字幕文件过大")
    head = data[:1024].lstrip().lower()
    if head.startswith(b"<html") or head.startswith(b"<!doctype") or b"<title>just a moment" in head or b"<title>404" in head:
        raise SubtitleError("下载内容不是字幕文件（网页/错误页）")
    text, encoding = decode_text(data)
    if "\x00" in text[:1000]:
        raise SubtitleError("字幕文件包含异常二进制内容")
    stripped = text.lstrip("\ufeff \t\r\n")
    low = stripped[:4000].lower()
    fmt_guess = fmt or "srt"
    if fmt_guess == "srt":
        if "-->" not in text:
            raise SubtitleError("SRT 字幕格式校验失败（缺少时间轴 --> ）")
    elif fmt_guess in ("ass", "ssa"):
        if "[events]" not in low and "dialogue:" not in low:
            raise SubtitleError("ASS/SSA 字幕格式校验失败（缺少 [Events]/Dialogue）")
    elif fmt_guess == "vtt":
        if "webvtt" not in low and "-->" not in text:
            raise SubtitleError("VTT 字幕格式校验失败")
    elif fmt_guess in ("smi", "sami"):
        if "<sync" not in low and "<body" not in low and "-->" not in text:
            raise SubtitleError("SMI 字幕格式校验失败")
    elif fmt_guess == "lrc":
        if "-->" not in text and not re.search(r"\[\d{1,2}:\d{2}", text):
            raise SubtitleError("LRC 字幕格式校验失败")
    if len(re.sub(r"\s", "", text)) < 10:
        raise SubtitleError("字幕文本内容过短，可能不是有效字幕")
    if not to_utf8 or fmt in BINARY_FORMATS:
        return text.encode("utf-8") if encoding != "utf-8" else data
    # 统一 UTF-8（去掉 BOM，兼容各类播放器与飞牛影视/Emby）
    text = text.lstrip("\ufeff")
    return text.encode("utf-8")


def detect_language_from_content(data: bytes) -> str:
    try:
        text, _enc = decode_text(data)
    except Exception:
        return "other"
    sample = text[:20000]
    cjk = len(re.findall(r"[\u4e00-\u9fff]", sample))
    kana = len(re.findall(r"[\u3040-\u30ff]", sample))
    hangul = len(re.findall(r"[\uac00-\ud7af]", sample))
    latin = len(re.findall(r"[A-Za-z]", sample))
    if kana > 20 and kana * 5 > cjk:
        return "ja"
    if hangul > 20:
        return "ko"
    if cjk > 20 and cjk * 3 >= latin:
        simplified = len(re.findall(r"[这们后来国说时会对发经见过还进么样现当开关问题实现与电脑网络视频字幕下载时间]", sample))
        traditional = len(re.findall(r"[這們後來國說時會對發經見過還進麼樣現當開關問題實現與電腦網路視頻字幕下載時間]", sample))
        return "zh-Hant" if traditional > simplified else "zh-Hans"
    if latin > 20:
        return "en"
    return "other"


def _lang_hint_of_name(name: str) -> str:
    full = (name or "").replace("\\", "/").lower()
    if not full:
        return ""
    base = full.rsplit("/", 1)[-1]
    # 先检查文件名（去扩展名），再回查完整路径/文件夹名，兼容「简体/Show.S01E02.srt」这类按语言分文件夹的合集
    stem = re.sub(r"\.(?:srt|ass|ssa|vtt|smi|sami|sup|sub|idx|sbv|lrc|sst|gz)$", "", base, flags=re.I)
    scope = stem + " " + full
    def has(pat: str) -> bool:
        return re.search(pat, scope, re.I) is not None
    if has(r"双语|雙語|双字|中英|简英|簡英|繁英|bilingual|(?:chs|cht|zh|sc|tc|简|繁)\s*[&+_]\s*(?:eng|en)|(?:eng|en)\s*[&+_]\s*(?:chs|cht|zh|sc|tc|简|繁)"):
        return "zh-Bi"
    if has(r"zh[-_]?hant|zh[-_]?tw|zh[-_]?hk|(?<![a-z])(?:cht|tc)(?![a-z])|big5|big_5|繁體|繁体|繁中|(?<![a-z])繁(?![a-z])"):
        return "zh-Hant"
    if has(r"zh[-_]?hans|zh[-_]?cn|zh[-_]?chs|(?<![a-z])(?:chs|chi|cn|sc|gb|gbk|zh)(?![a-z])|简体|简中|(?<![a-z])简(?![a-z])"):
        return "zh-Hans"
    if has(r"(?<![a-z])(?:eng|english)(?![a-z])|(?<![a-z])en(?![a-z])|英文|英语"):
        return "en"
    if has(r"(?<![a-z])(?:jpn|japanese|jp|ja)(?![a-z])|日文|日语"):
        return "ja"
    if has(r"(?<![a-z])(?:kor|korean|ko)(?![a-z])|韩文|韩语|韓文|韓語"):
        return "ko"
    return ""


_CN_NUM = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _cn_to_int(text: str) -> int | None:
    text = (text or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if "十" in text:
        left, _, right = text.partition("十")
        tens = _CN_NUM.get(left, 1) if left else 1
        ones = _CN_NUM.get(right, 0) if right else 0
        if left and left not in _CN_NUM:
            return None
        if right and right not in _CN_NUM:
            return None
        return tens * 10 + ones
    if len(text) == 1:
        return _CN_NUM.get(text)
    return None


def _season_of_text(text: str) -> int | None:
    if not text:
        return None
    m = re.search(r"(?i)(?:season|series)[ ._-]*(\d{1,2})(?![0-9])", text)
    if m:
        return int(m.group(1))
    m = re.search(r"(?i)(?<![a-z0-9])s(\d{1,2})(?![0-9eE])", text)
    if m:
        return int(m.group(1))
    m = re.search(r"第\s*([0-9一二三四五六七八九十两]+)\s*季", text)
    if m:
        return _cn_to_int(m.group(1))
    return None


def _episode_of_text(text: str) -> tuple[int | None, int | None]:
    if not text:
        return None, None
    m = re.search(r"(?i)(?<![a-z0-9])s(\d{1,2})[ ._-]*e(?:p)?[ ._-]?(\d{1,3})(?![0-9])", text)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"(?i)s(\d{1,2})[ ._-]*e(\d{1,3})", text)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"(?i)(?<![a-z0-9])(\d{1,2})x(\d{1,3})(?![0-9])", text)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"(?i)(?<![a-z0-9])episode[ ._-]?(\d{1,3})(?![0-9])", text)
    if m:
        return None, int(m.group(1))
    m = re.search(r"(?i)(?<![a-z0-9])(?:ep|e)[ ._-]?(\d{1,3})(?![a-z0-9])", text)
    if m:
        return None, int(m.group(1))
    m = re.search(r"第\s*([0-9一二三四五六七八九十百]+)\s*[集话話期回]", text)
    if m:
        return None, _cn_to_int(m.group(1))
    m = re.search(r"(\d{1,3})\s*[集话話期]", text)
    if m:
        val = int(m.group(1))
        if 1 <= val <= 999:
            return None, val
    return None, None


def _season_from_dirs(dirs: list[str]) -> int | None:
    for d in reversed(dirs):
        val = _season_of_text(d)
        if val is not None:
            return val
    return None


def _bare_episode_of_name(name: str) -> int | None:
    """识别「01.srt」「EP02.srt（部分）」「Show - 02.zh.srt」这类纯数字集号文件名。"""
    base = os.path.basename((name or "").replace("\\", "/"))
    base = re.sub(r"(?i)\.(?:srt|ass|ssa|vtt|smi|sami|sup|sub|idx|sbv|lrc|sst)$", "", base)
    tokens = [t for t in re.split(r"[ ._\-\[\]\(\)]+", base) if t]
    if not tokens:
        return None
    bad_numbers = {480, 576, 720}
    def valid(tok: str) -> int | None:
        if re.fullmatch(r"\d{1,3}", tok):
            v = int(tok)
            if 1 <= v <= 999 and v not in bad_numbers:
                return v
        return None
    # 文件名开头或结尾直接是集号（01.srt / 01.zh.srt / Show 02.zh / [02] Show）
    for tok in (tokens[0], tokens[-1]):
        v = valid(tok)
        if v is not None:
            # 文件名只有年份/分辨率等元数据时不会进入这里；若首尾数字与视频元信息混淆，要求文件较短或含分隔符
            if len(tokens) <= 6:
                return v
    # Show - 02.zh.srt 这类：取唯一一个独立 1~3 位数字 token
    nums = []
    for tok in tokens:
        v = valid(tok)
        if v is not None:
            nums.append(v)
    if len(nums) == 1 and len(tokens) <= 5 and re.search(r"(?:^|[\s._\-\[\(])\d{1,3}(?=$|[\s._\-\]\)])", base):
        return nums[0]
    return None


def _episode_of_path(path: str) -> tuple[int | None, int | None]:
    """从字幕文件在压缩包内的相对路径（含目录名）识别季/集。"""
    p = (path or "").replace("\\", "/")
    parts = [x for x in p.split("/") if x and x not in (".", "..")]
    if not parts:
        return None, None
    base = parts[-1]
    dirs = parts[:-1]
    # 1) 文件名自带 SxxEyy / 1x02 / E02 / 第2集
    fs, fe = _episode_of_text(base)
    if fe is not None:
        if fs is None:
            fs = _season_from_dirs(dirs)
        return fs, fe
    # 2) 每集一个文件夹：Show.S01E02/简体/字幕.srt
    for d in reversed(dirs):
        ds, de = _episode_of_text(d)
        if de is not None:
            if ds is None:
                ds = _season_from_dirs(dirs)
            return ds, de
    # 3) 纯数字集号：Season 01/02.srt、Show - 02.zh.ass、01.srt
    s_dir = _season_from_dirs(dirs) or _season_of_text(base)
    be = _bare_episode_of_name(base)
    if be is not None:
        return s_dir, be
    # 4) 纯数字集文件夹：Season 01/02/字幕.srt
    for d in reversed(dirs):
        if re.fullmatch(r"\d{1,3}", d):
            v = int(d)
            if 1 <= v <= 999 and v not in (480, 576, 720):
                return s_dir, v
    return s_dir, None


def _episode_label(season: int | None, episode: int | None) -> str:
    if season is not None and episode is not None:
        return f"S{season:02d}E{episode:02d}"
    if episode is not None:
        return f"E{episode:02d}"
    return ""


def _available_episodes_label(detected: set[tuple[int | None, int | None]]) -> str:
    labels = sorted({_episode_label(s, e) for s, e in detected if e is not None})
    if not labels:
        return ""
    shown = "、".join(labels[:10])
    return shown + (f" 等共 {len(labels)} 集" if len(labels) > 10 else "")


def choose_best_file(
    files: list[SubtitleFile],
    *,
    is_tv: bool = False,
    season: int | None = None,
    episode: int | None = None,
    language: str = "",
    fmt_hint: str = "",
) -> SubtitleFile:
    """从（解包后的）多个字幕文件中挑出与媒体最匹配的一个。"""
    usable = [f for f in files if (_fmt_from_name(f.name) in ALL_FORMATS or f.fmt in ALL_FORMATS)]
    if not usable:
        raise SubtitleError("压缩包内没有可用格式的字幕文件")

    def f_path(f: SubtitleFile) -> str:
        return f.rel_path or f.name

    def f_lang(f: SubtitleFile) -> str:
        return _lang_hint_of_name(f_path(f))

    pool = usable
    # 电视剧：优先精确匹配目标集
    if is_tv and episode is not None:
        exact, season_only, unknown, wrong = [], [], [], []
        detected: set[tuple[int | None, int | None]] = set()
        for f in usable:
            fs, fe = _episode_of_path(f_path(f))
            if fe is not None:
                detected.add((fs, fe))
                if fe == episode and (fs is None or season is None or fs == season):
                    exact.append(f)
                else:
                    wrong.append(f)
            elif fs is not None:
                if season is None or fs == season:
                    season_only.append(f)
                else:
                    wrong.append(f)
            elif re.search(r"(?i)complete|season|全集|全\d+集", f_path(f)):
                season_only.append(f)
            else:
                unknown.append(f)
        if exact:
            pool = exact
        elif season_only:
            pool = season_only
        elif unknown and (not wrong or len(detected) < 2):
            pool = unknown
        else:
            avail = _available_episodes_label(detected)
            target = f"S{season:02d}E{episode:02d}" if season is not None else f"第 {episode} 集"
            if len(detected) >= 2:
                raise SubtitleError(
                    f"整季合集缺少 {target} 的字幕"
                    + (f"（已有 {avail}）" if avail else "")
                )
            raise SubtitleError(
                f"压缩包内没有 {target} 的字幕" + (f"（已有 {avail}）" if avail else "")
            )

    # 语言匹配
    lang_pool = [f for f in pool if f_lang(f) == language]
    if not lang_pool and language in ("zh-Hans", "zh-Bi"):
        lang_pool = [f for f in pool if f_lang(f) in ("zh-Hans", "zh-Bi")]
    if not lang_pool and language == "zh-Hant":
        lang_pool = [f for f in pool if f_lang(f) in ("zh-Hant", "zh-Bi")]
    if lang_pool:
        pool = lang_pool

    def sort_key(f: SubtitleFile) -> tuple:
        fmt = f.fmt or _fmt_from_name(f.name)
        name_low = f_path(f).lower()
        fmt_score = 0
        if fmt_hint and fmt == fmt_hint:
            fmt_score -= 3
        if fmt == "srt":
            fmt_score -= 2
        elif fmt in ("ass", "ssa"):
            fmt_score -= 1
        # 排除 sample / 广告 / 字体等
        bad = 2 if re.search(r"sample|广告|说明", name_low) else 0
        return (bad, fmt_score, len(name_low), name_low)

    pool.sort(key=sort_key)
    return pool[0]
