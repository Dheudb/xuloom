# 生命周期 Hook

Hook 在任务的固定节点运行，可以观察、为模型补充上下文，部分事件还能拦截或改写操作。有两种写法，可以同时使用：

- **配置文件**：`<工作区>/.xuloom/hooks.json`，模板或外部命令；
- **Python 回调**：`engine.add_hook(event, callback)`，或在[插件](plugins.md)里 `api.add_hook(...)`。

## 事件

| 事件 | 时机 | 除观察和补充上下文外还能 |
| --- | --- | --- |
| `SessionStart` | 会话第一次运行、首个模型请求之前 | — |
| `UserPromptSubmit` | 新任务即将发送 | `block`：拦截，本次以 `hook_blocked` 结束，不调用模型 |
| `BeforeToolUse` | 工具执行前 | `reject`：拒绝执行；`updated_input`：改写参数 |
| `AfterToolUse` | 工具结果保存后 | 补充的上下文出现在下一次模型请求中 |
| `PostSampling` | 一轮最终回答生成后（旧名 `PostSamplingHook`） | — |
| `Stop` | 接受最终回答前（旧名 `StopHook`） | `block` / `retry`：附带原因让模型继续 |
| `TurnEnd` | 一轮成功结束 | — |
| `TurnError` | 一轮出错或被取消 | — |
| `PreCompact` / `PostCompact` | 上下文压缩前 / 压缩改变历史后 | — |
| `SubagentStart` / `SubagentStop` | 子代理记录创建 / 进入结束状态 | — |
| `SessionEnd` | 引擎关闭 | — |

所有事件的载荷都包含 `event`、`session_id`、`agent_id`、`agent_role`、`cwd`、`mode`，另有事件自己的字段，例如 `prompt`、`tool_name`、`tool_input`、`status`、`final_answer`、`error_type`、`subagent`。

## Python 回调

```python
def guard(payload):
    cmd = payload["tool_input"].get("command", "") or " ".join(payload["tool_input"].get("argv") or ())
    if cmd.startswith("rm -rf"):
        return {"decision": "reject", "reason": "不允许递归删除"}

engine.add_hook("BeforeToolUse", guard, tools=["command_tool", "bash_tool"])
engine.add_hook("AfterToolUse", lambda p: {"context": "修改文件后请运行测试"}, tools=["file_edit_tool"])
handle = engine.add_hook("Stop", check_answer)   # 可以是 async 函数
engine.remove_hook(handle)
```

回调接收载荷的副本，返回 `None`（只观察）或字典：`decision`、`reason`、`context`（作为系统提醒加入对话）、`updated_input`（仅 BeforeToolUse）。可用 `tools=[...]`、`modes=[...]` 过滤。

`updated_input` 是完整替换，`{}` 表示明确清空参数，不回退到模型原参数；模板的 `input_patch` 则是局部合并。改写后继续进行工具参数校验和权限检查：缺少必填参数会拒绝执行，全为可选参数的工具可使用其默认值。

`context` 的去向：`SessionStart`、`UserPromptSubmit`、`TurnEnd` 立即加入对话；`BeforeToolUse` 附在该工具结果前；`PostSampling` 记为采样后提醒；其余事件（`AfterToolUse`、`Stop`、`TurnError`、`PreCompact`、`PostCompact`、`SubagentStart`、`SubagentStop`）进入同一个队列，在本会话的下一次模型请求前加入，例如出错重试的那次请求。`SessionEnd` 的 `context` 不再使用。

普通观察事件的回调抛出异常时只记录异常类型。**BeforeToolUse**：回调出错或返回无效结构时拒绝这次工具调用。该事件允许 `None`、空字典，或只含 `decision`、`reason`、`context`、`updated_input` 的字典；决定只能是 `allow` / `approve` / `continue` / `reject` / `deny`，参数改写必须为字典，原因与上下文必须为文本。未知字段或拼错决定不会被当作放行。`tools` 和 `modes` 必须是名称集合，不能传单个字符串。

交互式 CLI 的只读审查回合保留 BeforeToolUse 的拒绝决定。审查期间忽略该事件的参数改写及附加上下文，暂停其他生命周期 Hook。BeforeToolUse 配置格式无效时，审查会拒绝对应的工具调用。

## 配置文件

```json
{
  "UserPromptSubmit": [{"content": "本项目使用 pnpm，不要使用 npm。"}],
  "BeforeToolUse": [{"tools": ["command_tool", "bash_tool"], "behavior": "reject", "content": "此工作区禁止命令执行"}],
  "AfterToolUse": [{"type": "command", "command": "python scripts/lint_changed.py", "tools": ["file_edit_tool"]}],
  "Stop": [{"type": "command", "command": "pytest -q"}]
}
```

- 模板 hook：`content` 支持 `{字段名}` 占位；`behavior` 取该事件支持的决定。
- `BeforeToolUse` 配置必须是规则对象列表，当前只支持模板（可观察、拒绝或改写参数）；可执行检查请用 Python 回调。配置为 `type: "command"` 会明确拒绝对应工具调用，不会假装已运行检查。模板 `behavior` 支持 `allow` / `approve` / `accept` / `continue` / `observe` 和 `reject` / `deny` / `block`；错误结构、未知行为和无效参数改写均拒绝执行，普通任务和只读审查一致。
- 其他支持命令的生命周期事件：载荷以 JSON 从标准输入传入，工作目录为工作区。标准输出第一行若是 JSON，读取 `decision`、`reason`、`context`；退出码 2 表示 `block`。超时默认 120 秒。系统执行隔离开启时命令 hook 不执行。
- `StopHook`、`PostSamplingHook` 等旧键继续有效，与新名称合并执行。

`Stop` / `StopHook` 每个用户任务最多追加两次修正请求；第三次检查仍返回 `block` / `retry` 时，以 `stop_hook_blocked` 停止并保留已有回答和操作。不会把未通过的检查当作完成；后续新任务重新计数。

## 明确交付条件与检查失败

宿主或插件可通过 `Stop` 提供明确的文件、测试及其他验收条件。只有检查实际通过才允许结束；普通回复的 `completed` 仍表示引擎正常结束，不代表自动证明科研结果正确。

`Stop` Python 回调抛异常、返回无效结构，或配置不可读、模板行为写错时，不再跳过检查并接受完成。命令型 Stop 检查必须以 0 退出后才可接受放行 JSON；失败、无法启动、超时及无效决定均阻止完成。同步 API 无法执行命令检查时同样返回阻塞，调用方应使用异步入口。

这是一项兼容性调整：过去命令型 Stop 检查以 1 等非零码退出可能被忽略，现在会阻止完成。检查只用于观察通知时，请放到 `TurnEnd` 等观察事件。已有的结束检查纠正次数、停止及 `stop_hook_blocked` 回执继续使用；已执行操作不会因检查失败而重放。
