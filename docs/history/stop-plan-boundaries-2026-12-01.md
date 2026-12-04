# 停止边界与计划文件身份深入复核（2026-12-01）

## 范围

这是 [上一轮生命周期复核](session-lifecycle-audit-2026-12-01.md) 之后的追加审查。基于同一未提交工作区，继续检查已有测试遗漏的生产入口；上一轮通过不等于所有缺陷已排除。本轮无远端模型调用、EXE 更新或 GitHub 发布。

## 确认的问题

| 问题 | 复现与影响 | 修复 |
| --- | --- | --- |
| 公共停止清理没有独立归属 | 让后台清理等待事件后，新回合仍执行、load_session 仍成功；取消 request_abort 的等待者还会取消清理。三个测试修复前失败 | 引擎持有共享且 shield 的停止任务；清理期间保持忙碌，并发停止共享一次清理，调用方取消不丢失清理任务 |
| 后端停止失败后错误恢复空闲（含桌面） | 故障注入使后端 close 报错，后端句柄仍被持有，但引擎被判空闲，可以丢失清理归属 | 保持忙碌直到显式重试停止并成功清理；期间拒绝新任务与会话切换。桌面不因主回合结束提前恢复空闲；清理失败保留停止按钮供重试，并禁止追加指令 |
| 授权完成和实际执行之间缺少停止复查 | 用真实工具管线、受控授权回调及临时目录，停止之后放行授权，file_write_tool 仍写出文件 | 授权返回后、调用工具处理函数之前，复查当前回合/清理任务的停止状态；保存 executed=false 的取消回执，不启动操作 |
| 计划文件短哈希碰撞 | audit-session-83874 与 audit-session-116975 的 SHA-256 前八位均为 97ec397d；两个 PlanManager 指向同一文件，写入会相互覆盖，计划权限也无法区分 | 文件名采用完整 SHA-256；不同会话拥有独立文件与权限路径，清除一个计划不影响另一个 |
| 读取计划路径隐式迁移旧文件 | 在隔离 HOME 的旧 .xuloom/plans 放入计划，仅取得恢复会话的计划路径就把旧文件搬走 | 路径查询不再迁移文件；旧位置/短名文件的检查与复制放入持有写入锁的恢复阶段，保留原文件 |

碰撞是构造数据上的确定性复现，不表示已确认用户真实历史发生过碰撞。本轮没有读取真实用户会话来制造复现。

## 旧计划兼容

正常情况：旧计划与会话检查点的内容一致，取得写入锁后复制到完整哈希的新路径，旧文件保留。只读查看只使用检查点的内容，不移动旧文件。

冲突情况：旧文件与检查点不一致，或旧文件/目录为符号链接，恢复执行会明确报错，既不覆盖旧文件，也不猜测其归属。核对旧文件与检查点，将确认后的计划放入错误信息给出的新路径后重试；新文件优先。此规则也保护未写入检查点的手动修改。短名旧文件可能无法唯一归属，因此不会随迁移盲目删除，属于明确保留的旧数据。

## 验证

环境：Windows，Python 3.12.14，Node 24.14.0；基于提交 `43a97a523530040396de26ba07231e00a34bf999` 的未提交工作区。8 项桌面 E2E 验证源码 Full 端；Core 本轮完成共享逻辑检查与前端构建，未更新或验收已安装的 EXE。

最终 Python 全量：**1637 项，0 失败，118 项跳过**（实际执行通过 1519 项），1053.625 秒，进程退出码 0。日志：`desktop/build/deep-verified-full-python.log`。跳过项不计为已验证通过。

本次最终运行开始前记录了 682 个源码/测试文件的 SHA-256；运行结束后逐项比对无变化（`desktop/build/deep-verified-source-manifest.json`）。最终验证期间只补充文档，没有再修改代码。此前阶段性运行不替代这份最终结果。

补充验证了“主任务正常取消”与“清理任务被取消”的区别：前者属于停止成功，不应把引擎留在清理失败状态。deep-stop-cancel-before.log 记录的是本轮修复迭代中该分支的失败，不将它另算作从最初版本发现的新缺陷。

- 修复前证据：deep-abort-before.log（三项失败）、deep-stop-failure-before.log（清理失败后失去忙碌状态）、deep-late-tool-before.log（停止后实际创建文件）、deep-plan-before.log（碰撞和旧路径断言失败）、deep-plan-home-before.log（只读路径查询删除旧来源）、deep-desktop-stop-before.log 和 deep-desktop-state-before.log、deep-electron-stop-before.log（桌面过早解除忙碌）。日志均位于本机 desktop/build，不提交测试产物。
- 新增 tests/test_abort_boundaries.py 和 tests/test_plan_identity.py，分别七项和四项；另新增桌面 reducer 与 Electron 实际事件处理函数各一项回归；使用 ScriptedAdapter、事件门控、隔离配置/目录，无真实模型调用。
- 停止、工具执行、目标、代理、桌面桥接及回执恢复 104 项通过；计划、恢复、权限、分叉/删除与存储故障 66 项通过。集合存在重叠，不能相加当作独立测试总数。
- Ruff、Mypy 当前覆盖的 89 个源文件以及 git diff --check 通过。
- 最终源码 Electron E2E **8/8 通过**：shutdown、streaming、goals、session-ownership、subagent-completion、models、remote-navigation、remote-settings。使用隔离配置、隐藏窗口及本地模拟服务。
- 桌面逻辑测试 **108/108 通过**；Full/Core 的 TypeScript 与 Vite 构建通过；`i18n:check` 通过（1392 条已包装及翻译文字）。
- `scripts/gen_engine_state.py --check` 通过；修改文件未出现混合换行。

## 修改位置

- `xuloom/core/engine.py`、`engine_state.py`：停止任务归属、失败重试与取消结果收尾。
- `xuloom/core/tool_execution.py`：工具授权后、执行前的停止复查。
- `xuloom/features/plans.py`：完整会话哈希与只在持有写入权时处理旧计划。
- `xuloom/desktop/bridge.py`、`desktop/electron/main.cjs`、`remote-workspace.cjs`、`desktop/src/state.ts`、`WorkbenchComposer.tsx`：引擎、Electron 和界面同步停止状态。
- `desktop/src/types.ts`、`locales/en.ts`：停止状态类型与英文提示。

## 影响和限制

新增一个引擎内存中的停止任务引用、一个桌面停止状态字段，复用已有锁、任务、回执和错误通道。计划文件名发生变更，兼容迁移如上；无新配置项、依赖、默认模型调用入口或默认 Prompt 文案。计划模式中的文件路径更长，不宣称该模式的完整请求字节数不变。

不能强制终止不配合 asyncio 取消的第三方 Python 扩展；已经发出的外部操作是否真正取消，仍需依赖实际服务回执。本轮证明的是不再因上述窗口启动新的工具操作，不将未知副作用解释为已撤销。

本地模拟与回环验证不替代真实供应商、真实多机断网和所有第三方 CLI 的验收。只报告本轮已复现和已验证的范围，不作“整个框架再无缺陷”的保证。
