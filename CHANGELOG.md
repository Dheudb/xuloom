# 更新日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。1.0 之前的次版本可能包含不兼容变更，均在下面注明。v0.1.40 及更早版本的说明见 [GitHub Releases](https://github.com/Dheudb/xuloom/releases) 与 [历史记录](docs/history/README.md)。

## [未发布]

### Xuloom Core（独立产品预览）
- 新增与完整版共存的 `xuloom-core` 和 `XuloomCore.exe`，CLI / 桌面使用同一能力配置和独立配置、历史、命令入口。
- 保留普通原生子代理、工具、Skills、MCP 与公开扩展接口；默认并发 4，不内置媒体、Scaling、SSH、Ultra、流水线等高级功能。
- 按产品延迟导入工具与插件，Core 前端排除高级功能页，完整版默认能力保持不变。无新增依赖或默认模型调用。

### 修复与工程优化
- v0.2.19 本地候选：会话恢复失败回滚原会话、管理器和写入锁，全部恢复完成后才写回计划并取消旧记忆任务；模型与公开配置同步，显式能力声明只从同一账户解析新模型，无法确认时拒绝切换；空的推理覆盖设置正确清除旧值。新增隔离故障回归，无新增依赖、持久状态或默认提示词。
- v0.2.18 本地候选：取消覆盖空闲回合的所属命令，加载会话前拒绝活跃命令；Stop Hook 最多两次修正，计划流程耗尽提醒后不再误报完成；模型切换保存失败恢复原运行状态，普通会话清除旧侧边聊天关联。补充本地故障回归与中英反馈，不增加依赖或默认提示词。
- 全仓复核修复：glob 改为无指数回溯的状态匹配并允许遍历取消；结构化输出最多两次修正，耗尽后明确失败并保留结果；计划模式子代理不再被要求调用被禁用的结束工具。
- 统一自定义配置目录中的模型、价格和插件路径，不自动导入其他配置；模型适配器文本补全及转换保留指令角色。同步自定义协议的桌面配置说明与中英错误反馈。
- 本地构建版本升为 0.2.17；Full/Core 共用资源更新事务，校验产品身份并保留各自原 EXE 路径、裁剪和回退，源码与成品记录同一验证提交。
- 复核补充：glob 显式匹配 `.github`、`.env.*` 等路径时保留开头的点，只移除 `./` 路径前缀，避免漏匹配或误返回非隐藏同名文件；限制模式长度和花括号展开数量，避免短输入造成指数级内存和计算开销。
- 修复 `glob_tool` 返回字面量 `\n` 而非换行符、不支持递归通配符（如 `**/*.py`、`src/**/*.ts`）与花括号扩展、带 `pattern` 时混入无关目录项及未按修改时间排序的问题。
- 修复 `grep_tool` 在 Windows 绝对路径（含盘符冒号）下提取文件名失效导致 `mtime` 排序失灵，以及开启 `-C/-A/-B` 上下文时逐行排序导致 `--` 分隔符置顶和上下文错位的问题；将 `GrepToolInput` 迁移至 Pydantic V2 `ConfigDict` 消除弃用警告。
- 对齐 `Xuloom Core` 在 Windows、macOS（`Application Support/XuloomCore`）和 Linux（支持 `$XDG_DATA_HOME/xuloom-core`）下 CLI 与桌面端的数据目录规则；为 `xuloom/__main__.py` 补齐 `if __name__ == "__main__":` 入口保护。
- 补齐 `command_tool` 在 Plan 模式工具过滤（`PLAN_MODE_BLOCKED_TOOLS`）、同批取消（`SIBLING_CANCEL_TOOLS`）、上下文微压缩与步骤统计中的覆盖，同步更新 README 与 Hook 文档中的命令拦截示例；`XuloomServer` 按当前产品版本（Full / Core）校验允许的 `collaboration_mode`。
- CI 与构建：`ci.yml` 增加桌面端单元测试、`i18n:check`、Full/Core 前端构建及 `xuloom-core --help` 校验；修复 `desktop.yml` 成品回归中 `test:shutdown` 漏传 `XULOOM_TEST_EXECUTABLE` 的问题；同步 `build-core.py` 的前端排除模块校验清单，并通过 Vite 代码分包消除 `> 500 kB` 单包告警。
- 结构拆分与类型检查：将 `xuloom/desktop/bridge.py` 拆出 `bridge_protocol_rpc.py` 与 `bridge_workspace_rpc.py`，将 `xuloom/main.py` 拆出 `terminal_tui.py` 与 `terminal_commands.py`，将 `desktop/src/App.tsx` 拆出 `WorkbenchWelcome.tsx`、`WorkbenchComposer.tsx` 与 `WorkbenchDialogs.tsx`；规范化 `tests/` 模块间导入以支持单模块直接运行，并将 `mypy` 检查范围从 46 个源文件扩大至 89 个源文件。

