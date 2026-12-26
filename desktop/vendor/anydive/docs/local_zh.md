# 在本机运行 AnyDive

[English](local.md) · **简体中文**

没有云端账号时，可用 **Ollama 和 Whisper** 执行滚动或指示按钮位置。如果已安装 **MonstarX Studio**，也可直接在其中加载视觉模型。针对持续变化的画面提问可尝试 **MiniCPM Live**。

模型下载后，这三条路径都可断网运行，无需 API 密钥或按分钟付费。本地服务与 AnyDive 独立运行。软件下载和源代码入口见[英文指南](local.md)。

## Ollama

1. 安装 Ollama，禁用云端功能并在本机启动。
2. 运行 `ollama pull qwen3-vl:2b-instruct`。
3. 在 **Settings → Connection** 中选择 **Ollama** 和已安装的模型并保存。通话控件可见时尝试 `point to the mute button`。该请求用于绘制标注，不会按猜测坐标点击。

发送图片前，客户端会检查本机模型的元数据和视觉能力。纯文字模型、云端标签和指向远程模型的别名均不适用。需要语音时可按下文添加 Whisper。

## MonstarX Studio

1. 在 Mac 或 Windows 中启动 Studio，加载可接收图片的模型并关闭网络共享。
2. 保持本机 API 端口为 `8080`。在 AnyDive 中选择 **MonstarX Studio**，刷新并核对模型列表。在 Studio 切换模型后请再次刷新。
3. 保存并在使用示例数据的窗口尝试 `highlight the Save button`。

内存足够时，可让 Qwen4 常驻内存以缩短响应时间。支持的源码版本可使用 10 GB 节省内存预设和兼容的 Qwen4 权重读取截图，响应可能较慢。5 GB 预设只支持文本。Studio 0.6.0 处理图像时请关闭节省内存选项。

## 用 Whisper 启用语音

[Studio 源码](local.md#add-voice-with-whisper)提供两个可选服务，可直接在终端运行，无需安装 Studio 桌面版。这些工具独立于 Studio 0.6.0 的下载包。准备 Node.js 22.18 以上的 22 系列或 Node.js 24、CMake、C++ 工具链、curl 和 tar。Windows 和 Linux 上的辅助工具仍属实验性支持。

按英文指南中的 `git clone` 命令获取源码后执行以下命令。

```sh
cd monstarx-studio
npm run setup:opensky -- whisper
npm run opensky -- whisper
```

安装脚本构建 whisper.cpp，下载多语言 `base` 模型（148 MB）。如已有 `base.en`，先停止服务、更新 Studio 源码并重新安装。英语模型会保留，下次启动使用多语言模型。

使用较大的 `small` 模型（488 MB）时，在启动前执行 `npm run setup:opensky -- whisper --small`。移除 `--small` 后再次运行安装脚本即可切回。

保持服务运行。在 **Settings → Connection** 中选择 Ollama、MonstarX Studio、Vercel AI Gateway 或 OpenAI-compatible API。使用 ChatGPT 时开启 **Use local Whisper for voice**。单击 **Refresh** 并确认显示 **Whisper ready**。短指令可指定语言，也可选择自动检测。若 Whisper 不支持所选语言，可改用文字或支持该语言的服务商。

允许使用麦克风，在测试窗口尝试 “scroll down”。Ollama 和 Studio 将视觉任务发给本机模型。Vercel AI Gateway 会把转写和截图发给 Vercel 及所选服务商。[兼容 API](../SECURITY_zh.md#自定义网关)会将它们发到配置的地址。

Whisper 可能听错。语音识别后可能立即触发点击或输入。请留在键盘旁，使用 **Stop** 结束监听。

### 配合 ChatGPT 订阅使用

通过 Codex 登录，选择视觉模型。启用本地 Whisper 后，模型无需原生音频支持，也无需 Ollama 或本地视觉模型。保存并开启监听，尝试 “scroll down”、“a little more” 或 “new tab”。本地快捷指令不会发送截图。询问 “what does this error mean?” 时，ChatGPT 会收到转写和截图，适用订阅计划的限制。

停顿时 Whisper 可提前转写短指令。若继续说话，客户端会丢弃本次尝试。按 Esc 停止。服务离线时仍可打字，重启并刷新后可恢复语音。更改语音设置会清除启动时自动监听的选择。

## MiniCPM Live

MiniCPM-o 4.5 可同时接收麦克风音频与图片，无需 Whisper、Ollama 或第二个模型。此实验性连接只返回文字，回复不能触发点击或输入。你仍可手动提交[本地指令](commands_zh.md)。

在上述 Studio 源码目录运行以下命令。

```sh
npm run setup:opensky -- minicpm
npm run opensky -- minicpm --memory-saver
```

模型文件共约 6.8 GB，构建还需要额外空间。若希望多次连接之间保留模型，可省略 `--memory-saver`。支持的 Studio 源码版本还可在 **Settings → Advanced → Opensky** 中加载和卸载两个服务。每个服务只选一种启动方式。

在 AnyDive 中选择 **MiniCPM Live** 并开始监听。切换窗口时可问 “What color is the button now?”。即使保持安静，客户端也会每次发送一秒音频和一张 JPEG。**Stop** 结束会话，节省内存模式下还会释放模型。完成后按 Ctrl+C 停止终端中的服务。

## 本地服务与隐私

| 服务 | 默认回环端口 | 客户端端口变量 |
| --- | --- | --- |
| Ollama | 11434 | `ANYDIVE_OLLAMA_PORT` |
| MonstarX Studio | 8080 | `ANYDIVE_STUDIO_PORT` |
| Whisper | 8178 | `ANYDIVE_WHISPER_PORT` |
| MiniCPM | 9060 | `ANYDIVE_MINICPM_PORT` |

这些变量仅修改客户端端口。只连接可信服务。回环连接使流量留在本机，但其他程序仍可能冒充服务。客户端拒绝重定向，并要求使用 Studio 受限版 MiniCPM。此服务会使用临时媒体文件，异常退出后可能残留。共享敏感窗口前请阅读[隐私说明](../SECURITY_zh.md)。

模型列表为空时请启动服务并刷新连接。出现 **Text only** 时请检查 Whisper。MiniCPM 首次连接时请卸载其他大模型并等待权重加载。本地路径不会自动切换到云端服务。
