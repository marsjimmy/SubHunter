#!/bin/bash
# 构建「字幕猎手 SubHunter」飞牛 fnOS 原生安装包（.fpk），支持 x86 与 arm 平台
#
# 用法：bash fnos/build.sh
# 可用环境变量：
#   PLATFORM=x86|arm               目标平台（默认 x86；兼容 x86_64/amd64、arm64/aarch64 写法）
#   FNPACK=/path/to/fnpack         指定 fnpack（默认自动查找 ~/.cache/bin/fnpack133、fnpack123、PATH）
#   RUNTIME_SRC=/path/to/runtime   指定对应架构的 Python 3.12 运行时目录（含 bin/python3.12 与 lib/）
#                                  默认：x86 用 fnos/runtime；arm 优先 fnos/runtime-arm64、fnos/runtime-arm
#   SEVENZIP_BIN=/path/to/7zz           指定对应架构的静态 7zzs（默认：x86 用 tools/7zz；arm 优先 tools/7zz-arm64）
#   STRIP=/path/to/strip                指定对应架构的 strip（默认：x86 用 strip；arm 优先 aarch64-linux-gnu-strip、llvm-strip）
#
# 示例：
#   # x86_64
#   bash scripts/fetch-7zz.sh
#   RUNTIME_SRC=/path/to/python3.12-x86_64 bash fnos/build.sh
#   # ARM64（可在 x86 主机上交叉打包）
#   bash scripts/fetch-7zz.sh --arch arm64 --output app/subhunter/tools/7zz-arm64
#   PLATFORM=arm RUNTIME_SRC=/path/to/python3.12-arm64 bash fnos/build.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PKG="${ROOT}/fnos/package"
STAGE="${ROOT}/fnos/build/SubHunter"
DIST="${ROOT}/dist"

PLATFORM_RAW="${PLATFORM:-${TARGET_PLATFORM:-x86}}"
case "$PLATFORM_RAW" in
    x86|x86_64|amd64)
        PLATFORM="x86"
        ARCH_LABEL="x86_64"
        ELF_MACHINE="3e00"
        ;;
    arm|arm64|aarch64)
        PLATFORM="arm"
        ARCH_LABEL="arm64"
        ELF_MACHINE="b700"
        ;;
    *)
        echo "不支持的目标平台：${PLATFORM_RAW}（可用 PLATFORM=x86 或 PLATFORM=arm）。" >&2
        exit 1
        ;;
esac

FNPACK="${FNPACK:-}"
if [ -z "$FNPACK" ]; then
    for candidate in \
        "$(command -v fnpack 2>/dev/null || true)" \
        "${HOME}/.cache/bin/fnpack133" \
        "${HOME}/.cache/fn-fpk-builder-skill/fnpack/1.2.3/linux-amd64/fnpack"; do
        if [ -n "$candidate" ] && [ -x "$candidate" ]; then
            FNPACK="$candidate"
            break
        fi
    done
fi
if [ -z "$FNPACK" ]; then
    echo "找不到 fnpack，可用 FNPACK=/path/to/fnpack 指定。" >&2
    exit 1
fi

# 读取 ELF 头的 e_machine（小端 2 字节），用于校验运行时与 7zz 是否与目标平台一致
elf_machine_hex() {
    local path="$1" magic machine
    [ -f "$path" ] || return 1
    magic="$(od -An -tx1 -N4 "$path" 2>/dev/null | tr -d ' \n' || true)"
    [ "$magic" = "7f454c46" ] || return 1
    machine="$(od -An -tx1 -j18 -N2 "$path" 2>/dev/null | tr -d ' \n' || true)"
    [ -n "$machine" ] || return 1
    printf '%s' "$machine"
}

check_target_binary() {
    local path="$1" label="$2" hint="${3:-}" machine
    if [ ! -f "$path" ]; then
        echo "错误：找不到${label}：${path}${hint:+。$hint}" >&2
        exit 1
    fi
    machine="$(elf_machine_hex "$path" || true)"
    if [ "$machine" = "$ELF_MACHINE" ]; then
        return 0
    fi
    if [ -z "$machine" ]; then
        echo "错误：${label}不是有效的 Linux ELF 可执行文件：${path}（目标平台 ${PLATFORM}/${ARCH_LABEL}）${hint:+。$hint}" >&2
    else
        echo "错误：${label}架构与目标平台不匹配：${path}（ELF machine=${machine}，期望 ${ELF_MACHINE} / ${ARCH_LABEL}）${hint:+。$hint}" >&2
    fi
    exit 1
}

# 选择与目标平台匹配的 Python 3.12 运行时
RUNTIME_SRC="${RUNTIME_SRC:-}"
if [ -z "$RUNTIME_SRC" ]; then
    if [ "$PLATFORM" = "arm" ]; then
        for candidate in "${ROOT}/fnos/runtime-arm64" "${ROOT}/fnos/runtime-arm" "${ROOT}/fnos/runtime"; do
            if [ -d "$candidate" ]; then
                RUNTIME_SRC="$candidate"
                break
            fi
        done
        RUNTIME_SRC="${RUNTIME_SRC:-${ROOT}/fnos/runtime-arm64}"
    else
        RUNTIME_SRC="${ROOT}/fnos/runtime"
    fi