## [0.2.15] - 2026-11-27

### CLI 日常入口对齐
- 新增 `/media` 分类选择、模型增删改、直接生成及已有任务控制；脚本支持 `media generate` 和 `remove-model`。复用媒体插件的审批、下载校验和持久回执，不调用聊天模型，未知提交不自动重试。
- 新增 `/attach` 添加、查看和移除下一条消息附件，以及本地 `exec --attach`；复用桌面附件副本、大小校验、视觉输入和历史格式，恢复任务不能替换附件。
- `/mode`、`/permissions`、`/sandbox` 支持交互选择和直接切换；权限使用桌面共用会话索引，回到 ask 清除记忆授权；活动任务阻止切换，隔离不可用时拒绝，设置保存失败回退。
- 保持默认提示词与无附件请求路径不变，不新增依赖或默认模型请求，未接入 pVisor。验收仅使用本地模拟服务。
- 修正交互帮助将模式、权限和隔离选项当作 Rich 样式而隐藏的问题，实际 CLI 回归覆盖选项显示。

## [0.2.14] - 2026-11-25

### 新增
- CLI `/model` 默认显示已保存 API 和模型列表，复用地址、Key、网络和推理配置；与 `/model use` 共用切换逻辑，按连接区分同名模型并保存会话选择，保留手动配置入口，选择过程不调用模型。
- Windows 桌面包附带 `Install-CLI.cmd` / `Uninstall-CLI.cmd`：可将内置 Python 注册为用户级 `xuloom` 命令，无管理员权限、额外依赖或 Conda 修改；保留调用目录、参数和退出码，支持重复安装与移除入口，配置和历史继续共用。

## [0.2.13] - 2026-11-25

### 新增
- 原生人民币计价：每个模型可选 USD / CNY，CLI、桌面回复和上下文面板分别显示原币小计；美元字段保留兼容，不混算币种、不自动换汇。
- 人民币任务预算 `max_cost_cny` / `XULOOM_MAX_COST_CNY`，与美元预算独立检查；压缩、子代理、会话恢复和设置备份沿用同一费用记录，无新增依赖、默认 Prompt 或模型请求。

## [0.2.12] - 2026-11-20

### 修复
- HTTP 999 归为不可自动重试的访问受限，明确正文未读取及后续可访问来源／用户提供内容入口；不自动开启浏览器、换代理或据状态码推断人物身份。仅 500–599 归入可重试服务端状态，其他非标准状态不再误判。

## [0.2.11] - 2026-11-19

### 修复
- 内置搜索和网页读取独立于模型 API 线路，默认识别执行主机的系统／环境代理；按网站记住可用路线，在断连、超时或代理故障时有界换线，保留 NO_PROXY 和显式网页直连配置。
- 网页读取保留原始链接目标、最终地址及跳转记录；区分 403、404、429 和 451，不通过反复换线重试网站拒绝，不据 451 确认页面或人物身份。取消、总时限、5 MB 大小上限和密钥隔离继续生效。

## [0.2.10] - 2026-11-17

### 修复
- 已下载的生成图片直接显示在主对话和侧聊中，点击缩略图放大；重启后复用本地文件，不重复生成。沿用会话文件读取权限，不增加默认 Prompt、依赖或模型请求。

## [0.2.9] - 2026-11-17

### 修复
- 引用块中的 `$skill` 不再被当作显式 Skill 调用；修正依赖锁文件中被应用版本替换误改的 inline-style-parser 版本，保持实际依赖不变。

### 新增
- 聊天及文本文件预览选区菜单：添加到当前草稿，或围绕原文打开独立侧聊；引用保留来源，不自动发送。
- 侧聊沿用父会话模型及推理设置，独立历史、费用、停止与草稿恢复；主任务继续运行。默认 Solo、请求批准，不修改普通新会话偏好，不复制父任务的执行状态。
- 本机与已更新的 SSH 端复用同一会话接口；未增加默认 Prompt、常驻模型请求或依赖。暂不包含网页、PDF、图片区域标注。


## [0.2.8] - 2026-11-17

### 修复
- 补齐 MiniMax 图片返回的确切 OSS 下载域名，仅对 MiniMax 官方连接的 HTTPS 默认端口生效；已生成图片可按原任务恢复下载，不重复生成。

## [0.2.7] - 2026-11-17

