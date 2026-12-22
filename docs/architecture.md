# 项目结构

## 执行边界

- `QueryEngine` 负责生命周期。混入类通过生成的 `EngineState` 共享声明。[运行状态](runtime-state.md)说明 `ToolContext` 对引擎属性的实时访问、只读视图与扩展槽。检查点显式选择需要恢复的状态。单个引擎的阈值由 [RuntimePolicy](runtime-policy.md) 配置。
- 请求视图只对当前请求有效。解析、参数校验、钩子和授权后，`tool_publication` 确认执行意图，再次检查授权范围和工具身份。工具运行期间不持有发布锁。只读调用可以合并同批确认。
- [ToolResult](tool-results.md) 表示处理程序的实际结局。`context/tool_results.py` 负责模型内容、归档和媒体。回执保留执行与交付两个状态。桌面活动和 CLI 只读取允许展示的字段。
- [持久化](persistence.md)将当前任务的恢复证据与活动列表的展示区分开。保存结果和清除执行意图共享一次确认。失败时恢复内存视图，已开始且影响不确定的写操作需要重新授权。快照与增量日志按同一版本恢复。

[工具接口](tool-interface.md)由 `core/tool_catalog.py` 决定可见性，`core/tool_names.py` 与 `core/command_contract.py` 生成请求视图并解析回调，`core/tool_execution.py` 按内部 ID 授权和调度。`core/tool_feedback.py` 管理任务内纠错，`context/delivery.py` 提取交付证据，`observability/metrics.py` 汇总数值事件。

```text
xuloom/
  main.py             CLI 与终端交互主循环入口
  terminal_tui.py     交互式终端状态栏、流式渲染、欢迎屏与命令面板
  terminal_commands.py 交互式斜杠命令（会话、计划、审查、模型、历史等）分发
  core/               引擎循环、配置、消息、会话与生命周期钩子
    engine.py         QueryEngine：构造、连接切换、生命周期与公开入口
    engine_config.py  EngineConfig：全部构造参数与环境变量默认值
    engine_parts/     组成 QueryEngine 的职责模块（见下文）
  desktop/            桌面 JSON-lines RPC（`bridge.py` + `bridge_protocol_rpc.py` / `bridge_workspace_rpc.py`）、审批和任务生命周期
  context/            提示词、附件、文件状态与工具结果
  memory/             上下文压缩、Token 估计和会话记忆
  tools/              文件、命令、规划、网页和浏览器等工具
  models/             ModelAdapter 接口、注册表与内置 openai/anthropic 适配器
  plugins/            插件加载、启用列表、PluginAPI 与内置插件清单
  media/              内置插件 media：生成工具、CLI 命令与桌面 RPC，全部经 PluginAPI 注册
  skills/             Skill 发现、校验、资源访问和加载
  agents/             子代理定义、执行、后台任务与团队协调
  protocols/          MCP 配置/市场/连接，以及 LSP 管理
  security/           审批、工作区路由、Windows LPAC 系统隔离与凭据保护
  features/           浏览器、规划及可选的领域能力与兼容状态
  utils/              Shell 任务、VCR 和结果压缩等辅助代码
desktop/
  electron/           窗口、IPC、引擎进程和运行时选择
  src/                React 工作台
  scripts/            开发服务、运行时准备和 Windows 打包
  tests/              界面状态与隐藏 Electron 端到端测试
tests/                Python 单元/集成测试和本地协议测试服务
examples/             可导入的 Skill 与代理示例
docs/                 使用与开发文档
```

## QueryEngine 的组成

`QueryEngine` 由 `xuloom/core/engine_parts/` 中的职责模块组合而成，每个模块只负责一类状态：

| 模块 | 职责 |
|---|---|
| `loop.py` | 回合循环。`_run_loop` 只做编排，阶段方法分别是 `_begin_run`（门禁、Skill、用户消息、恢复）、`_drain_inbound_messages`、`_build_turn_request`、`_run_tool_phase`、`_finish_turn` |
| `sampling.py` | 一次模型请求：原生流式或适配器响应、fallback 判断、VCR 回放事件、输出上限 |
| `usage.py` | token 用量、请求费用、输出预算和任务花费上限 |
| `recovery.py` | 回合失败的处理：`_handle_turn_exception`、`_recover_max_tokens`、`_repair_tool_protocol`、`_recover_context_overflow`、未完成工具回合的回滚 |
| `tools.py` | 工具注册、能力事件、并发批次、Hook 调用、子代理收尾 |
| `messages.py` | 与供应商无关的消息整形和历史清理 |
| `context.py` | 压缩边界、提示缓存、附件、记忆文件 |
| `persistence.py` | 会话加载、元数据、保存、父子状态传递 |
| `reasoning.py` | 思考/推理配置 |
| `modes.py` | 协作、Plan、Coordinator 模式和 Ultraplan |
| `auto_commit.py` | Git 自动提交提案与单文件撤销 |
| `status.py` | CLI/桌面使用的运行状态摘要 |

