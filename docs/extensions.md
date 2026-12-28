# 个人开发者扩展接口

当前公开接入面复用 QueryEngine，不另建执行器或插件管理器：

公开名称统一从包顶层导入：`from xuloom import QueryEngine, EngineConfig, BaseAgenticTool, RunResult, ApprovalPolicy`。

| 接口 | 约定 |
| --- | --- |
| `EngineConfig(...)` | 不可变配置对象，包含模型连接、推理、工作区、权限、协作模式、`extra_tools`、`disabled_tools`。`replace(**changes)` 生成副本，未知字段抛 `TypeError`；`resolved()` 是唯一读取环境变量默认值的地方；`to_public_dict()` 不含密钥 |
| `QueryEngine(config, **options)` / `async with` / `aclose()` | 实例绑定模型、连接、工作目录；关键字参数覆盖 `config` 字段，结果见 `engine.config`；关闭释放所属资源和写者锁 |
| `register_tool(BaseAgenticTool)` | 空闲时注册可信 Python 工具；验证定义与名称，禁止覆盖已有工具，仍经过参数校验和权限入口 |
| `set_event_handler(callback)` | 一个同步能力事件监听器；接收 `tool_started`、`tool_result`、worker 等既有事件。快速返回；异步回调不接受，可用 `queue.put_nowait` 转交。监听器异常记录类型而不改变工具回执；传 `None` 移除 |
| `submit_message(...)` | 异步读取文本、模型状态等流事件；唯一 `final` 的 `result` 为真实回执。提前关闭消费者会取消所属执行并保存取消结果 |
| `run(...)` | 非流式执行，返回 `RunResult`；文本不是完成状态，以 `ok/reason/persisted` 判断 |
| `request_abort()` | 请求停止；已完成结果保留，未确认副作用不会因此变成可安全重试 |
| `queue_input(text, request_id=None)` | 同一事件循环内向运行中主任务追加文字；先保存再确认，安全边界送达。返回 `id/text/status`，详见[运行中追加指令](live-input.md) |
| `load_session(id)` + `submit_message('', resume=True)` | 显式恢复原任务；不替换原 prompt，不通过猜测重放未知操作 |
| `add_hook(event, callback, tools=None, modes=None)` / `remove_hook(handle)` | Python 生命周期 Hook，事件与返回值见 [生命周期 Hook](hooks.md) |
| `EngineConfig(plugins=[...], load_enabled_plugins=...)` / `engine.plugin_errors` | 加载插件并查看失败原因，见 [插件](plugins.md) |
| `xuloom.models.register_adapter(adapter)` | 注册自定义模型 API，见 [模型适配器](model-adapters.md) |
| `agents(action, **parameters)` | 原生 worker 的结构化启动、查询、消息、等待与取消；具体字段见 [框架接口](framework.md) |

最简单的工具是带类型注解的函数加 `@tool`（`from xuloom import tool`）：参数结构来自类型注解（支持 `Literal`、`list[str]`、`Annotated[int, Field(ge=1)]` 等），说明来自文档字符串第一段，参数说明来自 `Args:` 段；名为 `context` 的参数接收工具上下文而不暴露给模型；同步函数在线程中运行，非字符串结果以 JSON 交给模型。可选参数 `name`、`description`、`read_only`、`risk_level`、`workspace_paths`。`@tool` 返回 `BaseAgenticTool` 子类，`extra_tools`、`register_tool` 和插件的 `add_tool` 都接受类，并为每个引擎各建一个实例。

同步和异步 `@tool` 函数均接收经过校验的 Python 参数。例如 `ticket: Ticket` 和 `related: list[Ticket]` 中的 `Ticket` 为 Pydantic 模型时，可直接读取 `ticket.number` 和 `related[0].number`。审批和回执摘要仍使用可序列化的参数表示。

需要更细的控制时，工具定义继承 `xuloom.BaseAgenticTool`，输入使用 Pydantic 2 模型。工具是用户信任的本地 Python 代码，与宿主进程同权；`is_read_only` 等声明必须真实，不能把它们当作 OS 隔离保证。运行时工具回执的状态和值沿用现有协议；工具执行成功和 worker 的 `completed` 是不同层次。

