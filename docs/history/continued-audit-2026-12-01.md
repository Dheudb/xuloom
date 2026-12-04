# 持续缺陷审查汇总（2026-12-01）

基线：提交 `43a97a523530040396de26ba07231e00a34bf999` 上的未提交工作区。目标是继续发现、复现、修复现有功能缺陷，不新增大功能。此次未调用真实模型，未更新用户 EXE、提交或发布。用户取消了持续目标，并限定最后两轮审查。两轮已完成：第一轮修复服务整体退出的两个问题，第二轮未发现新的可复现缺陷；最终验证已完成，按用户要求停止继续审查。当前检查范围内无未处理的已确认缺陷，不作不存在未知缺陷的保证。

## 检查范围与证据

| 范围 | 已确认并修复 | 主要证据 |
| --- | --- | --- |
| 会话和执行归属 | 旧流清理覆盖新回合；停止清理期间提前空闲；失败后失去重试入口；删除历史被旧引擎关闭时重新保存 | streaming_ownership、abort_boundaries、deleted_session_lifecycle 及桌面停止状态回归 |
| 恢复和计划 | 只读加载写计划；恢复失败需回滚；跨连接历史覆盖思考设置；短计划名碰撞与旧计划归属 | session_restore_boundaries、plan_identity、runtime_connections |
| 持续目标 | 等待验收不响应暂停/停止/预算，以及错误切换会话 | goals、noninteractive_cli |
| 上下文、记忆和追加指令 | 无需压缩却取消记忆任务；高水位失效；压缩后丢失指令去重身份；兼容旧归档迁移 | compaction_memory_boundaries、steering_compaction、replay_auxiliary |
| 插件与扩展 | 并发启停丢修改；适配器加载回滚覆盖新注册或复活失败注册；异步准备后覆盖运行句柄 | plugin_settings_atomicity、adapter_rollback、plugin_operation_ownership |
| 价格和预算 | 导入回滚覆盖并发保存；读取混用配置版本；省略人民币上限覆盖新值；损坏文件静默关闭预算；布尔/缺失数值错误 | pricing_atomicity、price_validation_boundaries、价格和观测性现有回归 |
| HTTP 服务 | 回复交付空档接受新任务；关闭失败移除会话；调用方取消中断清理；首次关闭失败跳过其他会话；整体退出被取消遗留连接；退出期间接受新会话 | server_ownership、server、stage4_review、search_and_core_fixes，相关 33 项通过，合并第二轮配置/恢复回归共 62 项通过 |
| 搜索和网络 | 抽查生成请求换线限制、只读抓取重试、重定向校验、诊断脱敏；没有新增已复现缺陷 | network_routes、web_network 源码；model_network、search_network 等现有故障测试 |
| 媒体和远端 | 抽查提交前落盘、未知提交去重、回执绑定、下载恢复、远端身份和断线未知状态；没有新增已复现缺陷 | media/tool、generation、agents/remote_worker、remote/proxy；本地假服务及 SSH 回环测试 |
| CLI、桌面与 Core | 公开入口、终端清理、停止状态、插件操作与共享能力限制 | Python 全量、桌面逻辑 108 项、选定隐藏窗口 E2E、此前 Full/Core 构建 |

各定向集合有重叠，不相加为独立测试总数。每个产品缺陷先有失败复现，再修复并通过回归。过程中也修复了读取用户配置的测试隔离和依赖错误记忆取消行为的测试脚本，不通过放宽产品正确性断言来消除失败。

## 最终验证

最终冻结源码全量：**1677 项，1559 项通过、118 项跳过、0 失败，1121.026 秒，退出码 0**。日志 `desktop/build/final-two-rounds-full.log`，退出记录 `.exit`。结束后逐项核对 `final-two-rounds-manifest.json` 的 690 个源码/测试文件，全部未变化；最终运行期间只更新文档和忽略的状态记录。

此前执行期间仍有源代码修改的全量运行只算中间证据。最后两轮定向回归 62 项通过；集合与全量重叠，不额外相加。

已完成：Ruff 全仓通过；Mypy 89 文件通过；git diff --check 通过（既有 LF/CRLF 自动转换提示不是检查失败）；桌面逻辑 108/108 通过。相关隐藏窗口 E2E：cost、sessions、shutdown、media、steering、extensions、extension-entry 均通过；更早阶段还完成 goals、session-ownership、models、streaming、subagent-completion、remote-navigation、remote-settings。最后两轮只改服务器模块及其测试，不改变这些桌面被测代码。不宣称运行了所有桌面 E2E，也未验证新的安装包。

## 轻量性和兼容边界

没有新增依赖、默认 Prompt、默认模型调用或常驻监督进程。新增代码主要是所有权检查、事务锁、配置校验及回归测试。

持久变化有三类：追加指令在现有会话元数据中增加 UUID→SHA-256 回执；价格和插件设置复用现有 SessionLock 机制；计划使用完整会话哈希命名，保守迁移旧文件。其余关闭/删除标记保留在进程内。缺失或损坏的旧压缩归档无法补出确证回执；日志会说明，不能伪造已执行记录。损坏价格文件现在阻止任务启动，需先修复配置，避免静默去掉预算。

完整证据和迁移说明：

- [会话生命周期](session-lifecycle-audit-2026-12-01.md)
- [停止与计划边界](stop-plan-boundaries-2026-12-01.md)
- [配置事务与旧回执](configuration-receipt-audit-2026-12-01.md)
- [删除、档位和数值](deletion-cli-audit-2026-12-01.md)
- [HTTP 服务归属](server-ownership-audit-2026-12-01.md)

## 不能据此证明的事项

- 本地脚本和模拟 API 不能证明真实供应商的成功率、模型自主协作质量或成本。
- 回环 SSH 不等于跨物理机器、大规模集群和公网断网验收。
- 未在本轮验证 Linux/macOS 成品和全部外部 Agent CLI。
- 不配合 asyncio 取消的第三方扩展不能由本轮代码强制终止；已发送外部操作仍需供应商回执判断结果。
- 审查与回归能证明已复现问题被覆盖，不能数学证明任意输入及并发时序下完全没有未知缺陷。
