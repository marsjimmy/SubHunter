#!/bin/bash
# 构建「字幕猎手 SubHunter」飞牛 fnOS 原生安装包（.fpk）
#
# 用法：bash fnos/build.sh
# 可用环境变量：
#   FNPACK=/path/to/fnpack         指定 fnpack（默认自动查找 ~/.cache/bin/fnpack133、fnpack123、PATH）
#   RUNTIME_SRC=/path/to/runtime   指定内置 Python 3.12 运行时目录（含 bin/python3.12 与 lib/；默认 fnos/runtime）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PKG="${ROOT}/fnos/package"
STAGE="${ROOT}/fnos/build/SubHunter"
DIST="${ROOT}/dist"
RUNTIME_SRC="${RUNTIME_SRC:-${ROOT}/fnos/runtime}"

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
if [ ! -x "${RUNTIME_SRC}/bin/python3.12" ] || [ ! -d "${RUNTIME_SRC}/lib/python3.12" ]; then
    echo "找不到内置 Python 3.12 运行时：${RUNTIME_SRC}，可用 RUNTIME_SRC=/path/to/runtime 指定（目录需包含 bin/python3.12 与 lib/python3.12）。" >&2
    exit 1
fi
if [ ! -x "${ROOT}/app/subhunter/tools/7zz" ]; then
    echo "提示：未找到 app/subhunter/tools/7zz，安装包将不含内置 7zz；可先执行 bash scripts/fetch-7zz.sh 获取。" >&2
fi

rm -rf "$STAGE"
mkdir -p "$STAGE/config" "$STAGE/cmd" "$STAGE/app/ui/images" \
         "$STAGE/app/subhunter/subhunter" "$STAGE/app/subhunter/web" \
         "$STAGE/app/runtime/bin" "$STAGE/app/runtime/lib" "$DIST"

# 1. 元数据、权限、生命周期脚本、UI 配置与图标
cp "$PKG/manifest" "$STAGE/manifest"
cp "$PKG/config/privilege" "$PKG/config/resource" "$STAGE/config/"
cp "$PKG/cmd/"* "$STAGE/cmd/"
chmod +x "$STAGE/cmd/"*
cp "$PKG/ICON.PNG" "$PKG/ICON_256.PNG" "$STAGE/"
cp -r "$PKG/app/ui/." "$STAGE/app/ui/"
cp -r "${ROOT}/fnos/wizard" "$STAGE/wizard" 2>/dev/null || true

# 2. 应用源码与前端静态资源（排除本地缓存）
(cd "${ROOT}/app/subhunter" && tar --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' -cf - .) \
    | (cd "$STAGE/app/subhunter/subhunter" && tar -xf -)
(cd "${ROOT}/app/web" && tar --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' -cf - .) \
    | (cd "$STAGE/app/subhunter/web" && tar -xf -)

# 3. 内置 Python 3.12 运行时（仅标准库，纯 Python 标准库项目不需要 site-packages，保持包体精简）
cp -a "${RUNTIME_SRC}/bin/python3.12" "$STAGE/app/runtime/bin/python3.12"
(cd "${RUNTIME_SRC}/lib" && tar --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' -cf - .) \
    | (cd "$STAGE/app/runtime/lib" && tar -xf -)

# 4. 打包（无开发者签名，使用 --nosign）
cd "${ROOT}/fnos/build"
rm -f "${ROOT}/fnos/build/"*.fpk
"$FNPACK" build --directory "$STAGE" --nosign

OUT="$(ls -t "${ROOT}/fnos/build/"*.fpk 2>/dev/null | head -n 1 || true)"
if [ -z "$OUT" ]; then
    echo "fnpack 未生成 .fpk" >&2
    exit 1
fi
cp -f "$OUT" "$DIST/"
echo "已生成：${DIST}/$(basename "$OUT")"
ls -lh "$DIST/$(basename "$OUT")"