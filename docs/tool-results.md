# 工具结果协议（v0.3.1）

工具的返回契约决定执行状态。模型看到的文本、图片预览、归档路径和 Provider 的错误标记都是这个结果的投影。读取日志时，正文开头的 `Error:`、`Permission denied`、`Status: error` 都是普通数据。

## Python 接口

```python
from xuloom import ToolResult, tool

@tool(read_only=True)
def ticket(number: int) -> ToolResult:
    """Look up a ticket."""
    if number < 1:
        return ToolResult.failure("Use a positive ticket number.", error_code="invalid_arguments")
    return ToolResult.success({"number": number, "status": "open"})
```

只要普通业务值就可以直接返回字符串、字典、列表或其他能转为 JSON 的值。函数工具返回 `None` 时沿用空文本。通过 `ToolResult` 可明确声明成功、失败、元数据与交付异常。需要发送原生图像或文档时，显式返回 `ToolResult.success([{"type": "text", "text": "说明"}, image_block])`，其中 `image_block` 使用受支持的原生块格式。工具应在返回前完成对结果的所有修改，元数据只放小型 JSON 值，不附加凭据、模型内部推理、原始媒体或未脱敏异常。

| 字段 | 含义 |
| --- | --- |
| `execution_status` | `not_executed` 未执行，`running` 已启动未结束，`success` 已成功，`failed` 已失败，`cancelled` 已取消，`interrupted` 已中断，`uncertain` 无法确认影响 |
| `execution_started` | 操作是否已开始。明确的 `not_executed` 自动设为假。启动过的操作即使失败或取消，也可能产生部分影响 |
| `content` | 文本、JSON 值或原生内容块。归档和截断只影响展示 |
| `metadata` | 可选的小型结构化证据。供回执与工具逻辑使用 |
| `error_code` | 稳定、可机器读取的失败原因。直接使用 `ToolResult.failure` 默认返回 `execution_failure` |
| `delivery_status` | `delivered` 正常交付，`failed` 编码或存储等交付异常，`filtered` 受模型输入能力限制 |
| `is_error` | 兼容现有调用方的派生信号。执行未成功且未在运行，或交付受阻时为真。不能据此判断原操作是否发生 |

例如写入已经成功，但确认内容无法编码时，可以返回 `ToolResult("已写入，请先核对现有文件，不要重复提交。", delivery_status="failed", error_code="artifact_delivery_failure")`。执行仍是 `success`。当无法确认远端是否已经完成时，使用 `execution_status="uncertain"` 并说明核实办法。不能由交付失败、断流、超时或取消推断可以重放副作用。回执持久化本身失败时，由引擎保留未决证据，不能向调用方承诺严格一次执行。

## 旧工具与迁移

- `@tool` 继续将一般业务字典转成 JSON。单独的 `ok`、`status`、`error` 或 `is_error` 不控制执行。完全符合旧版四字段契约的字典保留旧状态，即布尔 `ok`、布尔 `is_error`、`content` 和字典 `metadata`。业务记录若恰好同形，可显式包装为 `ToolResult.success(record)`。继承 `BaseAgenticTool` 的旧工具可继续返回 `build_tool_result`，兼容带额外字段的旧回执。
- 普通字符串不再采用错误前缀推断。旧插件若只返回错误文案，应改为 `ToolResult.failure`。内置工具对仍需保持原字符串或列表 API 的路径，在生产端用带状态的 `ToolErrorText` 或 `ToolErrorBlocks` 兼容。外部边界统一转成结构化回执。迁移完原始调用方后即可删除这些内部兼容类。
- 命令工具的短 JSON 控制回执保留原结构。长回执把完整正文写入归档，预览保留任务标识、退出码与必要诊断。状态读取限于命令工具自身契约，不扫描命令输出正文。
- 按工具调用标识、发起消息及权限范围匹配历史回执。不要用文本重新判断已保存的旧回执，也不要从残缺历史中猜测未执行。Provider 接收各自支持的结果块，内部诊断字段由引擎保存。

## 归档、媒体与取消

默认超过 5,000 个字符的文本使用原子写入，阈值可由 `EngineConfig.runtime_policy.spill_threshold_chars` 调整。Skill 继续遵循该次请求的长度设置。原始操作状态先归一化，再处理模型能力过滤、正文预览与归档。写盘失败时保留完整文本和独立的交付错误。文件已写好但索引登记失败时保留其引用。媒体被过滤时原始操作结果仍可核实，模型收到原因提示，不会得到被过滤的媒体数据。

同一事件循环共享两个归档与媒体处理名额。耗时的文件写入、Base64 解码、尺寸校验、摘要与图像快照在工作线程执行。登记回到事件循环。重复图片只在本次回执内复用校验结果，原始顺序和各自标签不变。图像预览保留原有 20 MiB、4,000 万像素、格式与路径检查，不自动下载外部地址。预览失败会记录在媒体证据中，不会覆盖原始执行状态。取消期间等待已提交的工作退出再释放名额。

短字符串结果直接交付，不解析归档回读提示所需的 `file_read_tool` 名称。只有进入大结果处理路径时，才在事件循环线程通过现有 `current()` 解析名称，再把字符串交给归档工作线程；没有新增词表缓存，也不在工作线程访问引擎。已有 `_wire_tools` 的请求路径本来就直接复用映射，因此这项改动主要消除未准备映射的 SDK／宿主短结果调用的冗余可见性计算，不能据此宣称所有工具调用都有固定比例的性能提升。

回归入口为 `python -m unittest discover -s tests -p "test_result_delivery.py" -v`。用例覆盖显示前缀、归档边界、结构化失败、业务 JSON、原生媒体、归档与索引故障、取消结算和并发上限。
