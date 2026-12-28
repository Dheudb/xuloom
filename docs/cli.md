# CLI

Windows 桌面包可运行 `Install-CLI.cmd` 注册用户级 `xuloom` 命令，重开终端后生效；复用包内 Python，无需安装到 Conda。`Uninstall-CLI.cmd` 移除命令入口并保留个人数据；也可以直接运行包内 `xuloom.cmd`。详见[桌面包说明](desktop.md#在终端运行-xuloom)。

正式非交互任务使用 `xuloom exec "任务" --json`；目标续跑与定时唤醒见 [目标与调度](goals-and-schedules.md)。

读取当前仓库与分支：`xuloom git-status --cwd <目录> --json`；交互模式输入 `/git`。不调用模型，详情见 [Git 状态](git-status.md)。

聊天链接：`xuloom chat-link --cwd <目录> --session <ID>` 生成，`xuloom --chat "xuloom://chat/v1/…/…"` 在终端打开；交互模式输入 `/link`。详情见 [聊天深链接](chat-links.md)。

输出与来源：`xuloom summary --cwd <目录> --session <ID> --json`，加 `--all` 查看整个会话；交互模式 `/summary [all]`。SSH 使用 `xuloom remote summary <连接 ID> --session <ID> --json`，查询不调用模型，见 [输出与来源](session-summary.md)。

## 安装与启动

基础 CLI 需要 Python 3.10+。建议使用 Python 3.12 的虚拟环境，便于同时使用 MCP。

```bash
python -m venv .venv
# 激活虚拟环境后
python -m pip install -e ".[mcp]"
xuloom --help
```

进入要处理的项目目录后运行 `xuloom`。输入 `/model` 后先选已保存 API 连接，再选该连接下的模型，直接复用其地址、Key、网络线路和推理设置；支持返回和取消，不调用模型服务。未配置连接时进入手动向导；已有连接时也可选“Configure an API manually”添加或修改。桌面端导入的模型与 CLI 共用同一目录。运行中的子代理需要先停止或结束，才能切换。
从源码安装的 CLI 需要本机 Python；Windows 桌面便携包的用户不需要配置 Python。

Windows 便携包也可以直接启动 CLI。在目标工作目录打开 PowerShell，使用解压目录的实际路径：

```powershell
& "C:\path\to\Xuloom-win32-x64\resources\python\python.exe" -I -m xuloom.main
```

这个命令使用包内 Python，不依赖构建机器上的解释器路径。

## 常用入口

交互终端按段落显示流式 Markdown。代码围栏会等到闭合，带引用标签的段落可能需要等待后续链接定义。重定向到文件或管道时，终端不会按屏幕宽度拆开地址。纯文本显示中，标签和目标相同的链接只输出一次。

```text
xuloom                         交互式会话
xuloom -p "解释这个项目"         带初始任务启动
xuloom --continue               恢复当前项目最近一次会话
xuloom --resume SESSION_ID      恢复指定会话
```

`-p` 是交互式会话的初始消息，不代表执行完自动退出的批处理模式。

| 命令 | 用途 |
|---|---|
| `/model`、`/model status` | 从已保存连接与模型列表选择、查看当前连接 |
| `/model list`、`/model use <编号>` | 列出所有已保存模型、按编号直接切换 |
| `/media` | 分类选择媒体模型、生成、配置及查看任务；不调用聊天模型 |
| `/attach "路径" ["路径"]` | 为下一条普通消息添加本地文件或图片 |
| `/attach list`、`/attach remove <编号或ID>`、`/attach clear` | 查看、移除待发送附件；不删除已保存的附件文件 |
| `/mode [solo\|auto\|ultra\|status]` | 菜单或直接切换协作档位，独立于推理强度 |
| `/permissions [ask\|full\|status]` | 切换审批策略；回到 ask 会清除会话记忆授权 |
| `/sandbox [host\|workspace\|status]` | 切换系统执行隔离；不可用时拒绝，不降级为宿主执行 |
| `/palette` | 命令面板 |
| `/plan`、`/plan off` | 切换规划模式 |
| `/coordinator` | 多代理协调模式 |
| `/tools`、`/todos`、`/status` | 查看工具、待办及运行状态 |
| `/sessions` | 列出当前项目会话 |
| `/resume <ID>` | 恢复会话 |
| `/undo <revision_id>` | 确认撤销一次有备份的文件工具写入；后续已修改则拒绝覆盖 |
| `/review [<提交或范围>] [-- <说明>]` | 用内置 `code-review` Skill 审查代码，只报告问题、不修改文件 |
| `/continue` | 继续当前会话中被停止的原任务 |
| `/pending`、`/withdraw <ID>` | 查看、撤回尚未送达的补充要求 |
| `/quit` | 退出 |

模式、权限和隔离设置仅作用于当前会话；新会话沿用当前交互会话的设置。恢复会话时权限读取与桌面共用的会话索引；非交互 `exec` 的 `--permission` 仍明确优先，默认 ask。有运行中的任务、子代理或后台命令时不能切换设置。

附件在选择时保存为会话拥有的副本，最多 10 个，图片单个 20 MiB、其他文件单个 64 MiB。图片作为视觉输入，其他文件提供可读取的路径，不预先把所有文件内容塞进上下文。不带附件的请求保持原样。消息保存成功后清空待发送列表；尚未保存的选择保留。切换会话前先发送或 `/attach clear`，`/continue` 不替换原任务的附件。

```powershell
xuloom exec "分析这张图和文档" --attach "C:\data\图.png" --attach "C:\data\资料.pdf" --json
```

媒体使用 `/media` 菜单，或 `/media generate|list|add|edit|remove|jobs|status|cancel`。Key 隐藏输入，保存和选择不发生成请求。提交需要明确确认并通过现有权限检查；结果未知时不会自动重复提交。脚本命令和示例见[媒体生成](media.md)。

`/review` 不带参数时审查当前未提交的改动（已暂存、未暂存和未跟踪文件）；也可以指定一个提交（`/review HEAD`）或范围（`/review HEAD~3..HEAD`、`/review main...HEAD`）。范围在发送前用 Git 校验，并固定为完整提交哈希；没有改动或范围无效时直接提示，不发起模型请求。`--` 之后的文字作为审查重点交给模型，例如 `/review main...HEAD -- 重点看并发和错误处理`。审查回合只开放文件读取、搜索和固定范围的 Git 查看工具。会话 Hook 暂停，只保留 `BeforeToolUse` 的拒绝决定，例如禁止读取密钥文件的规则仍然生效；这些 Hook 在审查中改写的参数和附加的文字会被忽略。即使会话处于完全访问或 Ultra，审查也不会调用任意命令、修改文件或派发子代理。Git 查看工具在宿主机上以只读方式运行 Git（禁用过滤器、分页器和远程拉取），开启系统工作区隔离时也是如此。两点范围 `A..B` 与 `git diff A B` 相同，直接比较两个提交的快照；三点范围比较共同祖先与 B，需要共同祖先。非交互场景可手动用 `xuloom exec --skill code-review "审查 main...HEAD 的改动"`，该用法沿用普通执行权限。

Skills、子代理和 MCP 与桌面端共用引擎实现。CLI 在启动时读取项目 `.xuloom/mcp_servers.json`；
修改配置后重启 CLI 以加载。桌面可以在“扩展 → MCP 服务”打开的 MCP 市场中编辑这份配置。

`revision_id` 来自对应文件工具回执，备份保存在中央会话历史中。撤销只恢复该次工具写入前的文件字节，不清除对话，也不回滚 Shell、REPL、MCP 等外部副作用。范围与程序接口见 [输入与恢复说明](history/input-and-recovery-hardening-2026-10-30.md)。

一轮任务持续 10 秒以上时，交互式 CLI 在结束后响一次终端提示音；终端在后台时，多数终端会据此闪烁或标记标签页。中断的任务不响。设置环境变量 `XULOOM_TERMINAL_BELL=0` 可关闭。

任务运行时，输出下方有一行 `↳` 输入框：输入补充要求按 Enter，会在当前步骤结束后送达；Ctrl+C 停止任务。详见[运行中追加指令](live-input.md#交互式终端)。

## 媒体生成与任务控制

媒体配置与不调用聊天模型的任务查询/取消使用 `xuloom media`，App/CLI 共享连接及中央回执，见 [媒体生成](media.md)。

## 输入 $ 选择技能

交互终端输入 `$` 自动弹出当前工作区、全局、导入及内置技能列表。继续输入名称或描述筛选，↑/↓ 选择，Tab 或 Enter 确认；确认后保留蓝色 `$skill-name`，继续写任务，再按 Enter 发送。可在同一条任务中选择多个技能。Esc 关闭候选列表。

每次补全从现有 SkillRegistry 重新扫描，只显示有效且未被同名覆盖的技能，与桌面共用指令加载机制；不会读取私人技能到公开包中。无交互终端时保留普通文本输入，可直接写 `$skill-name 任务`，或在非交互 `exec` 使用 `--skill NAME`。

会话删除：`/clear sessions` 清理后会开启新会话。被删除会话的旧 `SessionManager` 写入资格已废止，旧引擎关闭不会重建历史；程序调用者若继续执行，应创建新引擎。删除后资源清理失败会报错，但不能继续使用旧内存内容恢复已删除的检查点。

## 快速切换模型、思考和搜索

| 命令 | 操作 |
| --- | --- |
| `/model` | 从已保存的连接和模型列表选择，不需要重新输入 Key |
| `/thinking` | 选择思考开关，只显示当前模型已声明的能力 |
| `/effort` | 选择模型支持的推理强度；也可直接输入 `/effort high` |
| `/search` | 选择模型自带搜索、Jina、Brave、Tavily、免费搜索或自定义 |
| `/thinking status`、`/search status` | 查看当前推理设置和实际搜索服务 |

这些菜单也在 `/palette` 中，选择和保存不调用模型或搜索服务。思考和强度保存在当前会话中，切换模型再切回会保留各模型的选择；恢复会话也会读取这些设置。OpenAI 模型只有声明支持 `none` 强度时才能通过该档关闭思考；不会为未知模型猜测开关或强度。

搜索复用桌面的配置和服务凭据。`/search` 先选“默认搜索（全局）”或已保存连接，再选择服务；不会切换当前对话模型。连接默认“自动”：已识别且支持的官方原生搜索优先，否则使用全局默认；未配置默认时用内置 DDGS。手动为连接指定的服务优先于自动判断，设置全局默认不会覆盖它。

- `/search default brave`：设置全局默认；其他自动连接随之继承，首次输入 Key 为隐藏输入。
- `/search auto`：当前连接恢复自动；`/search follow` 保留为此命令的兼容别名。
- `/search connection my-api jina`：给指定连接单独选 Jina，当前对话模型保持不变。
- `/search custom`：为当前连接配置自定义地址、接口格式和可选 Key；已有服务凭据保留。
- `/search status`：显示全局默认和当前实际搜索服务。

非交互方式：`xuloom search-config --default --service brave --key-env BRAVE_API_KEY`；`--connection my-api --service jina` 单独指定；`--connection my-api --backend auto` 恢复自动；`--default --json` 查看默认配置。旧的 `search-config --service ...` 继续设置全局默认。设置过程不发起搜索或模型请求。

Core 与完整版共享这些配置菜单；配置搜索不会向 Core 自动增加未安装的搜索工具。运行中的任务、子代理或命令必须先停止或结束，再切换。

`xuloom sandbox-check --cwd /path/to/project --json` 可在不创建引擎、不请求模型和不修改执行设置的情况下检测隔离后端。Linux 会实际启动 bubblewrap；详见[执行隔离](queue-and-isolation.md#linux-自检与联网边界)。
