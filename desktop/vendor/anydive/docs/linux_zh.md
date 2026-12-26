# Linux 与 Omarchy

[English](linux.md) · **简体中文**

Linux x64 支持 **X11**，并实验性支持使用 Hyprland 的 **Omarchy**。Hyprland 上请只启用一台显示器。其他 Wayland 桌面暂不支持。使用普通用户运行，无需授予 root 或原始输入设备访问权限。

## 1. 安装桌面工具

在 Omarchy 上，安装前请先检查 [英文指南中的 wlrctl AUR 包](linux.md#1-install-the-desktop-tools)。部分工具可能已经安装。

```sh
sudo pacman -S --needed grim wtype xorg-xwayland
yay -S --needed wlrctl
```

在 X11 上安装 `xdotool`。托盘图标需要桌面提供状态通知宿主。保存密钥前请解锁 Secret Service 或 KWallet。

## 2. 构建 AnyDive

使用 Node.js 24，在 `anydive` 目录依次执行 `npm ci` 和 `npm start`。本地打包使用 `npm run dist`。快捷键中请使用实际可执行文件路径。预览模式阻止桌面输入，测试执行时请切换到控制模式。

## 3. 在 Omarchy 中设置快捷键

Hyprland 可能拦截 Ctrl + Space 和 Esc。运行 `omarchy menu keybindings --print` 检查冲突，再将 [AnyDive 快捷键和窗口规则](../packaging/omarchy/anydive.lua)复制到 `~/.config/hypr/bindings.lua`。这些 Lua 规则可保持输入栏悬浮。

| 快捷键 | 命令 | 作用 |
| --- | --- | --- |
| Super + Alt + O | `anydive` | 启动应用或唤回悬浮栏。 |
| Super + Alt + Esc | `anydive --stop` | 结束会话并隐藏悬浮栏。 |

若应用不在 `PATH` 中，请为两个快捷键都填写绝对路径。在交给模型控制之前，先测试停止快捷键。

## 4. 检查设置

关闭隐私窗口，打开空白文档，在悬浮栏中逐项尝试。

| 指令 | 检查方法 |
| --- | --- |
| `label Hello` | 桌面应出现临时标注。 |
| `screenshot` | 在本地图像编辑器中粘贴截图。 |
| `type Hello` | 焦点返回后文档中应出现 Hello。 |
| `scroll down` | 将指针放到可滚动页面上，观察页面是否移动。 |

使用缩放显示时请核对指针位置。**若点击偏离目标，请停止操作。** Linux 可以检测任务期间的指针移动，但无法可靠检测开始打字的时刻。

## 故障排查

- **悬浮栏或指针位置不正确**。悬浮栏由 XWayland 定位。Hyprland 下客户端使用 `hyprctl` 读取显示尺寸与光标位置，并通过 Lua 调度器移动指针。参见[英文指南中的快捷键与调度器文档](linux.md)。
- **输入、点击或截图失败**。Hyprland 上由 `wtype` 发送按键、`wlrctl` 处理点击与滚动、`grim` 截图。录屏使用 Electron，可能需要桌面门户支持。
- **无法启动应用**。核对桌面条目的显示名并确认 `gio launch` 可用。重启客户端刷新目录。
