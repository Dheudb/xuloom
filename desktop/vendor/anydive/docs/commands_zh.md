# 本地桌面指令

[English](commands.md) · **简体中文**

[返回 AnyDive](../README_zh.md) · [本地语音设置](local_zh.md#用-whisper-启用语音)

首次测试时可选择 **Skip for now**，在悬浮栏输入 `label Hello` 并按回车。桌面上会短暂显示标注。该操作无需账号、密钥或已安装的模型。

在空白浏览器窗口逐行尝试以下指令。

```text
open a new tab
zoom in
reset zoom
open downloads
```

**DeepSeek 看屏模式**会将文字请求和截图发送给模型，跳过下述本地快捷指令和控件查找。按 Esc 停止。

**默认使用预览模式。** 以下示例介绍控制模式。单击模式标记并关闭预览后，重新提交指令即可执行。回车、部分发送或删除快捷键及多行输入可能需要确认。

## 本地处理范围

- **文字指令**。支持本地快捷指令的连接会先匹配完整短语，匹配后直接执行。严格离线测试应跳过服务商配置并先停止实时共享。已有连接时，未匹配的请求可能交给模型。
- **本地 Whisper 语音**。Ollama、MonstarX Studio、Vercel AI Gateway 和兼容 API 可使用本地转写。支持快捷指令的路径先匹配转写，再请求截图或模型。其余请求交给所选模型或网关。见 [Whisper 设置](local_zh.md#用-whisper-启用语音)。
- **ChatGPT 与本地 Whisper**。精确的滚动、打开已知应用和文件夹以及常用导航可在本地完成。可试用 “go to the next tab” 或 “zoom in”。其他请求（包括点击和输入）会将转写和截图交给 ChatGPT。
- **其他语音连接**通过所选服务处理音频。Gemini Live 和 MiniCPM Live 在会话中持续接收音频和画面，后者在本地运行。详见[隐私说明](../SECURITY_zh.md)。

英语口令可带 “Hey AnyDive”、“Can you”、“Could you” 或 “please”，例如 “Hey AnyDive, can you open Chrome?”。问候语不会开启麦克风。其他语言见[本地短语表](../app/phrases.json)。

## 打开应用或文件夹

| 指令 | 结果 |
| --- | --- |
| `open <display name>` · `打开<应用显示名>` | 在[本机应用目录](../app/applications.js)中唯一匹配。安装应用后请重启客户端。 |
| `open downloads` · `open my pictures folder` | 在文件管理器中打开下载或图片文件夹。还支持桌面、文档和视频，仅限这五个标准目录。 |

## 移动与导航

| 指令 | 结果 |
| --- | --- |
| `scroll down` · `scroll up 400` | 在鼠标位置滚动。默认 600，最大 3000，实际距离由系统决定。 |
| `scroll down a bit` · `scroll up a little` | 滚动 200 个单位。 |
| `scroll up by 4 notches` · `again` · `再滚一次` | 每格 120 个单位。15 秒内可重复上次已完成的本地滚动。 |
| `a little more` · `a bit more` | 15 秒内沿原方向再滚动 200 个单位。其他指令或停止会清空方向记录。 |
| `再滚动一点` · `再滾動一點` · `再捲動一點` | 语言为自动或中文时，可先输入 `向下滚动`，再输入 `再滚动一点`。 |
| `scroll to the top` · `scroll to the bottom` | 在当前应用跳至开头或结尾。 |
| `page up` · `page down` · `press the left arrow key` | 发送翻页键或方向键，支持四个方向。 |
| `click` · `double click` · `right click` | 在当前指针位置点击。先放好鼠标，再按回车提交。 |
| `switch apps` | Mac 发送 Command+Tab，Windows 和 Linux 发送 Alt+Tab。 |

## 浏览器

| 指令 | 结果 |
| --- | --- |
| `new tab` · `reopen closed tab` | 新建标签页或恢复最近关闭的标签页。 |
| `next tab` · `previous tab` · `switch to tab 3` · `last tab` | 切换标签页。数字 1–8 按位置选择，多数浏览器用 9 选择最后一个。 |
| `go back` · `go forward` | 在浏览历史中后退或前进。 |
| `address bar` · `find on page` | 聚焦地址栏或在页面中查找。 |
| `zoom in` · `zoom out` · `reset zoom` | 放大、缩小或恢复默认缩放。 |

## 文字编辑

先聚焦空白文档。指令使用当前应用的快捷键。同一快捷键在浏览器和文字处理软件中可能产生不同效果。

| 指令 | 结果 |
| --- | --- |
| `start of line` · `end of line` | 移动到行首或行尾。 |
| `select previous word` · `select next word` | 向前或向后扩展一个词的选区。 |
| `select to the start of the line` · `select to the end of the line` | 从光标选到行首或行尾。 |
| `select all` · `copy selection` | 全选或将选区复制到剪贴板。 |
| `bold the selection` · `italicize the selection` · `underline the selection` | 在支持的编辑器里切换粗体、斜体或下划线。 |
| `type Hello, world!` | 输入第一个空格之后的文字。以 `type` 开头可保留原文。 |
| `press primary+a` | Mac 发送 Command+A，Windows 和 Linux 发送 Ctrl+A。还支持 `ctrl`、`alt`、`shift` 和 `meta`。 |

## 手柄与指针漂移

在 **设置 → 偏好设置 → 执行模式** 中选择模式。默认使用自主执行，保留已有选择。跳过连接设置时也可使用。

| 设置 | 行为 |
| --- | --- |
| 自主执行 | 忽略短暂误触和单纯的输入栏聚焦。大幅或持续移动鼠标、点击或键盘输入会暂停任务。 |
| 智能接管 | 误触后指针稳定 225 毫秒即可继续。偏移达到 120 个逻辑像素或持续明显移动 300 毫秒会暂停。拖拽和按住修饰键时仍使用 5 像素限制。 |
| Sensitive | 执行时移动超过 5 个逻辑像素或等待模型时超过 6 个逻辑像素会暂停。 |
| Standard | 允许最多 10 个逻辑像素的移动。 |
| Controller | 执行时最多允许 16 个逻辑像素。等待模型时可跟随每秒最多 25 个像素的缓慢漂移，偏离起点超过 64 个像素时停止。 |

保持摇杆静止，在长页面上尝试 `scroll down`，再尝试语音。手柄模式下，较大移动或聚焦悬浮栏仍会暂停操作。可从托盘选择 **Stop** 结束会话。Windows 检测输入时忽略手柄按钮状态，但映射到键盘的按键仍算键盘输入。

## 屏幕操作

| 指令 | 结果 |
| --- | --- |
| `label Look here` | 显示临时标注，原样使用 `label` 后的文字。 |
| `screenshot` · `take a screenshot` | 将主屏幕图像复制到剪贴板，覆盖原有内容。 |
| `record 3` | 将无声 WebM 文件保存到影片或视频目录。支持 1–15 秒。 |

若输入进入错误窗口，请停止操作，重新聚焦后尝试单个快捷键。检查 **Settings → Permissions** 中的截图和桌面控制权限。Windows 目标应用应以普通权限运行。Linux 请检查[桌面工具和快捷键](linux_zh.md)。

[支持的短语](../app/shortcuts.js) · [匹配和限制](../app/commands.js) · [测试](../test/shortcuts.test.js)

## 目标核验

在支持控件匹配的路径中，打开带 Search 按钮的窗口并输入 **point to the Search button**。找到唯一匹配且位置可核实时，客户端会在本地标注。部分连接支持通过本地 Whisper 精确匹配。查找失败时模型仍可能收到截图。先停止已有的实时共享。

指令语言为自动或中文时，可尝试 **指出静音按钮** 或 **指出靜音按鈕**，名称必须匹配辅助功能标签。若查找失败，Ollama 和 Studio 可以返回标注坐标。客户端会拒绝这类指示位置请求中的点击动作。

- **Mac** 使用辅助功能，请在隐私与安全性中授权。
- **Windows** 的控件模式使用系统 PowerShell 和 UI Automation。系统限制、管理员窗口或应用响应缓慢可能导致匹配失败。Windows Pilot 视觉任务使用截图。
- **Linux** 在正常缩放的 X11 上使用 AT-SPI，需要系统 Python 3、D-Bus 和 Xlib。Debian 或 Ubuntu 可使用 `python3-dbus` 和 `python3-xlib`。Hyprland 使用截图和指针。

当模型在前台窗口点击受支持按钮的中心时，控件模式可在确认后直接调用按钮，鼠标保持原位。窗口切换或控件移动可能取消操作。此功能不能控制无关后台应用。

### 操作确认

DeepSeek 和 OpenAI 官方视觉模式在控制状态下自动执行常规输入。标记的删除和已知删除快捷键需要确认。详见 [macOS 视觉控制](vision_zh.md) 和 [Windows 指南](windows_zh.md)。

出现确认面板时，请核对拟输入内容和当前应用。**Allow once** 仅适用于本次操作。面板快捷键仅在显示期间有效。取消、停止、等待面板关闭或在支持全局快捷键的平台按 Esc 均可取消。原生按钮按下结果不明确时，客户端会停止以防重复点击。

DeepSeek 和 OpenAI 官方视觉模式每批操作后都会在下一次请求中发送新截图，即使画面没有变化。模型据此判断进度。任务间不会发送画面。

其他支持变化检查的连接会在输入后核对画面。若画面未变化，客户端会再次采样、跳过依赖步骤并请模型检查新图。仅凭图像变化无法确认付款或保存成功，请在应用中核实。

**Settings → Preferences** 中可选择共享控件名称，帮助区分相似目标。启用前请阅读[共享范围](../SECURITY_zh.md#前台窗口控件)。
