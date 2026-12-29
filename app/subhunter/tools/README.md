# 内置解压工具说明

SubHunter 的整季合集字幕解包（RAR / 7Z / 嵌套压缩包）优先使用本目录下的官方静态 `7zzs`（打包保存为 `7zz`，7-Zip Linux 命令行版，支持 x86_64 与 arm64，不依赖系统 `libstdc++` / `libgcc_s`）。

- `7zz` 为第三方二进制，体积约 3.6 MB，**不提交到 Git 源码仓库**（`.gitignore` 已忽略 `7zz` 及 `7zz-*`）。
- 全新克隆源码后，在项目根目录执行：

```bash
# 当前主机架构（x86_64 或 arm64 自动识别）
bash scripts/fetch-7zz.sh

# 指定架构（例如在 x86 主机上为 ARM 构建准备 arm64 版 7zz）
bash scripts/fetch-7zz.sh --arch arm64 --output app/subhunter/tools/7zz-arm64
```

脚本从 7-Zip 的 GitHub 发布页下载 Linux 26.06，核对静态版 `7zzs` 的 SHA-256、ELF 架构和静态链接状态后保存。可用 `SEVENZIP_URL` 指定同版本镜像。

- `fnos/build.sh` 打包时会校验 `7zz` 与目标平台（`x86` / `arm`）一致且为静态链接，并把对应架构的那一份放到安装包的 `app/subhunter/subhunter/tools/7zz`。
- 如果未下载 `7zz`，程序会自动回退查找系统里的 `7zz` / `7z` / `unar` / `unrar` / `bsdtar`（会跳过与当前 CPU 架构不匹配的二进制）；都没有时 RAR/7Z 合集字幕会提示缺少解压工具。
- 本目录的 `7-Zip-License.txt` 为 7-Zip 的许可证文件，随源码一并保留。
- 飞牛 `.fpk` 安装包会内置与目标平台匹配的 `7zz`，安装到 NAS 后无需额外安装任何解压工具。