# Linux 桌面预览包

首批支持范围为 Debian/Ubuntu 系 Linux x86_64，实机验收环境 Ubuntu 22.04。Windows Full/Core 仍是独立下载包；Linux 首批提供 Full 的 `.deb`，其他发行版、ARM64 和 macOS 安装包未验收。

安装下载的包：`sudo apt install ./Xuloom-v0.2.43-linux-amd64.deb`。系统包管理器处理 GTK、NSS、音频、图形库和 ripgrep；程序自带 Python、MCP、PDF 运行时，无需另装 Python。桌面菜单启动 Xuloom，终端用 `xuloom`；`xuloom-desktop` 为桌面入口。不要用 root 启动桌面，也不需要 `--no-sandbox`。

系统执行隔离默认关闭，bubblewrap 是可选系统依赖。使用前运行 `xuloom sandbox-check --json` 或在桌面重新检测；容器或宿主策略拒绝命名空间时会明确停止，不更改系统设置。详见[隔离边界](queue-and-isolation.md#linux-自检与联网边界)。需要工作桌面的 computer use 仍仅支持已验收的 Windows 路径，不能把 Linux 安装包视为 Linux 桌面操控已支持。

配置和会话使用普通用户目录，升级只替换 `/opt/xuloom` 内的程序。`sudo apt remove xuloom` 不删除用户配置与历史；卸载前可通过已有备份入口导出记录。首批包的图标使用系统通用终端图标；尚无自动更新，手动安装新版 `.deb`。

## 构建

在 Linux x86_64 构建，准备与桌面依赖版本一致的官方 Electron Linux ZIP、官方 `SHASUMS256.txt` 中的摘要、可重定位 CPython（Python build standalone）和完整运行依赖。构建环境可联网安装依赖，安装后的程序不会下载 Python。

先安装当前源码的 `[mcp,pdf,secrets]` 到独立运行时，不加入 dev 依赖；准备已验证的桌面 `dist`、干净提交的验证回执，再运行：

```sh
python desktop/scripts/pack-linux.py \
  --electron-archive electron-v44.7.0-linux-x64.zip \
  --electron-sha256 <官方摘要> \
  --runtime /build/python \
  --validation-receipt /build/validation.json \
  --output /build/Xuloom-v0.2.43-linux-amd64.deb
```

脚本核对摘要及回执中的源码哈希，不覆盖已有包。包保留 Electron 的 SUID 辅助程序权限；验收使用非 root + Xvfb，不通过关闭 Chromium 沙箱绕过启动问题。Python 及第三方许可证保留在包内，PDF 依赖 PyMuPDF 的分发许可要求与 Windows 包相同。
