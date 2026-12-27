# 模型工具接口与迁移

模型按本次请求的 `tools` 选择名称。宿主继续用内部 ID 配置 `EngineConfig.disabled_tools`、角色、权限、Hook 与插件。旧会话直接加载即可。声明、工具发现、流式和普通返回、DSML、子代理、条件续跑与历史回放共用同一套映射。

| 模型首选名 | 内部 ID |
| --- | --- |
| Read / Write / Edit | file_read_tool / file_write_tool / file_edit_tool |
| Grep / Glob | grep_tool / glob_tool |
| WebSearch / WebFetch | web_search_tool / web_fetch_tool |
| ToolSearch / AskUserQuestion | tool_search_tool / ask_user_question_tool |
| Agent / SendMessage | spawn_agent / send_message_tool |
| TodoWrite / Skill | todo_write_tool / skill_tool |
| Bash、PowerShell、Cmd、Sh 或 Shell | command_tool |
| ManageAgent / Brief | agent_tool / brief_tool |
| ChatRead / Browser | chat_read_tool / browser_tool |
| EnterPlan / ExitPlan / Plan | enter_plan_mode / exit_plan_mode / plan_tool |
| GoalReport / Schedule | goal_report_tool / schedule_tool |
| Notebook / NotebookEdit | notebook_tool / notebook_edit_tool |
| RunBash / REPL / Sandbox | bash_tool / repl_tool / sandbox_tool |
| JobStart / JobStatus / JobRead | task_create_tool / task_status_tool / task_read_tool |
| JobStop / JobList | task_kill_tool / task_list_tool |
| TeamCreate / TeamDelete | team_create_tool / team_delete_tool |
| Sequence | tool_sequence |
| UltraPrepare / UltraAnswer | ultra_prepare / ultra_answer |
| Media / Computer / LSP | media_tool / computer_use_tool / lsp_tool |

可见性因版本、角色、权限、已激活工具和会话状态而异。Solo 不提供委派。Auto 可选择独立调查、分模块实现或独立复核，仍受既有并发、深度、开关和预算约束。已有代理的管理操作使用 `ManageAgent`。随附的可选工具只在对应实现已加载且获准时可见。后台作业使用 `Job` 系列名称，命令会话控制使用下方的 `Task` 系列名称。

## 调用与纠错

- 自定义适配器直接传递本轮声明，返回原始名称和调用 ID。扩展无需重命名。旧内部 ID 和明确登记的别名（如 `read_file`）只在对应工具可见且名称唯一时生效。插件名称发生大小写碰撞时使用声明给出的消歧名。未知名称、歧义、未激活能力和无效参数均返回失败，请按签名只修正失败项。
- `ToolSearch(query="TodoWrite", activate=["TodoWrite"])` 可请求激活可用的待办工具。等下一轮声明更新后再调用。激活不会授予执行权限。审批后仍检查当前角色与工具身份。
- 活动记录可核对 `requested_name`、`tool_name` 和 `tool_use_id`。持久化保留原始回执。请求副本才转换旧名称、缩短已解决的相同错误。请求名与错误类别的复发记录限定于同一用户任务、代理和权限范围，最多保留 256 条。中间成功清零连续重试次数，同任务的复发次数保留。
- 重复观察与失败可触发换策略提示。分页、版本变化和正常状态轮询单独处理。独立安全读取可在并发上限内并行，写操作、任意命令和依赖步骤保持屏障。取消或断线后先核对已有回执与产物，避免重做写入。

### 流式执行

独立的只读调用可以在接收后续分片时启动。写入、启动子代理、依赖前一操作的步骤等待整批确认。模型明确拒绝、过滤、截断或给出未确认的结束状态时，不启动待执行的写操作。已经执行的读取保留回执。

参数必须能作为 UTF-8 JSON 保存。对象键须唯一，数值须有限，容器最多嵌套 256 层。非法 Unicode、未配对的代理字符和过深的参数会在执行前被拒绝。键值中的字面转义文本和配对的 Unicode 转义仍按 JSON 规则解码。

DSML 兼容格式仅识别单独起行的调用。用 Markdown 围栏展示示例，缩进代码块、未闭合的围栏和跨行的反引号引用不会触发执行。原生接口与文本兼容格式同时返回调用时，以原生接口为准。

## 命令

