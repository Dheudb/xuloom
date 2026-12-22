# 追踪与花费

每个任务产生一组 span，交给可替换的导出器；每次模型请求按配置的价格计费，并可为单个任务设置花费上限。

## Span

| kind | 名称 | 主要属性 |
| --- | --- | --- |
| `run` | `xuloom.run` | `xuloom.session_id`、`xuloom.agent_id`、`xuloom.agent_depth`、`xuloom.result.reason`、`xuloom.task.cost_usd`、`xuloom.session.cost_usd` |
| `model` | `xuloom.model` | `gen_ai.request.model`、`gen_ai.usage.input_tokens` / `output_tokens` / `cache_read_input_tokens` / `cache_creation_input_tokens`、`gen_ai.response.finish_reasons`、`xuloom.cost_usd`、`xuloom.usage.source`（`api_usage` 或本地估算）、`xuloom.replayed`（顺序录像或旧的哈希录像回放） |
| `tool` | `xuloom.tool` | `gen_ai.tool.name`、`gen_ai.tool.call.id`；工具返回错误时状态为 `error`。调用 ID 导出为仅在同一 trace 内可关联的摘要，不可用名称以 `unavailable` 代替 |

- 每个 span 带 `start_time` / `end_time`（epoch 秒）和 `duration_ms`。异常、取消以及非 `completed` 的结束原因记为 `status="error"`。异常只写类型，避免把输入和错误原文带进导出器。
- 模型和工具 span 是所在 `run` 的子 span。子代理共享父引擎的 tracer，它的 `run` 挂在启动它的 `agent_tool` span 下，因此整次委派属于同一个 trace。
- 属性名尽量沿用 OpenTelemetry GenAI 约定，所以 JSONL 文件和 OTel 后端里的字段相同。
- 导出器抛出的异常只记录一次警告，不会影响任务。
- 压缩摘要、原生压缩和记忆提取等辅助请求目前不产生 span，但会按所用模型计价，计入任务与会话费用（`engine.auxiliary_usage[用途]["cost_usd"]`），并受任务花费上限约束。

OpenAI Chat 和 Responses 的主请求在服务报告有效缓存命中数时，将总输入拆成净输入和缓存读取。Chat 也识别 `prompt_cache_hit_tokens`。未提供可用明细时仍按服务报告的总输入计价。辅助请求沿用原先的统计口径。

## 单次运行统计

从 v0.3.0 起，`engine.submit_message()` 产生的 `run_metrics` 事件汇总一次运行的数字，位于 `final` 前。使用 `engine.run()` 时可看 `engine.get_runtime_summary()` 里的 `Last run metrics`。追踪导出器收到同一组 `xuloom.metrics.*` 属性。主代理、子代理、恢复和接管各自计量。统计不会加入用户文本、命令、工具参数、文件路径或调用标识。

| 指标 | 统计口径 |
| --- | --- |
| `model_requests`、`model_errors`、`replayed_responses` | 引擎逻辑请求尝试、失败的模型 span、已回放响应。模型切换后的请求单独计数，底层传输重试不拆分，离线回放也会计入尝试 |
| `auxiliary_requests`、`input_tokens`、`output_tokens`、`cache_read_input_tokens`、`cache_creation_input_tokens` | 辅助请求另列。Token 沿用当前引擎的会话用量增量，包括已统计的辅助用量与本地估算 |
| `elapsed_ms`、`model_ms`、`queue_ms`、`tool_ms` | 墙钟时间、模型 span 总时长、从各工具调度事件到进入执行器的累计等待时间、工具处理至回执返回的累计时间（含权限与持久化）。流式与并行操作可重叠，不能相加求总时长 |
| `tool_calls`、`tool_errors`、`repeated_operations`、`stalls` | 经过工具执行器的调用、错误回执或异常、重复观察、触发无进展提醒的次数 |
| `raw_error_rate`、`alias_rate`、`rejection_rate` | 分母为 `attempts`。原始错误合并协议错误与兼容名命中并去重，后两项分别统计兼容名命中和执行前拒绝。解析器拒绝的整条响应按一次尝试计 |
| `repeat_error_rate`、`repair_rate` | 分母为 `protocol_errors`。分别统计复发和下一批可一对一确认的成功修复。跨运行恢复的修复另记 `restored_repairs` |
| `command_starts`、`command_completions`、`command_failure_rate`、`command_duration_ms` | 分别按启动和进入终态计数。失败率以本次进入终态的命令为分母，主动取消、中断另列。累计时长按终态结算，可能跨运行，轮询不会重复计入 |
| `compactions`、`compaction_ms`、`delegation_submissions`、`delivery_checks` | 完成压缩次数、压缩耗时（含失败或取消）、委派预算登记数、交付检查数。登记委派不代表已完成或验收合格 |