混入类共用的属性和方法签名声明在 `xuloom/core/engine_state.py` 的 `EngineState` 中（由 `scripts/gen_engine_state.py` 生成，运行时为空类），供 mypy 检查每个混入类；见[开发文档](development.md)的“类型检查覆盖范围”。

内置工具集合在 `xuloom/tools/builtin.py`（`default_tools()` 与 `LATENT_TOOL_NAMES`）。阶段方法以 `_` 开头，属于内部实现，可以随版本调整。

## 一次桌面任务

React → 受限 Electron IPC → 项目会话的引擎进程 → QueryEngine → 模型/工具循环。
引擎把流式文本、工具状态和审批请求以事件返回界面。审批会等待用户响应。
桌面没有直接解析终端输出，也没有向渲染进程开放 Node.js。

CLI 直接使用 QueryEngine。Windows 便携包通过内置 Python 的隔离模式启动引擎，
源码开发模式使用开发环境。各 MCP 连接有独立的异步生命周期，连接失败彼此隔离。

## 配置与产物

| 位置 | 数据 |
|---|---|
| `~/.xuloom/config.json` | 模型连接和用户配置 |
| `<用户数据>/Xuloom/history/<工作目录标识>/` | CLI/桌面共用的会话、索引、子代理和工具输出；Linux 目录名为 `xuloom` |
| `<用户数据>/Xuloom/session-locks/` | 跨进程写者锁；标记文件长期保留，占用随操作系统文件句柄释放 |
| `<项目>/.xuloom/capabilities.json` | 导入的 Skill/Subagent 配置目录 |
| `<项目>/mcp_servers.json` | 项目 MCP 服务与凭据 |
| `<用户数据>/Xuloom/workbench.json` | 桌面项目列表、会话关联与界面设置 |
| `desktop/dist/` | 前端编译结果 |
| `desktop/build/python/` | 打包用的内置 Python 与依赖 |
| `desktop/release/` | Windows 便携应用 |
| `desktop/test-results/` | 隐藏窗口验收截图与测试记录 |

模型配置、会话和构建产物均不进入源码版本控制。

### 主会话快照与增量日志

`sessions/<id>.json` 是唯一提交入口。首次保存、小会话和子代理仍使用完整 JSON。主会话完整快照达到 1 MiB 后，下一次小改动会把原文件硬链接为同目录的 `<id>.json.snapshot`。不支持硬链接时使用校验过的流式复制。随后原子替换主文件，写入版本号、最新元数据和有序消息增量。每条增量记录保留的消息数和替换后的尾部，支持追加、回退、嵌套编辑和只改元数据。

每次提交会重写有上限的日志文件。上次完整快照后的第 32 次提交会重新生成完整快照。日志接近 1 MiB 或原快照一半、没有可复用的消息前缀时会提前合并。新快照发布成功后才移除旧副本。中断时以主文件为准，完整主文件旁残留的副本不会被重放。没有定时后台任务，空闲会话不产生写入。

写者沿用操作系统租约与主文件内容哈希检查，只缓存一个大型会话的独立消息树。每次提交仍会逐项检查共同前缀，检测原地修改。快照文件的标识、大小或时间戳变化时会重新核对哈希。冷加载校验日志、快照哈希、连续版本、裁剪范围和最终长度。校验失败会阻止恢复和覆盖。读取和快照轮换相撞时会重读主文件。快照与日志均为本地明文，校验用于发现损坏，不提供身份认证。

大文件冷加载优先直接从 UTF-8 字节解析，只为可变容器创建独立副本。基线每条消息额外使用一个字节记录是否包含数字或布尔值，普通文本消息直接比较容器，数值消息仍逐项核对类型及正负零。完整快照合并分批编码，每批最多 32 条消息。批次写入同一临时文件并累计哈希，全部写入并刷盘后才替换主文件。单条超大消息和元数据仍会独立占用编码内存。

使用 `SessionManager.load_session_state()` 或只读的 `session_journal.read_checkpoint()` 获取完整历史。列表可直接读取主文件中的元数据和标题。分支、迁移与备份还原会先还原消息再调整路径。手工搬运时应暂停写入并一起保留两个文件。旧版能读取完整 JSON，遇到日志格式无法恢复，因此不同入口应一起升级。

## 产品边界

Core 与 Full 共享 QueryEngine；`xuloom/editions.json` 是 CLI、引擎和 Electron 的默认能力清单。Core 的入口先选择独立路径，工具按清单延迟加载，前端构建排除高级页面；插件仍通过同一公开接口显式扩展。详见 [Core](core.md)。