### 新增
- MiniMax 原生 H3 视频与同步语音适配：仍只需填写 API、Key 和模型；沿用媒体任务回执与 CLI／桌面接口，不增加 Prompt 或依赖。
- 视频只提交一次、按原任务查询并下载；语音完整 hex 响应保存后解码 WAV，可在本地保存失败后继续。
- 明确当前 768P、参考图片、语音长度和安全取消边界；未自动开通供应商权限或发起真实生成。

### 修复
- 明确的 HTTP 402 拒绝不再标为提交结果未知；HTTP 200 的 MiniMax 错误码也不会显示生成成功。
- 继承输出管道的测试子进程不再占用临时工作目录，避免 Windows 清理目录时的偶发失败；保留输出截断断言。

## [0.2.6] - 2026-11-17

### 修复
- ODT 表格显示、含图片 ODS 读取、Word 大表分页及 CSV 长单元格解析；预览上限明确提示。
- 计价可按连接设置，同名模型不再只能共用价格；主模型、压缩及子代理共用任务预算。
- 桌面可选择已启用插件提供的模型适配器，配置保留自定义协议，环境模型不会误用 Anthropic 默认值。
- Ultra 能力文档与现有执行路径统一。

### 新增
- 按需维护入口与 CLI：数据备份、校验、退出后恢复、设置导入、只含允许字段的诊断导出。恢复保留旧数据，不自动重放任务；外部项目及扩展代码需另行保存。
- Windows 完整 ZIP 校验更新与上一版本回退；用户从同一 Release 下载 ZIP 和 SHA256SUMS.txt，正常退出后替换原安装目录。尚无数字签名与后台自动下载。
- 不新增模型提示词、默认监督模型或远端模型请求。

## [0.2.5] - 2026-11-17

### 新增
- 侧栏支持 PDF/SVG/XPS/电子书的逐页预览与缩放、TIFF/ICO/AVIF 图片，以及 DOCX/XLSX/PPTX 和 OpenDocument 的内容视图。
- CSV/TSV 表格、JSON/XML 格式化文本、YAML、Notebook 保存内容、RTF 正文和 ZIP 目录预览支持分页。办公文档按工作表或幻灯片切换。
- 本地与 SSH 使用相同的只读预览接口，按会话验证路径和文件版本，保留文本文件的源码及差异入口。

### 修复
- 文本预览支持带 BOM 的 UTF-16/UTF-32 及常见文本格式的 GB18030，避免中文表格被误判为二进制。

## [0.2.4] - 2026-11-16

### 新增
- Scaling 可以用自然语言写完成标准（桌面“完成标准”，CLI `--criteria`）。总复核报告完成后，会另派一个带工具的代理逐条核对；未达到时继续下一轮。

### 变更
- 桌面 Scaling 创建表单去掉验收命令和目录输入框，改为“完成标准”文本框；验收命令仍可通过命令行设置。精简预算和完成状态的说明文字，加大预算区标签与输入框的间距。

### 修复
- Scaling 不再把缺少证据的核对结果记为通过；核对失败后由调度器处理，避免误用普通任务重试入口。

## [0.2.3] - 2026-11-16

### 新增
- Scaling 默认最多 8 轮复核（`max_rounds`，CLI `--max-rounds`），达到上限时保留报告并进入阻塞，不再无限开新轮。
- Scaling 可选验收命令（CLI `--accept-command`、`--accept-cwd`、`--accept-timeout`）：总复核报告完成后运行，退出码为 0 才记为完成；失败时把输出交给下一轮规划。

### 修复
- Scaling 取消时，节点上不存在的任务会归还已授予的模型额度；阻塞的运行继续轮询到已接受的任务结束，并归还其额度，不再让其他运行一直拿不到额度。
- 节点主 agent 的提交被连续拒绝 5 次后记为失败并归还额度，不再停在“派发中”无限重试。
- 节点服务重启后，最多重排 2 次已确认可重跑的协调回合。执行过共享写入或副作用未知的回合等待核对。
- SQLite 锁等待等瞬时错误不再把运行标记为阻塞，也不会让调度循环退出。
- 运行完成或取消后删除控制端和节点上的模型凭据文件；之后若通过对话重开运行，再从已保存的连接重新导出。
- Scaling 后台服务在没有未完成工作且 120 秒无请求时自动退出，不再一直挡住桌面更新；服务完成启动后才发布连接地址。等待审批和模型额度时不再每 0.25 秒查询一次数据库。
- 验收命令随运行取消。控制端意外退出后，保留结果未知的记录；桌面区分等待验收、执行中、失败和已通过。
- 已开始的 RPC 请求保持 Scaling 服务在线，SSH 网关可在节点服务空闲重启后重新连接。凭据清理可在控制端重启后继续，重开前先核对冻结的模型连接。

