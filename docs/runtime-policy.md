# 运行策略

`RuntimePolicy` 是不可变的引擎级配置。Python 宿主可为不同实例设置不同阈值。每个本地子代理继承父引擎的策略，仍受自己的任务范围、权限和预算约束。桌面端沿用默认值。

```python
from dataclasses import replace
from xuloom import EngineConfig, QueryEngine, RuntimePolicy

config = EngineConfig(runtime_policy=RuntimePolicy(max_turns=200, main_stall_after=4))
short = config.replace(runtime_policy=replace(config.runtime_policy, max_turns=40))

async def inspect_limits():
    async with QueryEngine(config) as first, QueryEngine(short) as second:
        return first.config.runtime_policy, second.config.runtime_policy
```

也可将 `runtime_policy=` 直接传给 `QueryEngine`，覆盖传入的 `EngineConfig` 中的同名字段。`EngineConfig.to_public_dict()` 包含策略数值。策略字段只接受正整数，拒绝布尔值、浮点数和越界值。`worker_block_after` 必须大于 `worker_stall_after`。

| 字段 | 默认值 | 上限 | 作用 |
| --- | ---: | ---: | --- |
| `max_turns` | 1,000 | 1,000,000 | 单次推理循环的默认轮数上限 |
| `main_stall_after` | 3 | 10,000 | 连续整批重复达到该次数时首次提示主代理 |
| `main_stall_interval` | 12 | 10,000 | 首次提示后，仅在连续重复数达到该值的整数倍时再提示 |
| `worker_stall_after` | 3 | 10,000 | 只读子代理收到进展提醒的连续重复批次数 |
| `worker_block_after` | 5 | 10,000 | 只读子代理连续重复达到阈值时保留记录，向父代理报告 `blocked` |
| `observation_limit` | 512 | 65,536 | 进展判断保留的不同证据摘要数。评测中的重复调用统计也使用这个窗口大小，单独计数 |
| `prior_turn_receipts` | 12 | 1,024 | 切换用户轮次时，近期工具活动列表合计保留的旧回执条数。当前轮回执完整保留 |
| `spill_threshold_chars` | 5,000 | 1,000,000 | 普通工具正文超过该字符数时归档。Skill 读取沿用请求指定的长度 |
| `output_escalation_after` | 2 | 1,000 | 模型输出因 `max_tokens` 被截断后，累计恢复达到该次数时尝试一次提高输出上限 |

## 生效顺序与边界

- 推理轮数先采用框架已有的显式任务覆盖值，再读取 `XULOOM_MAX_TURNS` 的数字或 `unlimited`，其余情况使用当前实例的 `max_turns`。环境变量在构造循环状态时读取。配置转储展示实例设置，环境变量和本次任务覆盖值可能改变实际轮数。
- 输出提升受模型上限与会话剩余输出预算限制。工具协议错误仍可多次自纠。运行策略不授权重放操作，也不改变权限、进程终止范围或存储格式。增量日志头部保护 `MAX_HEAD_BYTES` 固定为 1 MiB，较小的快照还会进一步限制头部。
- 主代理默认在连续整批重复第 3、12、24 次等节点收到提醒，始终保留继续调查的选择。新的用户轮次重置证据窗口。缓存命中、未执行回执、新证据和正常轮询会打断连续重复计数。收到新指令或取消时优先处理接管或停止。
- 搜索词变化但返回相同命中内容，仍可能得到相同摘要。不同查询分别未命中时，保留各自的负面证据。重复失败的命令只比较新的启动尝试，调整超时时间会形成新的尝试。运行时间长、后台进程仍在运行、查询进程状态本身都不会触发停滞阻断。
- 只有显式启用 `workflow-json-v1` 的技能会收集相应工作流信号。若首次返回时命令仍在运行，回复前再检查属于当前代理并已结束的命令。只处理完整输出中的控制信息，不等待在运行的进程，不自动执行输出中的命令。

进一步了解[工具结果归档和交付](tool-results.md)与[评测指标](observability.md)。
