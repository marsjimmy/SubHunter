# 更新日志

## 1.0.7

- 新增「飞牛影视联动」：在设置中填写飞牛影视管理员账号后可开启；下载字幕写入媒体同目录后，按媒体文件所在目录匹配飞牛影视媒体库并调用影视接口刷新目录，自动与手动下载均生效。
- 连续下载多集字幕时合并刷新（防抖等待可配置）；飞牛影视已有扫描任务时自动跳过重复触发；按目录刷新不被当前影视版本接受时自动回退为整库刷新；刷新失败只记录日志，不影响字幕下载与已下载状态。
- 设置页新增飞牛影视联动配置与「测试连接」：可查看登录结果、媒体库名称与媒体目录；管理员密码脱敏保存，留空不覆盖；签名参数作为高级选项可调整。
- 适配 ARM64（aarch64）平台：`fnos/build.sh` 支持 `PLATFORM=x86|arm` 目标平台，按架构校验内置 Python 3.12 运行时与 `7zz`，在构建副本中写入对应 `platform`，产物按 `SubHunter-<版本>-fnos-<架构>.fpk` 命名。
- `scripts/fetch-7zz.sh` 支持自动识别主机架构或 `--arch x64|arm64` 下载对应架构的官方 7-Zip 静态版 `7zzs` 并保存为 `7zz`，校验 ELF 架构与静态链接状态；`fnos/build.sh` 拒绝动态链接的 `7zz`。
- 修复 ARM64 安装包内置的 `7zz` 为动态链接版本、在精简环境缺少 `libstdc++.so.6` / `libgcc_s.so.1` 时无法解压 RAR / 7Z 字幕包的问题，改为内置官方静态版 `7zzs`。
- ARM64 安装包精简运行时体积（移除重复的 `libpython`、Tcl/Tk/Tkinter、`site-packages`、`idlelib`、`ensurepip` 等并 strip 符号表）。
- 程序运行时解包字幕只选用与当前系统架构匹配的 `7zz` / 系统解压工具，避免在 ARM 设备上误用 x86 二进制导致 `Exec format error`。

## 1.0.6

- 修复手动下载覆盖同名字幕、普通重试重复下载、中断任务未恢复等问题。
- 改进飞牛目录授权检查，隐藏 TMDB 密钥，精简界面提示。
- 加强安装/升级/卸载脚本的数据目录校验与进程身份检查，避免误清理或误停其他进程。

## 1.0.5

- SubHD 新增自定义 `User-Agent` 字段：使用浏览器 `cf_clearance` Cookie 时须与浏览器 UA 完全一致；配置变更后 HTTP 客户端自动重建。
- SubHD 默认站点地址更新为 `https://subhd.tv`（仍可在配置中改为 `https://subhd.cc` 或 `https://subhdtw.com`）。
- SubHD 搜索遇到 Cloudflare 验证页自动等待重试 2 次（2.5 秒 / 5 秒）；仍失败时给出分步解决指引（同域名浏览器 Cookie、同浏览器 User-Agent、局域网 HTTP 代理、降速重试）。
- SubHD 下载各接口（准备下载 / 中转页 / 最终下载 / 字幕文件）均能识别 Cloudflare 拦截并给出相同指引。

## 1.0.4

- 7 个字幕库统一支持多标题/别名回退搜索（中文优先：SubHD、ASSRT、字幕库；英文优先：Subf2m、SubtitleCat、OpenSubtitles、SubDL）。
- OpenSubtitles / SubDL 带年份无结果时自动去掉年份重试。
- 新增 NFO 与目录别名解析：`movie.nfo`、同名 NFO、`tvshow.nfo`、`showtitle`、剧集目录名与有意义的父目录名；过滤通用目录名；修复电影 NFO 被误判为剧集及 `originaltitle` 丢失。
- 匹配评分对所有别名取最高标题相似度，避免别名候选被误过滤。
- 可选 TMDB 中英文片名补全：支持 v3 API Key / v4 Bearer Token / 自定义 API 地址；同片名同年份内存缓存 7 天，查询失败不影响正常搜索。
- 「媒体任务」新增「重试未找到（N）」批量重试；任务详情展示搜索标题/别名。

## 1.0.3

- 支持整季合集压缩包字幕：内置静态 7-Zip 解压引擎 `7zz`，支持 zip / gzip / tar / rar / 7z，并递归解压最多 3 层嵌套压缩包。
- 解包保留压缩包内相对路径，按 `S01E02` / `E02` / `EP02` / `Episode 2` / `第2集` / 纯数字 / 每集文件夹 / 语言子目录识别目标剧集与语言。
- 整季合集缺少目标集时明确报错并列出包内已有集数。
- 修复繁简/双语语言标签识别与 gzip 解压大小限制。

## 1.0.2

- SubHD 微信验证：自动获取 6 位验证数字、弹窗展示二维码并轮询解锁状态，持久化 `wxg` 会话 Cookie 30 天。
- 修复配置浏览器 Cookie 时清掉程序微信验证会话 Cookie 的问题。
- 「媒体任务」新增失败任务批量重试按钮。
- 修复版本号与文档。

## 1.0.1

- 严格遵循飞牛 fnOS 开发规范：全部使用 `TRIM_APPDEST` / `TRIM_PKGVAR` / `TRIM_PKGETC` / `TRIM_PKGHOME` / `TRIM_PKGTMP` / `TRIM_SERVICE_PORT` / `TRIM_USERNAME` / `TRIM_GROUPNAME` 等系统环境变量。
- 数据库与运行数据保存到 `TRIM_PKGVAR`，日志保存到 `TRIM_PKGVAR/logs`，临时文件使用 `TRIM_PKGTMP`。
- 仅允许访问飞牛已授权的共享文件夹；安装/升级/卸载生命周期脚本按 `TRIM_USERNAME` / `TRIM_GROUPNAME` 修正属主。
- `manifest` 移除已废弃 `arch` 字段并规范 `key=value` 格式。

## 1.0.0

- 首个版本：聚合 7 个字幕库，支持实时监控、定时增量扫描、SQLite 去重、手动全量扫描重搜、手动搜索下载与中文 Web 控制台。
