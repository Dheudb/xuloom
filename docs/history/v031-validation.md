# 2026-12-22 · Xuloom 0.3.1 本地验收

基线为 `863176deea9cba6ddbf57f064d8a6f7e2832d36b`，工作区从干净的 0.3.0 开始。[详细中文报告](v031/report.html)包含 26 项逐条验证、样本量与性能对照、回归计数、实际安装目录、回滚和限制。原始数值按 [基线](v031/before/tools.json) 与 [候选](v031/after/tools.json) 记录，另有会话 [基线](v031/before/sessions.json) 和 [候选](v031/after/sessions.json)。复现入口见[开发指南](../development.md)。

## 故障验证范围

| 场景 | 本地自动化证据 |
| --- | --- |
| 执行前退出、发生副作用后退出、回执确认后退出、重启配对 | `test_crash_recovery` 子进程和临时文件，`test_receipt_store` |
| 执行中取消、确认中取消、写入失败、超时后更换调用 ID | `test_tool_publication`、`test_runtime_checkpoints`、`test_consumer_cancellation` |
| 日志与快照损坏、原子替换异常、并发读取、冲突写入 | `test_receipt_journal`、`test_session_journal`、`test_session_ownership` |
| 消息接管、子代理退出、邮箱竞态和命令异常 | `test_steering`、`test_long_task_failures`、`test_recovery_concurrency`、`test_command_sessions`、`test_worker_ownership` |

工具协议通过 `python scripts/sample_tool_protocol.py` 在两版中各运行一次。适配器和本地回环 CLI 各两次请求，工具参数名、工具声明字节数、角色顺序、调用与结果 ID 的抽样一致。记录只含请求形状与计数，未接入真实提供商。真实模型完成率、错误率、子代理选择和成本收益仍需独立任务级实验。
