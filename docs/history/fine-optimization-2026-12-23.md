# Xuloom 精细优化实现与验收

2026-12-23 · Windows 11 x64 · Python 3.12.16 · 基线 `af2b2233192f0e8b116659e8d50854400305cbbc`

本轮落实工具结果热路径、检查点等价性、提示词整理、子代理资源共享和离线轨迹评测五类优化。实现保持原有权限、计划守卫、工具配对与恢复语义；以下数字只对应本次工作区和本机离线环境。

## 实现内容

### 1. 工具结果 reader 懒解析

- 短字符串结果不再提前构造归档回读工具的名称映射。
- 仅大结果回读路径在事件循环线程解析当前引擎的 reader，沿用既有工具可见性来源，没有增加第二套缓存。
- 回归覆盖普通短结果、大结果以及延迟读取时的名称可见性。

### 2. 检查点等价性优化

- 新增工具结果是否已完全落定的判断。只有普通工具结果纯投影、结果回执已持久化、反馈与协作状态不变、无 `AfterToolUse` Hook、无 inbox/abort/mailbox 状态且不是缓存回执时，才省略结果投影后的重复检查点。
- 回执屏障仍独立提交；候选最终答案和 `completed` 状态仍分开保存。含附加反馈状态的投影保存失败会阻止下一次模型请求。
- 子进程强杀恢复覆盖 `before_execution`、`after_effect`、`after_result`、`after_pairing`、`after_final_answer` 五个边界。没有将其他未单独覆盖的 Hook 或并行只读边界计为独立强杀用例。

### 3. 提示词去重与通用化

- 删除上下文附件中重复注入的完整计划工作流，仅在进入计划状态及之后每五轮提供稀疏提醒。
- 完整计划工作流只保留系统提示词来源，并改为领域中立的表达。
- 精简内置子代理、角色运行时和执行模式中的重复说明及工具清单；执行层计划守卫和权限约束未放宽。

### 4. 子代理共享管理器构造

- 本地子引擎构造时通过内部共享集合直接注入 11 个运行时管理器，不再先创建然后替换。
- 借用的会话管理器不归子引擎所有，子代理关闭或切换会话不会释放父会话写锁。
- 消息、进行中工具、计划、待办、权限记忆及一次性批准仍保持父子独立；保留旧共享入口的兼容路径。

### 5. 离线任务轨迹评测

- `CaseResult` 增加 `tool_calls`、`duplicate_tool_calls`、`tool_trace`，新增 `tool_sequence`、`max_tool_calls`、`max_duplicate_tool_calls` 检查。
- 轨迹只记录主引擎工具的调度、启动和结果事件，以及名称、调用 ID、执行和交付状态。相同调度事件只计一次，重复计数针对已经启动且名称和规范化输入相同的调用。
- 不导出工具参数、结果正文或输入指纹。离线轨迹能够检查调度行为，但不能替代真实模型任务质量评估。

## 聚焦回归与静态检查

以下 10 个模块共 **126 项全部通过**，耗时 50.152 秒：

```bash
./.venv-mcp/Scripts/python.exe -m unittest \
  tests.test_result_delivery tests.test_runtime_checkpoints tests.test_crash_recovery \
  tests.test_neutral_framework tests.test_request_boundary_audit tests.test_collaboration \
  tests.test_agent_lifecycle tests.test_engine_shutdown tests.test_replay_eval \
  tests.test_long_task_failures
```

实际运行时按仓库要求为 Node 测试补充了本机 Node.js `PATH`。另完成共享资源与所有权组合复测，其中 `tests.test_runtime_ownership` 最终单独 7 项通过。

- `ruff check .`：通过。
- `mypy`：109 个源文件无问题。
- `scripts/gen_engine_state.py --check`：通过。
- `scripts/check-python-names.py`：290 个 Python 模块通过。
- 引用一致性隔离测试 14 项通过；清除宿主 `GIT_CONFIG_*` 后 Git 状态测试 8 项通过；补充 `COMSPEC` 后外部代理与 CLI 安装测试共 32 项通过、5 项跳过。

## 官方隔离验收

使用仓库官方入口，以 3 个 worker 运行；按本机环境补充 `COMSPEC` 和 Node.js `PATH`：

```bash
./.venv-mcp/Scripts/python.exe scripts/check_local.py \
  --allow-dirty --jobs 3 \
  --output desktop/build/fine-optimization-validation.json
```

| 分组 | 运行数 | 结果 | 耗时 |
|---|---:|---|---:|
| part 0 | 776 | 通过，23 项跳过 | 624.7 秒 |
| part 1 | 825 | 通过 | 342.81 秒 |
| part 2 | 782 | 2 个环境启动错误 | 387.64 秒 |
| 合计 | **2383** | **129 项跳过，2 个错误** | 父进程 640.92 秒 |

除下述 2 项外，其余按结构化报告通过；没有功能断言失败。两项均在启动 `pwsh -NoProfile -File ...` 时抛出 `FileNotFoundError: [WinError 2]`，尚未进入被测更新逻辑：

1. `test_package_content.PrunedUpdateTests.test_changed_file_and_forbidden_targets_are_rejected_before_any_replacement`
2. `test_package_content.PrunedUpdateTests.test_retired_files_roll_back_with_failed_update_and_retry_is_safe`

本机只有 Windows PowerShell，没有测试要求的 PowerShell 7 `pwsh`。本轮没有为消除该环境限制安装系统软件，也没有把这轮验收称为全量全绿。

最终汇总和各分组 JSON、日志保存在 `desktop/build/fine-optimization-validation*`。验收后逐项重算报告中的源码 SHA-256，变化列表为空。`--allow-dirty` 仅用于包含未提交修改的本地诊断，报告中的 `cleanSource` 为 `false`，因此这不是干净发布认证。

## 未覆盖范围

- 未使用真实付费模型，也未执行 A—E 单变量任务质量对照。不能据此声称提示词精简已经提高真实任务成功率或降低实际费用；后续应在获准模型连接上固定任务、模型和参数，仅改变一个提示词变量进行对照。
- 未提交代码，未更新已安装的桌面程序。
- 工作区原有的未跟踪文件 `debug_mcp_hang.py` 不属于本轮改动。