fi
if [ ! -x "${RUNTIME_SRC}/bin/python3.12" ] || [ ! -d "${RUNTIME_SRC}/lib/python3.12" ]; then
    echo "找不到适用于 ${ARCH_LABEL} 的内置 Python 3.12 运行时：${RUNTIME_SRC}，可用 RUNTIME_SRC=/path/to/runtime 指定（目录需包含 bin/python3.12 与 lib/python3.12）。" >&2
    exit 1
fi
check_target_binary "${RUNTIME_SRC}/bin/python3.12" "Python 运行时" \
    "请用 RUNTIME_SRC 指向 ${ARCH_LABEL} 架构的 Python 3.12 运行时"

# 选择与目标平台匹配的 7zz（必须内置对应架构，避免在目标 NAS 上无法执行）
SRC_7ZZ="${SEVENZIP_BIN:-}"
if [ -z "$SRC_7ZZ" ]; then
    if [ "$PLATFORM" = "arm" ]; then
        for candidate in \
            "${ROOT}/app/subhunter/tools/7zz-arm64" \
            "${ROOT}/app/subhunter/tools/7zz-arm" \
            "${ROOT}/app/subhunter/tools/7zz"; do
            if [ -f "$candidate" ] && [ "$(elf_machine_hex "$candidate" || true)" = "$ELF_MACHINE" ]; then
                SRC_7ZZ="$candidate"
                break
            fi
        done
        if [ -z "$SRC_7ZZ" ]; then
            SRC_7ZZ="${ROOT}/app/subhunter/tools/7zz-arm64"
        fi
    else
        for candidate in \
            "${ROOT}/app/subhunter/tools/7zz" \
            "${ROOT}/app/subhunter/tools/7zz-x86_64" \
            "${ROOT}/app/subhunter/tools/7zz-x64"; do
            if [ -f "$candidate" ] && [ "$(elf_machine_hex "$candidate" || true)" = "$ELF_MACHINE" ]; then
                SRC_7ZZ="$candidate"
                break
            fi
        done
        if [ -z "$SRC_7ZZ" ]; then
            SRC_7ZZ="${ROOT}/app/subhunter/tools/7zz"
        fi
    fi
fi
if [ "$PLATFORM" = "arm" ]; then
    ZZ_HINT="请先执行：bash scripts/fetch-7zz.sh --arch arm64 --output app/subhunter/tools/7zz-arm64，或用 SEVENZIP_BIN 指定"
else
    ZZ_HINT="请先执行：bash scripts/fetch-7zz.sh，或用 SEVENZIP_BIN 指定"
fi
check_target_binary "$SRC_7ZZ" "7zz 解压工具" "$ZZ_HINT"
# 7zz 必须为官方静态版 7zzs，避免精简环境缺少 libstdc++ / libgcc_s 时无法解压
if command -v readelf >/dev/null 2>&1 && readelf -d "$SRC_7ZZ" 2>/dev/null | grep -q 'NEEDED'; then
    echo "错误：7zz 解压工具必须是静态链接版本（不能依赖 libstdc++ / libgcc_s 等动态库）：$SRC_7ZZ" >&2
    echo "请重新执行 scripts/fetch-7zz.sh 获取官方静态版 7zzs。" >&2
    exit 1
fi

VERSION="$(awk -F'=' '/^[[:space:]]*version[[:space:]]*=/{gsub(/[[:space:]]/,"",$2); print $2; exit}' "$PKG/manifest")"
if [ -z "$VERSION" ]; then
    echo "无法从 ${PKG}/manifest 读取 version。" >&2
    exit 1
fi

rm -rf "$STAGE"
mkdir -p "$STAGE/config" "$STAGE/cmd" "$STAGE/app/ui/images" \
         "$STAGE/app/subhunter/subhunter/tools" "$STAGE/app/subhunter/web" \
         "$STAGE/app/runtime/bin" "$STAGE/app/runtime/lib" "$DIST"

# 1. 元数据、权限、生命周期脚本、UI 配置与图标
#    源 manifest 保持 x86 作为版本管理事实来源；仅替换构建副本里的 platform 行（x86 / arm）
cp "$PKG/manifest" "$STAGE/manifest"
sed -i -E "s/^[[:space:]]*platform[[:space:]]*=.*/platform                   = ${PLATFORM}/" "$STAGE/manifest"
if ! grep -Eq "^[[:space:]]*platform[[:space:]]*=[[:space:]]*${PLATFORM}[[:space:]]*$" "$STAGE/manifest"; then
    echo "写入构建 manifest 的 platform=${PLATFORM} 失败。" >&2
    exit 1
fi
cp "$PKG/config/privilege" "$PKG/config/resource" "$STAGE/config/"
cp "$PKG/cmd/"* "$STAGE/cmd/"
chmod +x "$STAGE/cmd/"*
cp "$PKG/ICON.PNG" "$PKG/ICON_256.PNG" "$STAGE/"
cp -r "$PKG/app/ui/." "$STAGE/app/ui/"
cp -r "${ROOT}/fnos/wizard" "$STAGE/wizard" 2>/dev/null || true