## [0.2.2] - 2026-11-16

### 变更
- 桌面右侧面板只显示任务结果：标签改为变更、活动、代理、文件、上下文，有文件改动时默认打开变更；去掉 Skills 标签、可用角色列表和各标签下常驻的说明文字。
- 侧栏“MCP 市场”改为“扩展”，进入设置中的 Skills、Subagents 和 MCP 服务页。配置说明和示例改为页内折叠区，子代理角色可直接“分配任务”。输入框“＋ → Skills”改为打开 `$` 技能列表。

### 修复
- 分配子代理任务时保留现有草稿，输入框“＋ → Skills”从草稿任意光标位置都能打开选择器。无匹配技能时提示正确的导入入口。
- 扩展窗口立即打开，并把键盘焦点放在选中的标签上。模型配置和默认工作区目录独立加载，读取错误在相应页面显示。

## [0.2.1] - 2026-11-14

### 修复
- `/review` 审查回合恢复执行用户的 `BeforeToolUse` 拒绝规则，例如禁止读取密钥文件的 Hook 不再被绕过；这些 Hook 在审查中改写的参数和附加的文字仍被忽略，其他 Hook 照旧暂停。拒绝规则配置无法读取时会拦截调用，已暂停的配置项不会干扰审查。
- 内置 `code-review` Skill 只在可以运行命令时才建议用测试验证；`/review` 只有读取工具，模型只做静态检查。
- CLI 文档补充 `/continue`、`/pending`、`/withdraw`，并说明两点范围的比较方式和审查用 Git 工具的运行位置。

## [0.2.0] - 2026-11-13

本版将 v0.1.52 的功能与修复提升为 v0.2.0，交互式 CLI 的只读审查、运行中追加指令与恢复，以及桌面后台通知均包含在内。完整变更见 [0.1.52]。

## [0.1.52] - 2026-11-13

### 新增
- 交互式 CLI `/review`：用内置 `code-review` Skill 审查当前未提交改动、指定提交或范围，`--` 后可写审查重点。范围在发送前由 Git 校验并固定为完整哈希，无改动或范围无效时不请求模型。
- 任务完成提醒：桌面窗口不在前台时，任务结束会闪烁任务栏并弹出系统通知，点击回到对应会话；交互式 CLI 在持续 10 秒以上的任务结束后响一次终端提示音，可用 `XULOOM_TERMINAL_BELL=0` 关闭。主动停止的任务不提醒。
- 交互式 CLI 运行中追加指令：任务执行时输出下方保留输入框，输入的补充要求通过与桌面端相同的会话队列在当前步骤结束后送达，Ctrl+C 停止任务。审批、提问和自动提交确认会暂时收起输入框并保留草稿；`XULOOM_LIVE_INPUT=0` 可关闭。
- CI 增加 macOS（Python 3.12）测试，并在各平台检查 `xuloom` 命令入口。

### 修复
- `/review` 通过只读工具查看固定 Git 范围，完全访问模式也会拦截写入、命令和委派。没有共同祖先的三点范围会在请求模型前报错。
- CLI 停止任务会等待后台清理。`/continue` 继续原任务，`/pending` 查看已保存的补充要求，`/withdraw <id>` 撤回尚未送达的要求。
- 点击桌面通知会重新打开会话，主动停止后不会发送任务完成通知。

## [0.1.51] - 2026-11-13

### 新增
- Windows 本机 Computer Use：可选工具支持授权窗口截图、移动光标、点击、输入、滚动和常用按键。默认关闭，桌面和交互式 CLI 共用。

### 优化
- OpenAI 兼容流默认等 8 分钟接收首个有效响应。超过 30 秒先显示中英文等待提示。界面语言可在设置窗口顶部切换。

## [0.1.50] - 2026-11-13

### 新增
- 桌面右侧的上下文标签页用分段条和分类表展示消息、系统工具、MCP 工具、系统提示、记忆及可用空间。待加载工具单独计数，展开可查看 MCP 工具和记忆文件。
- 新建模型连接默认自动选择直连或系统代理，记住每条 API 连接的成功线路。连接失败后尝试另一条可用线路，获取模型列表与对话共享记录。

## [0.1.49] - 2026-11-12

### 新增
- 只读会话工具 `chat_read_tool`：模型可按用户提供的聊天链接分页读取其他项目的已保存历史。工具按需加载，不增加默认 Prompt；CLI `transcript --link` 使用同一入口。SSH 只连接已配置目标，不初始化或重放会话。

