#!/usr/bin/env bash
# 下载官方 7-Zip Linux x64 静态版 7zz 到 app/subhunter/tools/7zz
# 用法：bash scripts/fetch-7zz.sh [--force]
# 可用 7ZZ_URL 指定镜像地址（默认官方 7z2600-linux-x64.tar.xz）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEST="${ROOT}/app/subhunter/tools/7zz"
URL="${7ZZ_URL:-https://www.7-zip.org/a/7z2600-linux-x64.tar.xz}"

if [ -x "$DEST" ] && [ "${1:-}" != "--force" ]; then
    echo "已存在：${DEST}（如需重新下载请加 --force）"
    "$DEST" 2>&1 | head -n 1 || true
    exit 0
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
echo "下载 7zz：${URL}"
if command -v curl >/dev/null 2>&1; then
    curl -fL --retry 2 --connect-timeout 15 "$URL" -o "$TMP/7z.tar.xz"
else
    wget -O "$TMP/7z.tar.xz" "$URL"
fi
tar -xJf "$TMP/7z.tar.xz" -C "$TMP" 7zz
install -d "$(dirname "$DEST")"
install -m 0755 "$TMP/7zz" "$DEST"
echo "已安装：${DEST}"
"$DEST" 2>&1 | head -n 1 || true