各比率按 0 到 1 的小数表示。分母为零时返回 0，表示没有样本。统计仅用于诊断执行行为，评估模型任务质量需要另行核对实际产物。

### 0.3.1 本地任务评测

每个引擎按本次运行生成一组数值。用 `engine.submit_message()` 时可以直接保存 `run_metrics` 事件。用 `engine.run()` 时也可导出单次快照，示例如下。

```python
import json
from xuloom.observability.metrics import last_run_metrics

result = await engine.run(prompt)
with open("evaluations.jsonl", "a", encoding="utf-8") as out:
    print(json.dumps(last_run_metrics(engine), allow_nan=False), file=out)
```

导出的是同一会话最近一次结束的运行副本。切换到没有本次运行记录的会话返回空字典。运行被外层取消时可能没有流式结束事件，可以在清理阶段读取快照。恢复后重新计量，跨运行的趋势需要由评测器自行合并。

| 目的 | 口径 |
| --- | --- |
| 衡量模型原始协议 | `attempts` 按模型调用尝试计，整条响应解析失败计一次。`raw_errors` 包含别名和协议错误并去重。`parser_rejections` 表示解析时已拒绝。`unknown_tool_calls` 统计请求时不可用、歧义或未知的工具，无法仅凭名称判断是否实际存在 |
| 区分兼容和自纠 | `alias_hits` 计兼容名称触发，`compatibility_repairs` 计非缓存且通过执行前检查的别名调用，工具执行本身仍可能失败。`repairs` 计下一批可唯一对应且已成功的更正，跨运行更正另记 `restored_repairs`。兄弟调用、待决、缓存、交付失败和不确定结果都不能证明更正成功 |
| 衡量执行与重复 | `tool_handler_starts` 表示进入处理器。`tool_executions` 排除缓存和明确未执行的回执。调用中途抛错或被取消时，已进入处理器计为执行尝试。`cached_receipts` 计复用次数。`repeated_tool_calls` 按执行摘要与最近 `RuntimePolicy.observation_limit` 个不同摘要比较，统计包括合法轮询的重复调用，绝不据此重试或终止 |
| 分析故障 | `invalid_json`、`argument_errors`、`schema_errors` 按错误代码分别记录。权限、沙箱、Hook 和授权范围变化见 `permission_denials`、`sandbox_denials`、`hook_denials`、`scope_changes`。另有 `tool_timeouts`、`dependency_errors`、`framework_errors`。未知错误代码不会变成新字段 |
| 区分操作和交付 | `tool_execution_failures` 只计已经执行且明确失败的操作。`tool_cancellations`、`tool_interruptions`、`tool_uncertain` 分列。`artifact_delivery_failures`、`filtered_deliveries`、`receipt_failures` 分别表示交付失败、过滤、执行后保存回执失败。各维度允许重叠，不能直接求和 |
| 观察保存 | `persistence_calls`、`persistence_ms`、`persistence_failures`、`persistence_cancellations` 统计引擎保存次数、耗时（含等待）、异常或返回失败、取消。并行保存分别计，同一调用栈的嵌套保存去重。一次保存可能承载多条回执 |
| 观察代理与用户 | `agent_completed`、`agent_cancelled`、`agent_failed`、`agent_interrupted`、`agent_uncertain` 按本次派发并在父运行结束前收到的子任务结局计。父运行结束后仍在执行的任务请另查任务记录。`human_interventions` 计接管标志与成功写入的追加指令条数，普通首条消息、仅排队或撤回的消息、工具审批均不计 |
| 费用与结局 | `cost_usd`、`cost_cny`、`unpriced_requests` 使用本引擎会话增量，不把其他引擎的费用重复归到父引擎。`task_completed`、`task_cancelled`、`task_failed`、`task_waiting`、`task_blocked` 表示引擎终态，预算耗尽归入阻塞。`task_persisted` 表示终态已保存 |