## [0.1.48] - 2026-11-12

### 修复
- 普通会话不再受隐藏的 200,000 累计输出 Token 上限限制；保留历史用量统计，旧会话超过该值或因该限制停止后仍能继续。模型单次输出限制、显式目标／委派预算和费用上限继续生效。
- 无输出预算时使用空值而非无穷大，避免恢复事件产生非标准 JSON；显式预算耗尽返回明确中文说明。

## [0.1.47] - 2026-11-12

### 修复
- 无标题会话按界面语言显示默认名称；分支请求显式传递空标题，修复无标题会话分叉失败，并保留远端用户主动命名的“新会话”等原文。
- 上下文窗口按官方连接、已核对的开源模型原生规格或模型列表元数据识别；DeepSeek 官方模型不再落入未知模型的 64K 默认值，且不会因此切换协议或推理参数。
- “从 API 获取模型”同时提取 `max_model_len`、`context_window` 等明确窗口字段并填入空配置，保留手动窗口；不把最大输出长度当作上下文，不发送生成请求探测容量。
- 子代理汇合前通过现有邮箱发送一次收尾请求；原生只读调查连续重复读取同一证据时先请求汇总，仍无进展则以 `blocked` 返回并保留记录，不用时间或请求总数截断正常研究。
- 等待子代理立即保存检查点，模型流结束不再显示成任务完成；临时稿标明阶段性内容，最终回答仍须等实际子代理回执汇总。
- 网页抓取显式使用连接配置的直连／系统代理，避免搜索与抓取使用不同线路；不修改用户保存的网络设置。
- Apple DocC 官方文档 JSON 提取正文、代码与正文引用链接，避免把庞大导航索引当作文章反复分页读取；普通 JSON 保持原样。
- Ultra 闲聊允许普通文本直接完成，不再强制调用 `ultra_answer` 或因缺少评估回执触发重试；复杂任务仍提供 `ultra_prepare` 规划入口，原有回执和权限继续生效。
- OpenAI 兼容 Chat 的 Ultra 初始协作评估改用 `tool_choice=auto`，由现有执行循环验证评估回执；避免 DeepSeek 思考模式拒绝 `required` 导致 HTTP 400，保留思考和协作约束。
- 保存并按原连接与模型回传接口实际返回的 `reasoning_content`，覆盖工具回合、普通回复、JSON 会话恢复与录像；不作为回答/活动文字展示，不跨地址、Key 或模型回传。旧记录已丢失的字段不能自动重建。
- 已知的强制工具选择、缺少 `reasoning_content` 错误显示明确原因，仍不回显服务端原始错误、密钥或 URL。

## [0.1.46] - 2026-11-12

### 新增
- 桌面端显示费用：每轮回复下显示 token 和费用（没有价格时标为“未计价”，服务端未返回用量时标为估算）；新增 **设置 → 费用**，可编辑模型价格和每个任务的花费上限（保存在 `~/.xuloom/pricing.json`，与 CLI 共用，已打开的会话从下一次请求起生效）；“上下文”面板显示本会话费用。本地模型把价格填 0 即可在设置上限时正常运行。
- 桌面端英文界面：**设置 → 工作区 → 界面语言 / Language**。组件用 `t()` / `tx()` 翻译自己的界面文字（键是中文原文），会话标题、项目名、连接名、文件名和用户、模型内容只作为占位符进入句子，不会被翻译；后端提示用 `tServer()` 翻译已知消息。`npm run i18n:check`（包含在 `npm test` 中）检查未包裹的界面文字和缺少的英文，`scripts/i18n-codemod.mjs` 自动包裹新文字。
- `pricing.json` 可以包含 `max_cost_usd`，作为没有设置 `EngineConfig.max_cost_usd` / `XULOOM_MAX_COST_USD` 时的任务上限。
- `@tool`：把带类型注解的函数变成工具（参数结构来自类型注解，说明来自文档字符串）。`extra_tools`、`register_tool` 和插件的 `add_tool` 现在也接受工具类，并为每个引擎各建一个实例。
- `xuloom plugins new <名称>`：生成可直接运行的插件模板，附带不需要 API Key 的离线测试。
- 英文文档：[入门](docs/en/getting-started.md) 与 [扩展指南](docs/en/extending.md)。

