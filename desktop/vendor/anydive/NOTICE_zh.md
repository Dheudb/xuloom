# AnyDive 0.1.0

[English](NOTICE.md) · **简体中文**

AnyDive 独立改编自两个采用 MIT 许可的项目。完整版权声明和授权条款见 [LICENSE](LICENSE)。原始项目链接和英文声明见 [NOTICE.md](NOTICE.md)。

| 源代码版本 | 使用范围 |
| --- | --- |
| Opensky · 02b34a4 | Electron 外壳、桌面适配器、服务商连接、本地化、控件确认、测试、文档及打包。Copyright (c) 2026 Saad Kamal and Opensky contributors. |
| Freefall · e927745 | 将部分算法从 Python 移植到 JavaScript。Copyright (c) 2026 Freefall contributors. |

## Freefall 改编范围

- `src/freefall/safety/gate.py` 对应 `app/freefall/safety.js` 和 `plan.js`。将部分命令行输入检查、组合键、文字检查及试运行判断应用于桌面动作。未包含原始的模型风险评分和按键保持状态机。
- `src/freefall/capture/gate.py` 对应 `app/freefall/change.js` 和 `app/gemini.js`。用平均绝对差比较 96 × 60 灰度缩略图。Electron 负责解码图像。字节相同的帧仍采用 Opensky 的快速判断。
- `src/freefall/brain/loop.py` 对应 `app/controls/guard.js`。将重复轮次保护应用于画面变化很小的单步操作，保留精确匹配的重试保护和确认时的画面比较。
- `src/freefall/redact.py` 对应 `app/freefall/redact.js`。限制扫描范围并遮盖模型错误中的常见凭据。
- `src/freefall/instant.py` 对应 `app/commands.js`。支持明确的滚动格数和重复距离，已完成的本地滚动记录在 15 秒后过期。

AnyDive 使用自己的应用标识、设置目录和图标，未沿用上游发布源和签名身份。本地服务协议字段与 Opensky 兼容。未设置相应的 `ANYDIVE_*` 变量时，桌面客户端接受旧版环境设置。

macOS 打包步骤在签名前会清理暂存副本中 Tesseract WebAssembly 模块和 Koffi 原生模块的用户构建路径，已安装的依赖保持原样。