实测时固定任务输入、模型版本、成本和时间上限、授权方式与数据快照。按任务配对比较原始协议错误率、有效交付、等待、人工干预和原币成本，另存盲评或可复核的产物验收结果。模拟服务只验证采集链路，不能推定真实模型提分。

## 导出器

```python
from xuloom import EngineConfig, JsonlTraceExporter
from xuloom.observability import OpenTelemetryTraceExporter

config = EngineConfig(trace_exporters=(JsonlTraceExporter("trace.jsonl"), OpenTelemetryTraceExporter()))
```

导出器是任意带 `export(span)` 方法的对象；`on_start(span)` 和 `shutdown()` 可选，`shutdown()` 在引擎关闭时调用。`span.to_dict()` 给出可序列化的内容。

| 方式 | 说明 |
| --- | --- |
| `EngineConfig(trace_exporters=(...))` | 宿主程序传入 |
| `api.add_trace_exporter(exporter)` | 插件提供，见 [插件](plugins.md) |
| `XULOOM_TRACE_FILE=path.jsonl` | 每个结束的 span 追加一行 JSON；CLI 和桌面端也适用 |
| `XULOOM_TRACE_OTLP=1` | 用 OTLP/HTTP 发送到标准 `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_HEADERS`。需要 `pip install xuloom[otel]` |

`OpenTelemetryTraceExporter(tracer_provider=None)` 默认使用宿主程序已经设置的全局 provider，并保持父子结构。Langfuse、Jaeger、Grafana Tempo 等支持 OTLP 的后端都可以通过它接入。以 Langfuse 为例：

```bash
export XULOOM_TRACE_OTLP=1
export OTEL_EXPORTER_OTLP_ENDPOINT=https://cloud.langfuse.com/api/public/otel
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Basic <base64(public_key:secret_key)>"
```

## 价格

Xuloom 不内置价格表（价格经常变化，不同服务商也不一样），需要按自己使用的模型配置，单位为每百万 token 的原币价格，默认美元；人民币价格加 `"currency": "CNY"`：

```json
// ~/.xuloom/pricing.json
{"models": {
  "claude-sonnet-*": {"input": 3, "output": 15, "cache_write": 3.75, "cache_read": 0.3},
  "gpt-4.1": {"input": 2, "output": 8},
  "@example-connection/example-model": {"input": 28.4, "output": 142, "currency": "CNY"}
}}
```

- `EngineConfig(model_prices={...})` 的同名条目优先于文件。
- 人民币与美元分别累计，不自动换汇。`token_usage.cost_amount` / `cost_currency` 表示本次请求费用，`task_costs` / `session_costs` 与 `engine.session_cost["amounts"]` 保存各币种小计。旧 `*_usd` 字段只表示美元部分；人民币请求的 `cost_usd` 为 `None`，不代表未计价。CLI 状态、桌面每轮费用和上下文栏均显示原币。
- 文件还可以写 `"max_cost_usd": 0.5`，作为没有通过 `EngineConfig` 或 `XULOOM_MAX_COST_USD` 设置时的任务上限。桌面端 **设置 → 费用** 编辑的就是这个文件。
- 键可以是精确模型 ID，也可以是 `fnmatch` 通配符；精确 ID 优先。
- `input_tokens` 不含缓存读写，缓存读写按 `cache_read` / `cache_write` 单独计价。这两项缺省时按 `input` 价格计算，只会高估，不会低估。
- OpenAI Chat 与 Responses 在有效缓存明细可用时，将缓存命中量从输入总数中扣除并单独计价。没有可用明细时按普通输入计价。
- 文件不存在时仍可正常运行并显示未计价；文件损坏时明确报错，修复后再启动任务，不能将无法读取的预算当成没有预算。
- 模型价格和两种币种的上限来自同一个文件快照。保存价格与备份设置导入共用 `pricing-writer` OS 锁，导入回滚期间其他写入会明确返回忙，请稍后重试；不会报告成功后再丢失保存。省略人民币上限的旧调用在锁内保留当前值。