### 变更
- 英文界面的 Git 不可用原因经过后端消息翻译，缺少 Git 时不再残留中文；仓库路径和分支名保持原文。
- 发布回归夹具修正两处竞争：队列检查等待实际请求到达，固定 OAuth 回调端口保留到登录前显式交接，避免被其他程序占用；失败时保留授权界面和服务诊断。
- 存储的会话和连接名称始终原样显示，包括用户主动选择的“新会话”“我的 API”等名称，避免误判为可翻译的默认名称。
- 执行隔离设置里的说明更新为已提供 Linux / macOS 实验后端。
- 花费上限的说明改为准确描述：它是停止条件，达到后不再发出新请求；已发出的请求（包括并行子代理的）仍会计费，最终账单可能超过上限。设置页、README 和[追踪与花费](docs/observability.md)同步更新。
- mypy 现在也检查 `QueryEngine`、全部 `engine_parts` 混入类和 `model_stream.py`（46 个文件，原 30 个）：生成的 `xuloom/core/engine_state.py` 声明混入类共用的属性与方法签名（运行时是空类），`scripts/gen_engine_state.py` 生成、`tests/test_engine_state.py` 检查是否过期。修正了检查发现的注解问题（隐式 Optional、容器类型等），没有行为变化。
- 桌面测试 `sessions.e2e.cjs` 的“新会话复用空白草稿”断言已过时（61f44b3 起每次点击都新建会话），改为检查新会话；`models`、`cost`、`i18n` 测试清除 `ANTHROPIC_*` 环境变量，避免宿主环境里的 Key 触发旧配置迁移。
- 桌面测试 `activity`、`permissions`、`questions` 的模拟模型仍按“请求里有没有 `agent_tool` / `ask_user_question_tool` 的结构”区分主代理和子代理、读取提问工具结构；主代理改为精简工具集（这些工具在 `tool_search_tool` 后面延迟加载）后，这个假设不再成立。现在按任务内容识别子代理，提问工具结构由 `tests/test_questions.py` 检查。`permissions` 同时按 61f44b3 的设计改为检查新会话继承最近一次明确选择的访问权限。
- 桌面测试 `framework`、`subagents` 同样改为按任务内容识别子代理；`subagents` 测试同时让 10 个子代理请求挂起，现在为测试连接设置 `model_request_limits.concurrency = 10`（默认每个连接 4 个并发请求，449a9ae 起），原先在默认值下必然死锁。`agent_tool` / `spawn_agent` 的并行数量上限改由 `tests/test_agent_schema_bounds.py` 检查。
- 完整桌面回归（74 项）中另外三项过时测试已修正：`resume` 删除强制自我介绍的断言（8e13e4c 起移除）；`moves` 的技能标签选择器跟随 09228c2 的非按钮标签，最终回复按回复区域查找（后台子代理完成后模型会再回答一次，先前的回答保留为过程说明），Windows 路径比较不区分大小写；`storage` 等待旧会话迁移（由存储进程在首次读取目录时完成）和面包屑渲染后再断言。三项在本轮之前的 HEAD 上同样失败。
- 代码结构：`engine_parts/loop.py`（约 1440 行）拆出 `sampling.py`、`usage.py`、`recovery.py`，方法代码原样搬移、行为不变；mypy 检查范围从 18 个文件扩大到 30 个（修正了 `hooks.py`、`vcr.py` 等处的类型注解）。
- 桌面测试 `models.e2e.cjs` 删除了检查强制自我介绍的过时断言（该行为已在 v0.1.41 前移除）。
- README 的安装方式改为从 GitHub 安装（`pip install "xuloom @ git+https://github.com/Dheudb/xuloom.git"`），直到 PyPI 发布可用。

- Windows 桌面包补齐固定版本、校验摘要的 ripgrep 与许可文件，文件搜索不再依赖开发机器的 PATH；库/源码保留系统 rg。新增缺失 PATH 的执行选择和构建校验回归。
- 四项桌面回归保留原有功能断言，统一隔离宿主凭据、预算、数据目录、代理和 ripgrep 配置，避免外部环境造成假失败或误用真实服务。

- 缺少系统 Git 时不再因 GitPython 导入失败而阻止普通对话；目录副本隔离仍可使用，Git 功能继续需要 Git。新增无 PATH 的启动回归。

## [0.1.45] - 2026-11-11

### 变更
- **不兼容**：PDF 读取改为可选依赖 `xuloom[pdf]`。PyMuPDF 采用 AGPL-3.0（或商业）许可，连同它引入的 onnxruntime、numpy 等约 200 MB；核心库不再默认安装它，MIT 核心保持宽松许可。没有安装时读取 PDF 会提示 `pip install "xuloom[pdf]"`。桌面发行包仍内置 PDF 支持。
- `xuloom --help` 列出全部子命令（`exec`、`serve`、`eval`、`plugins` 等，包括插件提供的命令）。
- 未配置模型时的提示改为分别说明 Python（`EngineConfig(...)`）、CLI（`OPENAI_API_KEY` / `OPENAI_MODEL` 等环境变量）、交互终端（`/model`）和桌面 App 的配置方式；CLI 文本输出不再附带面向桌面的中文提示行。