执行器根据实际选择的解释器声明一个入口。默认 Windows 使用 COMSPEC（通常为 Cmd），POSIX 使用 /bin/sh（Sh）。非隔离运行时可将 `XULOOM_SHELL` 设为 Bash 或 PowerShell 的绝对路径。系统隔离仍用固定解释器。脚本须匹配真实 Shell。

```text
PowerShell(command="Get-Location", timeout=30000, run_in_background=true)
TaskOutput(command_id="<回执 id>", wait_ms=1000, stream="stdout", offset=0, max_bytes=4096)
```

- `timeout` 是进程截止时间，单位毫秒，省略时不设截止。`wait_ms` 只控制一次等待。0 表示立刻查询。启动时不能同时指定 `run_in_background` 与 `wait_ms`。输出按字节分页，使用返回的 `next_offset`。
- 获得本代理的命令回执后，按声明使用 `TaskOutput`、`TaskInput`、`TaskStop` 和 `TaskList`。命令 ID 取回执的 `id`，与系统 PID 和代理 ID 分开。只在 `completed` 且退出码为 0 时确认成功。
- 若当前入口为 Cmd，使用 `ToolSearch(query="Cmd", activate=["Cmd"])` 展开 `argv`、`cwd`、`stdin`、`keep_stdin_open`、等待与分页选项。字面参数和 Shell 文本二选一。原有 [command_tool 动作](framework.md) 继续兼容。[原生续跑](native-continuations.md)也按需展开。
- 进程树监测综合存活、退出码、输出、CPU 与写入活动。在可采样且长期无变化时，可将等待交还给模型，保留正在运行的命令和日志。沉默或高 CPU 都不会单独触发终止。重复失败提示核查已有结果。超时、主动取消或输出超限时只清理所属进程树。

## 0.3.0 复审后的恢复行为

- 可发现的插件会提前参与重名判定。激活前只预留模型名称，调用仍需当前声明。子代理继承宿主禁用项。切换会话时清除上次请求的工具映射，恢复旧会话仍保留常驻工具。
- 重试相同调用 ID 时，先核对输入、续跑声明、当前权限范围和处理器。旧记录缺少必要权限信息时保守拒绝重复执行，已有回执仍可查看。历史回执若显式关联了其他助手消息，模型请求会停止，原会话保留供核查。旧版未记录来源的正常相邻配对继续支持。
- 生成请求期间收到的用户修正会先合入上下文。模型流截断、结束原因与动作冲突或只输出部分内容后断开时，先检查已经确认的操作和未确认回执，再决定如何继续。回放保留参数拒绝原因。
- 进程退出后若输出文件长度与记录不符，会明确标记证据不完整。已启动的任务即使读页或保存状态失败也会尽量给出原命令 ID。先核对该任务，避免为取回输出而重启命令。
- 文件回读检查会核对目标产物，读取无关文件不能替代核查改动。较大回执先尝试使用已验证的归档预览，预算允许时可省去摘要请求。原生 Responses 按自身传输内容计算预算。

## 长任务与升级

压缩保留当前目标、修订、接管边界和最近回执、产物位置。超出预算时标记缺失并保留原始历史供核查。主聊与侧聊独立。多步工作在最新操作失败、改动缺少后续证据或待办未完成时，可借用 Stop Hook 重试预算提醒一次。新建文件可用已落盘摘要确认保存。回执无法证明内容满足所有语义要求。简单问答不追加检查请求。[运行指标](observability.md)可区分模型、调度、执行、复发和复查。

升级前保存当前工作并正常退出。Windows 两版分别沿用原目录，更新器只更换应用、Python 包、依赖和版本记录。保留各自的 `desktop/build/pending-update-general-*/backup`。如需回退，先正常退出对应应用，另存当前资源和会话。在匹配版本和安装目录的备份中，将 `app` 还原到 `resources/app`，将 `xuloom`、`dependencies` 下的各项及 `retired-metadata` 下的旧元数据还原到 `resources/python/Lib/site-packages`，移出新版独有的包元数据与依赖。同版本重建时，旧的同名包元数据在 `backup/metadata`，将其作为 `xuloom-0.3.0.dist-info` 复原。将 `RELEASE.json` 和存在的 `retired-resources` 按原相对路径复原。核对包版本与桌面版本一致再启动。两版备份分开使用，无需清空配置和历史。降级前先用副本验证新会话，旧版不会识别全部新诊断字段。
