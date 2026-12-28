# 内置解压工具说明

SubHunter 的整季合集字幕解包（RAR / 7Z / 嵌套压缩包）优先使用本目录下的静态 `7zz`（7-Zip Linux x64 命令行版）。

- `7zz` 为第三方二进制，体积约 3.6 MB，**不提交到 Git 源码仓库**（`.gitignore` 已忽略）。
- 全新克隆源码后，在项目根目录执行：

```bash
bash scripts/fetch-7zz.sh
```

脚本会从 7-Zip 官网下载 Linux x64 静态版并安装为 `app/subhunter/tools/7zz`（可用 `SEVENZIP_URL=...` 指定镜像）。
- 如果未下载 `7zz`，程序会自动回退查找系统里的 `7zz` / `7z` / `unar` / `unrar` / `bsdtar`；都没有时 RAR/7Z 合集字幕会提示缺少解压工具。
- 本目录的 `7-Zip-License.txt` 为 7-Zip 的许可证文件，随源码一并保留。
- 飞牛 `.fpk` 安装包会内置 `7zz`，安装到 NAS 后无需额外安装任何解压工具。
