#!/usr/bin/env bash
# 使用同一工作目录构建两个架构，随后解包核对应用文件。
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
tool_dir="$root/app/subhunter/tools"
version="$(awk -F= '/^version[[:space:]]*=/{gsub(/[[:space:]]/,"",$2);print $2;exit}' "$root/fnos/package/manifest")"
PLATFORM=x86 RUNTIME_SRC="${X64_RUNTIME:-$root/fnos/runtime}" \
  SEVENZIP_BIN="${X64_7ZZ:-$tool_dir/7zz}" bash "$root/fnos/build.sh"
PLATFORM=arm RUNTIME_SRC="${ARM64_RUNTIME:-$root/fnos/runtime-arm64}" \
  SEVENZIP_BIN="${ARM64_7ZZ:-$tool_dir/7zz-arm64}" bash "$root/fnos/build.sh"
python3 "$root/scripts/verify-pair.py" \
  "$root/dist/SubHunter-$version-fnos-x86_64.fpk" \
  "$root/dist/SubHunter-$version-fnos-arm64.fpk"
