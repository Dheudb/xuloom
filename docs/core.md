# Xuloom Core

Core 是与完整版共存的简洁 Harness 产品，共用引擎与公开接口，不维护第二套执行循环。

## 使用

Windows Core 包解压后运行 `XuloomCore.exe`。双击该目录的 `Install-CLI.cmd`，重新打开终端后运行 `xuloom-core`；它不会替换完整版的 `xuloom` 命令。移除 Core 命令使用 Core 目录里的 `Uninstall-CLI.cmd`，不会删除历史。

源码安装同时提供两个命令；开发时可用 `python -m xuloom.core_entry`。桌面开发运行前构建前端，再设置 `XULOOM_EDITION=core` 启动 Electron。

| 内容 | Core 默认行为 |
| --- | --- |
| 基本工具 | 命令、文件读写修改、grep、glob、向用户提问均直接暴露；其他能力仍可按需发现 |
| 协作 | Solo 或 Auto；普通本地原生子代理，默认并发 4，沿用消息、等待、取消与恢复 |
| 模型 | 共享模型连接、推理强度、上下文管理、计价与权限接口 |
| 扩展 | 自定义工具、ModelAdapter、Hook、显式启用的用户插件、Skills、MCP |
| 桌面 | 会话、文件预览、附件、上下文侧栏、费用与扩展设置 |
| 未内置 | 媒体生成、Scaling、SSH、外部 Agent 执行器、Ultra、流水线、定时与持续目标、Computer Use、浏览器捕获 |
| 网络检索 | 不内置通用网页搜索工具；需要时通过 MCP、Skill 或自定义工具接入 |

图片/PDF 等输入和文件预览仍可用；媒体生成不是输入附件。Core 不默认附带工作流 Skills，不增加默认监督模型或额外模型请求。Auto 直接声明 `Agent`，已有子代理时暴露管理入口，有有效 Skill 时声明 `Skill`。两版共用[模型工具接口](tool-interface.md)。Auto 的并发上限不是必须启动的数量，任务是否需要协作仍由模型判断。

## 配置与完整版隔离

- 配置：`~/.xuloom-core`；插件：该目录下的 `plugins`。
- Windows 历史/工作区：`%LOCALAPPDATA%/XuloomCore`；窗口状态：`%APPDATA%/XuloomCore`。
- macOS 历史/工作区：`~/Library/Application Support/XuloomCore`；Linux 历史/工作区：`$XDG_DATA_HOME/xuloom-core`（默认 `~/.local/share/xuloom-core`），CLI 与桌面端共用同一路径规则。
- Core 首次使用需要配置自己的模型连接；不会自动复制完整版凭据。
- Core 不抢占完整版的 `xuloom://` 系统协议注册；在 Core 内通过粘贴链接打开自己的历史。
- 显式设置 `XULOOM_CONFIG_DIR`、`XULOOM_DATA_DIR` 或 `XULOOM_USER_DATA` 会覆盖产品默认路径；只有主动设置相同路径时才会共享。
- 可移植的 `.agents` / `.claude` Skills 目录仍可发现；Xuloom 自有能力设置使用项目 `.xuloom-core/capabilities.json`。

## 公开接口

```python
from xuloom import EngineConfig, QueryEngine, tool

@tool
def square(value: int) -> int:
    """Return the square of a number."""
    return value * value

engine = QueryEngine(EngineConfig(edition="core", extra_tools=[square]))
# 模型、权限、事件、停止、保存恢复接口与完整版一致。
# 用完 await engine.aclose()。
```

`EngineConfig(edition="core")` 选择工具与协作默认值；Python 宿主仍负责自己的数据路径和生命周期。`xuloom-core` 和 Core 桌面入口才会在启动时选择独立产品路径。扩展是可信本机代码，Core 的能力裁剪不是隔离不可信插件的安全沙箱。

## 构建与验证

先提交源码并运行 `scripts/check_local.py`，获得与干净提交绑定的本地回归凭据。用 `VITE_XULOOM_EDITION=core npm run build` 生成独立 `dist-core`；模块清单必须排除高级功能页。然后运行：

```powershell
python desktop/scripts/build-core.py --base-archive desktop/release/Xuloom-v0.2.15-windows-x64.zip --validation-receipt desktop/build/core-local-validation.json
```

构建复用经过验证的 Windows 运行时，换入当前源码包和 Core 前端，移除媒体、Scaling、Computer Use、维护功能及内置 Skills 的 Python 包。输出独立目录，拒绝覆盖已有 Core 安装，保持原 Full 安装不变。Electron、Python 和基础文件预览依赖仍然保留；Core 首先减少默认能力与初始化开销，并不保证安装体积接近纯终端产品。

验收使用本地模拟模型和隐藏 Electron 窗口；不能据此推断真实模型任务成功率或跨平台成品已通过。

已安装 Core 的后续更新使用 `stage-update.py --package-directory desktop/release/XuloomCore-win32-x64` 暂存资源，再用 `update-existing.ps1` 等待该安装正常退出后替换；保留 Core 裁剪、原启动路径与回退资源，拒绝 Full/Core 交叉更新。