# 2. 应用源码与前端静态资源（排除本地缓存与所有架构的 7zz，随后只放入目标架构那一份）
(cd "${ROOT}/app/subhunter" && tar \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' \
    --exclude='./tools/7zz' --exclude='./tools/7zz-*' --exclude='./tools/7z' --exclude='./tools/unrar' \
    -cf - .) \
    | (cd "$STAGE/app/subhunter/subhunter" && tar -xf -)
(cd "${ROOT}/app/web" && tar --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' -cf - .) \
    | (cd "$STAGE/app/subhunter/web" && tar -xf -)
install -m 0755 "$SRC_7ZZ" "$STAGE/app/subhunter/subhunter/tools/7zz"

# 3. 内置 Python 3.12 运行时（仅标准库，纯 Python 标准库项目不需要 site-packages，保持包体精简）
cp -a "${RUNTIME_SRC}/bin/python3.12" "$STAGE/app/runtime/bin/python3.12"
(cd "${RUNTIME_SRC}/lib" && tar --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' -cf - .) \
    | (cd "$STAGE/app/runtime/lib" && tar -xf -)

# 3.1 精简运行时：删除 Web 服务用不到的图形界面、打包工具、头文件及重复的 libpython 共享库
RUNTIME_STAGE="$STAGE/app/runtime"
rm -rf \
    "$RUNTIME_STAGE/lib/python3.12/site-packages" \
    "$RUNTIME_STAGE/lib/python3.12/ensurepip" \
    "$RUNTIME_STAGE/lib/python3.12/idlelib" \
    "$RUNTIME_STAGE/lib/python3.12/tkinter" \
    "$RUNTIME_STAGE/lib/python3.12/turtledemo" \
    "$RUNTIME_STAGE/lib/python3.12/turtle.py" \
    "$RUNTIME_STAGE/lib/python3.12/lib2to3" \
    "$RUNTIME_STAGE/lib/python3.12/pydoc_data" \
    "$RUNTIME_STAGE/lib/python3.12/venv" \
    "$RUNTIME_STAGE"/lib/python3.12/config-3.12-* \
    "$RUNTIME_STAGE/lib/tcl8" \
    "$RUNTIME_STAGE/lib/tcl8.6" \
    "$RUNTIME_STAGE/lib/tk8.6" \
    "$RUNTIME_STAGE/lib/Tix8.4.3" \
    "$RUNTIME_STAGE/lib/itcl4.2.4" \
    "$RUNTIME_STAGE/lib/thread2.8.9" \
    "$RUNTIME_STAGE/lib/pkgconfig"
# 仅当解释器本身不依赖 libpython（NEEDED 中没有 libpython）时才删除重复的共享库
if command -v readelf >/dev/null 2>&1 && ! readelf -d "$RUNTIME_STAGE/bin/python3.12" 2>/dev/null | grep -q 'NEEDED.*libpython'; then
    rm -f "$RUNTIME_STAGE"/lib/libpython3.12.so* "$RUNTIME_STAGE"/lib/libpython3.so*
fi
# 去掉目标架构 Python 二进制中的符号表（交叉构建时需对应架构的 strip）
STRIP_TOOL="${STRIP:-}"
if [ -z "$STRIP_TOOL" ]; then
    if [ "$PLATFORM" = "arm" ]; then
        for candidate in aarch64-linux-gnu-strip llvm-strip; do
            if command -v "$candidate" >/dev/null 2>&1; then
                STRIP_TOOL="$candidate"
                break
            fi
        done
    else
        STRIP_TOOL="$(command -v strip 2>/dev/null || true)"
    fi
fi
if [ -n "$STRIP_TOOL" ] && command -v "$STRIP_TOOL" >/dev/null 2>&1; then
    "$STRIP_TOOL" --strip-unneeded "$RUNTIME_STAGE/bin/python3.12" 2>/dev/null || true
    for so in "$RUNTIME_STAGE"/lib/python3.12/lib-dynload/*.so; do
        [ -f "$so" ] || continue
        "$STRIP_TOOL" --strip-unneeded "$so" 2>/dev/null || true
    done
else
    echo "提示：未找到适用于 ${ARCH_LABEL} 的 strip，跳过二进制符号精简。" >&2
fi

# 4. 打包（无开发者签名，使用 --nosign）
cd "${ROOT}/fnos/build"
rm -f "${ROOT}/fnos/build/"*.fpk
"$FNPACK" build --directory "$STAGE" --nosign

OUT="$(ls -t "${ROOT}/fnos/build/"*.fpk 2>/dev/null | head -n 1 || true)"
if [ -z "$OUT" ]; then
    echo "fnpack 未生成 .fpk" >&2
    exit 1
fi
FINAL="${DIST}/SubHunter-${VERSION}-fnos-${ARCH_LABEL}.fpk"
cp -f "$OUT" "$FINAL"
echo "已生成（platform=${PLATFORM} / ${ARCH_LABEL}）：${FINAL}"
ls -lh "$FINAL"
if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$FINAL"
fi