已计价的费用会出现在：

- `token_usage` 事件的 `cost_usd`、`session_cost_usd`、`task_cost_usd`；
- `engine.token_usage_history[*]["cost_usd"]`（没有价格时为 `None`）；
- `engine.session_cost`（随会话保存，`unpriced_requests` 统计未计价的请求数）；
- `/status` 输出和 span 属性。

从录像回放的响应（`ReplayModel` 或旧的哈希录像）费用为 0。回放仍记录 Token，未配置价格时也不增加 `unpriced_requests`。费用上限不会拦截离线回放。实时模型和普通 `ScriptedModel` 保持原计价和预算规则。

## 任务花费上限

上限是**停止条件，不是账单保证**：达到上限后不再发出新的请求，但无法让最终账单绝不超过设定值。

```python
EngineConfig(max_cost_usd=0.50, max_cost_cny=5)  # 或 XULOOM_MAX_COST_USD / XULOOM_MAX_COST_CNY
```

- 上限按“任务”计算：顶层引擎每开始一个新任务就清零。当前任务的花费随会话保存，程序重启后恢复（resume）同一任务时继续累计，不会清零。
- 子代理共享父任务的计数器和上限。
- 人民币上限为 `max_cost_cny`（配置文件同名），和美元独立检查；设置任一预算时，所有使用的币种必须有对应预算，否则拒绝新请求，不进行隐式汇率换算。旧配置仍默认 USD。
- 评测报告新增 `costs` 原币小计；`max_cost_usd` 检查遇到人民币消费时不判为通过，避免把人民币费用当成零美元。
- 每次模型请求之前检查。已达到上限、即将调用的模型没有价格，或本任务已有未计价的请求时，任务以 `cost_limit` 结束（CLI 退出码 8），不会发出这次请求。设了上限却无法计价时一律拒绝，避免花费不受控制。
- 压缩和记忆提取在发出每个请求前也做同样的检查；任务在压缩前就已达到上限时，直接以 `cost_limit` 结束，不再压缩。
- 已经发出的请求不会被中断。最后一次请求、并行子代理同时在途的请求，都会完成并计费，所以最终花费可能超过上限；并行越多，可能超出越多。
- 费用按 `pricing.json` 的价格计算；服务端没有返回用量时按估算 token 计。实际金额以供应商账单为准，需要硬性额度时请同时在供应商后台设置。

数值边界：价格对象的输入和输出价均为必填的非负有限数值，缓存价可省略。价格与预算不接受布尔值；0 是有效数值，零预算会在新请求前触发停止，不能用 `false` 表示关闭预算（关闭应使用 `null`/`None`）。

## 模型服务错误诊断

模型失败回执可增加 diagnostic，含 category、retryable、error_type、http_status，以及可用且通过格式检查的 provider_code 和 request_id。元数据随既有 last_run_result 保存；桌面活动显示可展开的“模型服务错误”，不会一律引导修改模型设置。HTTP 200 后的流内错误也可分类，HTTP 413 等未单独处理的状态不会只剩异常类名。

只保存允许字段，不保存原始响应正文、输入提示、所有请求头或 URL。未知供应商数字错误码保留原码，不猜测具体含义。若服务没有返回错误码或请求 ID，不能补造。

Anthropic 兼容流在未出现内容块或工具调用时，明确的流内过载/限流最多额外尝试一次非流式请求；保留原 HTTP 连接的服务错误，不用自动换线绕过拒绝。永久错误不走这次恢复，已有输出或工具动作时保留中断现场、不重发请求。既有 SDK 对普通 HTTP 请求的重试配置仍适用，此次并非重写全部供应商重试策略。