工具可覆盖 `check_permissions(permission_context)`（同步或异步）提供额外检查。返回 `None` 表示没有额外决定，或返回决定字符串、含 `behavior` / `action` 的字典；内部 `PermissionDecision` 对象也兼容。决定使用 `allow` / `deny` / `ask`（保留既有别名）；布尔值、列表、数字等不支持的返回类型会拒绝调用并记录 `tool_check_invalid`，即使会话为完全访问也不忽略失效检查。合法的放行不能覆盖已有拒绝规则。`approve` / `accept` 等放行别名先归一化再进入权限流程，不跳过显式询问或委派审批。

完整示例：[examples/extension_project/app.py](../examples/extension_project/app.py)。可以复制到仓库外，安装 Xuloom 后运行：

```powershell
$env:EXAMPLE_API_KEY = '填写自己的 Key'
python app.py --base-url '填写兼容 API 根地址' --model '填写模型名'
python app.py --base-url '填写兼容 API 根地址' --model '填写模型名' --session 会话ID --resume
```

示例验证了自定义工具、模型端点、流/能力事件、取消与重启恢复。测试使用真实 SDK 与回环 HTTP，不验证远端模型质量。其他模型 API 通过 [模型适配器](model-adapters.md) 接入；SDK 对象替换和 `create_model_client` 仍属内部实现。

公开参数、回执字段和事件采用增量兼容：调用方忽略未知的可选字段和事件类型，以 `reason` / `persisted` 等语义字段判断；破坏性更改应在版本说明中给出迁移方式。`_` 前缀方法、`available_tools` 字典和 `tool_context` 的直接修改仍为内部实现，不作为稳定扩展契约。需要使用能力事件的旧宿主可以改用 `set_event_handler`，不用更换执行协议。

## 构造方式

```python
from xuloom import EngineConfig, QueryEngine

config = EngineConfig(model="my-model", model_provider="openai", api_base_url="https://example/v1",
                      api_key="...", cwd="/work", extra_tools=[MyTool()], disabled_tools={"repl_tool"})
async with QueryEngine(config) as engine:
    result = await engine.run("任务")
```

`QueryEngine(model=..., cwd=...)` 与上面等价。`disabled_tools` 移除的内置工具不会出现在模型工具列表中，自定义工具可以使用该名称。`xuloom.default_tools()` 返回内置工具的新实例，可用于检查名称。

多个引擎复用配置时，推荐把工具类传给 `extra_tools`。传入实例时，第一个引擎可以直接绑定它；如果实例已有上下文，后续引擎用浅拷贝分别绑定各自的会话和工作目录。可变成员、闭包和外部连接仍可能共享。需要隔离业务状态时，每次创建新实例或传入类。工具自定义的 `__copy__` 需要返回拥有独立实例字典的新对象。引擎成功关闭、构造失败或插件注册回滚时解除相应绑定。

每次 `run()` 和 `submit_message()` 都会在请求模型前保存用户输入，包括后续回合和显式恢复。保存失败时，本次调用返回 `persistence_error`，不会继续请求模型。普通并发只读工具可合并同一轮事件循环里的检查点。工具执行前必须保存意图，向调用方报告成功前必须保存结果。写操作仍逐次确认。

主会话已有快照达到 256 KiB、消息达到 128 条，或末条消息含至少 262,144 个字符的文本时，内置引擎会在回合边界复制会话数据，并在线程池中校验版本、编码和原子发布。调用方仍等待写入确认。取消期间保留写者锁，直到已提交的发布完成。显式同步保存、写工具意图和结果确认仍可能等待磁盘。

取消同步 `@tool` 的等待无法强制停止正在运行的 Python 线程。工具可以通过 `context["abort_event"].is_set()` 检查停止请求，并为自身的阻塞调用设置超时。线程未退出时，新回合返回 `session_busy`。引擎停止所属任务后，`aclose()` 最多再等 3 秒让同步工具退出。超时会抛出 `RuntimeError` 并保留写者锁。宿主应保留引擎实例，在线程结束后再次等待 `aclose()`，并检查被中断操作的实际结果。

执行边界：`request_abort()` 也等待空闲主回合遗留的所属命令停止；`load_session()` 在命令或后台任务仍活跃时拒绝切换，避免丢失清理所有权。加载普通会话会清除旧侧边聊天关联。`switch_model_runtime(..., persist=True)` 保存失败会抛出异常并恢复原模型、客户端、配置及历史；`persist=False` 仍供宿主显式管理保存。