## [0.1.44] - 2026-11-11

### 新增
- 追踪：每个任务产生 `run` / `model` / `tool` span，子代理的 span 挂在父任务的同一个 trace 下。可通过 `EngineConfig(trace_exporters=...)`、插件的 `api.add_trace_exporter(...)`、`XULOOM_TRACE_FILE`（JSONL）或 `XULOOM_TRACE_OTLP=1`（OpenTelemetry/Langfuse）导出。见 [追踪与花费](docs/observability.md)。
- 花费：按 `~/.xuloom/pricing.json` 或 `EngineConfig(model_prices=...)` 中的价格计算每次请求的费用，结果出现在 `token_usage` 事件、`/status` 和会话记录里。
- 任务花费上限：`EngineConfig(max_cost_usd=...)` / `XULOOM_MAX_COST_USD`。子代理计入同一个任务；任务以 `cost_limit` 结束（CLI 退出码 8）。
- `xuloom.testing`：`ScriptedModel`（mock 模型）、`ReplayModel`（按顺序离线回放 `record_responses` / `XULOOM_RECORD_RESPONSES` 录下的响应）、`run_eval` 与 `xuloom eval`（独立工作区批量评测，失败时退出码 10）。见 [回放与评测](docs/replay-and-eval.md)。
- HTTP 服务模式 `xuloom serve` / `xuloom.server.XuloomServer`：会话、任务、SSE 事件流、远程审批与回答。默认只监听 localhost，需要 Bearer token，工作目录限定在 `--root` 内，不增加依赖。见 [HTTP 服务模式](docs/server.md)。
- 执行隔离新增 Linux bubblewrap 与 macOS seatbelt 后端（实验）：`--sandbox workspace` / `execution_mode="workspace"` 在三个平台上用法相同，后端不可用时明确失败。三个后端的工具进程都只接收白名单环境变量。见 [执行隔离](docs/queue-and-isolation.md#执行隔离)。
- 公开 API 新增 `Span`、`Tracer`、`TraceExporter`、`JsonlTraceExporter`、`ModelPrice`。
- `otel` extra；`dev` extra 加入 ruff、mypy、build、twine。
- CI：`ci.yml` 在 PR 上运行 ruff、mypy、测试与打包检查；`release.yml` 通过 PyPI Trusted Publishing 发布带标签的版本。
- `SECURITY.md`、Issue/PR 模板与本更新日志。

### 修复
- `.xuloom/hooks.json` 无法解析或某条 BeforeToolUse 规则出错时，工具调用现在会被拒绝，不再静默跳过规则；其他 Hook 事件的错误会记录 warning。
- 自动安全分类器出错时改为请求用户批准，不再视为“没有异议”。
- 超大工具结果写盘失败时保留原文，不再替换成指向不存在文件的预览（之前还可能因变量未赋值而崩溃）。
- `XULOOM_VCR_MODE=replay` 找不到录像或录像损坏时抛出 `ReplayMissError`，不再静默发出真实请求；显式设置的 VCR 模式不会被载入的旧会话覆盖；严格回放时，压缩和记忆提取请求也只从录像中取答复，不会发往模型。
- `record_responses` 录像现在也记录压缩和记忆提取请求（带 `purpose`），`ReplayModel` 按用途分别回放。之前回放时压缩会取走下一轮模型响应，导致后续轮次全部错位。
- 任务花费上限现在也覆盖上下文压缩和记忆提取请求（之前设为 $0 时仍会发出压缩请求），这些请求按模型计价；达到上限时在压缩前就停止。
- 当前任务的花费随会话保存，程序重启后恢复同一任务不再从 $0 开始计算。
- `xuloom serve`：客户端在模型生成期间断开 SSE（或阻塞请求）连接时，服务立即察觉并停止任务；发送响应头时连接就被重置的情况也会取消尚未开始的任务。

### 变更
- 旧的哈希录像 `XULOOM_VCR_MODE` 标为不推荐：行为不变，启用时提示一次，请改用 `record_responses` + `ReplayModel`。它跨会话难以命中，OpenAI 原生压缩也不会支持录制。
- **不兼容**：核心库与 CLI 最低要求 Python 3.10，不再支持 3.9；`ddgs` 成为唯一的搜索依赖（移除 `duckduckgo-search` 兼容路径）。
- 带日期的验证记录、旧的计划文档和 `releases/` 移到 `docs/history/`，原链接已同步更新。
- README 重写：先介绍框架和扩展方式，Scaling 后移并标注为实验功能。

## [0.1.43] - 2026-11-10

### 新增
- 媒体生成改为内置插件 `media`，只通过 `PluginAPI` 注册工具、CLI 命令和桌面 RPC。
- `PluginAPI.add_tool(latent=True)`、`add_cli_command`、`add_rpc_method(operation=, settings=)`；桌面端通过 `plugins.rpc` 发现插件方法，SSH 会话改为读取远端主机实际加载的插件列表。
- `plugins.json` 支持 `disabled` 列表，可以关闭内置插件；`EngineConfig` 新增 `bundled_plugins`、`disabled_plugins`。

### 修复
- `disabled_tools` 现在也覆盖插件工具。
- 单个插件的 CLI 命令配置失败时，不再导致所有 CLI 命令失败；未声明 `--json` 的插件命令自动获得该参数。
- 关闭 `media` 插件后，设置页不再显示“生成模型”标签页。

## [0.1.42] - 2026-11-10

### 新增
- `ModelAdapter` 模型适配层与注册表，内置 OpenAI 兼容和 Anthropic 适配器。
- 插件机制：`PluginAPI`、`load_plugins`、`~/.xuloom/plugins.json`、`xuloom plugins list|enable|disable`；插件注册整体生效或整体回退。
- 13 个生命周期 Hook 事件，支持 `engine.add_hook` 与 `hooks.json`。

## [0.1.41] - 2026-11-10

### 变更
- 引擎拆分为 `xuloom/core/engine_parts/` 下的多个 mixin，主循环拆成多个阶段方法。
- 新增不可变的 `EngineConfig` 和顶层公开 API（`from xuloom import ...`）。

[未发布]: https://github.com/Dheudb/xuloom/compare/v0.2.15...HEAD
[0.2.15]: https://github.com/Dheudb/xuloom/compare/v0.2.14...v0.2.15
[0.2.14]: https://github.com/Dheudb/xuloom/compare/v0.2.13...v0.2.14
[0.2.13]: https://github.com/Dheudb/xuloom/compare/v0.2.12...v0.2.13
[0.2.12]: https://github.com/Dheudb/xuloom/compare/v0.2.11...v0.2.12
[0.2.11]: https://github.com/Dheudb/xuloom/compare/v0.2.10...v0.2.11
[0.2.10]: https://github.com/Dheudb/xuloom/compare/v0.2.9...v0.2.10
[0.2.9]: https://github.com/Dheudb/xuloom/compare/v0.2.8...v0.2.9
[0.2.8]: https://github.com/Dheudb/xuloom/compare/v0.2.7...v0.2.8
[0.2.7]: https://github.com/Dheudb/xuloom/compare/v0.2.6...v0.2.7
[0.2.6]: https://github.com/Dheudb/xuloom/compare/v0.2.5...v0.2.6
[0.2.5]: https://github.com/Dheudb/xuloom/compare/v0.2.4...v0.2.5
[0.2.4]: https://github.com/Dheudb/xuloom/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/Dheudb/xuloom/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/Dheudb/xuloom/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/Dheudb/xuloom/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/Dheudb/xuloom/compare/v0.1.52...v0.2.0
[0.1.52]: https://github.com/Dheudb/xuloom/compare/v0.1.51...v0.1.52
[0.1.51]: https://github.com/Dheudb/xuloom/compare/v0.1.50...v0.1.51
[0.1.50]: https://github.com/Dheudb/xuloom/compare/v0.1.49...v0.1.50
[0.1.49]: https://github.com/Dheudb/xuloom/compare/v0.1.48...v0.1.49
[0.1.48]: https://github.com/Dheudb/xuloom/compare/v0.1.47...v0.1.48
[0.1.47]: https://github.com/Dheudb/xuloom/compare/v0.1.46...v0.1.47
[0.1.45]: https://github.com/Dheudb/xuloom/compare/v0.1.44...v0.1.45
[0.1.44]: https://github.com/Dheudb/xuloom/compare/v0.1.43...v0.1.44
[0.1.43]: https://github.com/Dheudb/xuloom/compare/v0.1.42...v0.1.43
[0.1.42]: https://github.com/Dheudb/xuloom/compare/v0.1.41...v0.1.42
[0.1.41]: https://github.com/Dheudb/xuloom/compare/v0.1.40...v0.1.41

[0.1.46]: https://github.com/Dheudb/xuloom/compare/v0.1.45...v0.1.46
