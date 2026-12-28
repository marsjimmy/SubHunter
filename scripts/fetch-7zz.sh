#!/usr/bin/env bash
# 下载官方 7-Zip Linux 静态版 7zz（支持 x64 / arm64）
#
# 用法：bash scripts/fetch-7zz.sh [--arch x64|arm64] [--force] [--output /path/to/7zz]
#   不指定 --arch 时自动识别当前主机架构；
#   不指定 --output 时输出到 app/subhunter/tools/7zz（ARM 交叉构建可用 --output app/subhunter/tools/7zz-arm64）
# 可用环境变量：
#   SEVENZIP_URL   自定义下载地址（默认官方 7z2600-linux-<arch>.tar.xz）
#   SEVENZIP_ARCH  默认架构（x64 或 arm64，可被 --arch 覆盖）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ARCH="${SEVENZIP_ARCH:-}"
OUTPUT="${ROOT}/app/subhunter/tools/7zz"
FORCE=0

usage() {
    sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
    case "$1" in
        --force)
            FORCE=1
            ;;
        --arch)
            [ $# -ge 2 ] || { echo "错误：--arch 需要 x64 或 arm64" >&2; exit 2; }
            ARCH="$2"
            shift
            ;;
        --arch=*)
            ARCH="${1#*=}"
            ;;
        --output|-o)
            [ $# -ge 2 ] || { echo "错误：--output 需要一个文件路径" >&2; exit 2; }
            OUTPUT="$2"
            shift
            ;;
        --output=*)
            OUTPUT="${1#*=}"
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "未知参数：$1（可用 --arch x64|arm64、--force、--output PATH）" >&2
            exit 2
            ;;
    esac
    shift
done

if [ -z "$ARCH" ]; then
    case "$(uname -m)" in
        x86_64|amd64) ARCH=x64 ;;
        aarch64|arm64) ARCH=arm64 ;;
        *)
            echo "无法识别当前主机架构：$(uname -m)，请用 --arch x64 或 --arch arm64 指定。" >&2
            exit 1
            ;;
    esac
fi

case "$ARCH" in
    x86_64|x64|amd64)
        ARCH=x64
        EXPECTED_MACHINE="3e00"
        ;;
    aarch64|arm64)
        ARCH=arm64
        EXPECTED_MACHINE="b700"
        ;;
    *)
        echo "不支持的架构：${ARCH}（仅支持 x64 / arm64）" >&2
        exit 1
        ;;
esac

# 读取 ELF 头的 e_machine（小端 2 字节），用于判断已有 7zz 是否属于目标架构
elf_machine_hex() {
    local path="$1" magic machine
    [ -f "$path" ] || return 1
    magic="$(od -An -tx1 -N4 "$path" 2>/dev/null | tr -d ' \n' || true)"
    [ "$magic" = "7f454c46" ] || return 1
    machine="$(od -An -tx1 -j18 -N2 "$path" 2>/dev/null | tr -d ' \n' || true)"
    [ -n "$machine" ] || return 1
    printf '%s' "$machine"
}

can_run_arch() {
    case "$(uname -m):${ARCH}" in
        x86_64:x64|amd64:x64|aarch64:arm64|arm64:arm64) return 0 ;;
        *) return 1 ;;
    esac
}

if [ -f "$OUTPUT" ] && [ "$FORCE" != "1" ]; then
    existing_machine="$(elf_machine_hex "$OUTPUT" || true)"
    if [ "$existing_machine" = "$EXPECTED_MACHINE" ]; then
        echo "已存在（${ARCH}）：${OUTPUT}（如需重新下载请加 --force）"
        if can_run_arch && [ -x "$OUTPUT" ]; then
            "$OUTPUT" 2>&1 | head -n 1 || true
        fi
        exit 0
    fi
    echo "已有文件不是 ${ARCH} 架构（现有 ELF machine=${existing_machine:-非 ELF}），将重新下载 ${ARCH} 版本..."
fi

URL="${SEVENZIP_URL:-https://www.7-zip.org/a/7z2600-linux-${ARCH}.tar.xz}"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
echo "下载 7zz（${ARCH}）：${URL}"
if command -v curl >/dev/null 2>&1; then
    curl -fL --retry 2 --connect-timeout 15 "$URL" -o "$TMP/7z.tar.xz"
else
    wget -O "$TMP/7z.tar.xz" "$URL"
fi
tar -xJf "$TMP/7z.tar.xz" -C "$TMP" 7zz
actual_machine="$(elf_machine_hex "$TMP/7zz" || true)"
if [ "$actual_machine" != "$EXPECTED_MACHINE" ]; then
    echo "错误：下载的 7zz 架构不符合预期（${actual_machine:-非 ELF}，期望 ${EXPECTED_MACHINE}，目标 ${ARCH}）。" >&2
    exit 1
fi
install -d "$(dirname "$OUTPUT")"
install -m 0755 "$TMP/7zz" "$OUTPUT"
echo "已安装（${ARCH}）：${OUTPUT}"
if can_run_arch; then
    "$OUTPUT" 2>&1 | head -n 1 || true
else
    echo "当前主机为 $(uname -m)，已跳过运行 ${ARCH} 版 7zz（交叉构建可直接使用）。"
fi