会话恢复采用内存回滚：`load_session()` 返回 `False` 或恢复阶段抛出异常时，原会话、工具引用、管理器状态和写入锁保持不变，不写入目标计划或取消原记忆任务。成功后才切换所有权并停止旧记忆任务；空的 `mode_overrides` 表示清除旧覆盖设置。历史模型在同协议、同端点条件下恢复，同时更新 `engine.config`。如果宿主提供了显式 `model_contract`，恢复到另一模型必须能通过当前 `model_connection_id` 在同一端点和凭据下解析对应能力；缺失或不匹配时明确报错，宿主应先配置目标模型，不能沿用旧模型能力或从历史恢复密钥。

恢复边界：读取历史仅在内存保留缺失计划的检查点内容；执行取得会话写入锁并确认版本后，才补回缺失的计划文件，已有文件优先且不会被旧检查点覆盖。持续目标（包括异步宿主验收）尚未结束时禁止切换会话。只有同协议、同端点和同模型的历史才恢复推理设置；其他连接保留宿主当前设置。宿主验收等待遵守暂停、取消和活动时间预算，取消验收协程后保存状态；自定义异步验收器须响应 asyncio 取消，不能阻塞事件循环。

后台记忆：无需压缩的上下文检查不会取消已启动的记忆请求；真正开始压缩时才撤销旧快照任务。历史缩短后，会话摘要的 Token 增长阈值以缩短后的大小为基准，工具调用阈值保持不变。

流式消费：旧 `submit_message()` 流在最终结果后延迟关闭，不会清除新回合的运行状态；取消流时，在其所属子代理清理完成前，后续提交返回 `session_busy`。

停止与旧计划：`request_abort()` 的清理归引擎所有，并发停止请求共享清理；取消一个等待者不会取消清理。清理尚未完成或失败尚未恢复时，引擎保持忙碌，不能开始新回合、切换会话或模型；再次调用停止接口成功清理后才恢复空闲。工具通过授权后、调用处理函数之前再次检查当前停止状态；若已停止，保存未执行的取消回执，不启动操作。计划文件名采用完整 SHA-256；旧 8 位短名和旧用户目录的计划不会在读取时搬移。恢复执行取得写入锁后，旧文件与检查点匹配才复制到新路径，旧文件保留。若内容冲突或旧路径为链接，会明确报错；核对旧文件和检查点，将确认后的内容写入错误中列出的新路径后重试，已有新路径始终优先。

桌面端通过现有事件通道同步停止清理状态，主回合完成/取消不会提前解除忙碌；停止失败保留结果、错误详情和停止重试入口，清理期间禁止追加指令。引擎进程退出时明确转为中断，不将停止失败伪装为成功。

追加指令去重：已应用的 `request_id` 与正文 SHA-256 存入会话元数据 `applied_user_inputs`，不进入模型 Prompt，也不重复保存正文。上下文压缩不删除这些回执；同一 ID、同一正文返回 `applied`，同一 ID、不同正文报错。回执与消息共用检查点，保存失败同时回滚。恢复旧检查点时，从仍保留 `_steering_id` 的原消息补齐回执；升级前已压缩的 ID 从本会话已登记的 conversation_json 归档恢复，仅读取本会话目录的 context-<UUID>.json，不重放原文，也不在只读恢复时写盘。下一次正常保存后不再扫描归档。丢失、损坏或越界归档只记录警告，无法恢复的旧 ID 不会伪报已应用；因此这类旧历史的去重保证只覆盖可验证的回执。

插件启停：`set_plugin_enabled()` 使用配置目录中的 `plugins-writer.lock` 保护完整的读取—修改—保存事务。另一个写入者持锁时会抛出 `PluginError`，调用方可以在其完成后重试；无损坏配置覆盖、隐式后台重试或模型调用。

模型适配器回滚：每次实际注册拥有独立的进程内标识。旧加载器只能撤销自己仍持有的注册，不能覆盖后续加载器或宿主显式替换的结果；失效注册同时从仍有效的回滚目标中移除，避免后续回滚恢复失败插件。回滚快照弱引用跟踪，不新增磁盘配置、模型调用或 Prompt。

插件桌面操作：`RpcContext.start_operation` 在创建任务时检查窗口仍然空闲。即使两个处理器都通过了准备前的 `require_idle()`，也只有一个能取得操作槽；另一个抛出 `ValueError`，不会启动工作或覆盖原任务句柄。

协作档位切换遵守完整的运行占用状态，包括停止清理与上下文压缩。清理期间调用 `set_collaboration_mode` 会拒绝，不重置当前协作运行；待清理完成后重试。
