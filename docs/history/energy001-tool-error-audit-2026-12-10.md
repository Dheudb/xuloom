# Energy_001 工具失败逐项审计 — 2026-12-10

审计对象：已停止的 Windows 批次 Energy_001，实际使用 v0.2.36 / e41f991c7acf252a1e673e43e7f73f1f0d7541dd。根据原始 events.jsonl 的 `tool_started/tool_result`、完整归档、文件变更的 after 快照、进程回执及题目独立环境的安装元数据核对。只读审计，未执行研究代码、续跑题目或改动原报告。

## 总数与口径

共63次失败回执：command_tool 53、file_read_tool 2、file_edit_tool 6、file_write_tool 2。失败回执包含被执行的 Python 程序异常，不能把它们全叫工具协议/参数错误。以下主分类每次只计一次；同一调用的次要问题另外注明。

| 主分类 | 次数 |
|---|---:|
| 模型代码/数据/路径 | 35 |
| Windows Shell 用法 | 9 |
| 依赖缺失/第三方 API | 7 |
| 越界读取/不匹配的编辑目标 | 5 |
| 编辑器假歧义 | 2 |
| 编码破坏及恢复链 | 5 |

直接确认的框架缺陷是两种：#14/#20 的假歧义，以及 #48 缺少显式文本编码读取/恢复入口。编码链中的 #47/#50 是必要的版本保护，不能通过取消保护来“修好”。#46/#49 是真实的解码异常；最初是模型自行选择的 PowerShell 默认编码覆盖破坏了源文件，框架不能凭空复原丢失字符。

9次 Shell 类失败中，#6/#7/#8 在启动前被正确拒绝；其余使用了当前 cmd 不提供的命令/语法。v0.2.36 的实际默认工具契约已保留 cmd.exe、单行 Shell 和 argv/stdin 多行代码入口；这些请求仍违反了契约。没有依据把默认 Shell 换成另一个平台、猜测改写命令，或给 harness 内置整套科研求解器。

第三方依赖一栏经本题环境核对，PuLP 安装版本为4.3.1；缺少 glpsol 不是 Pyomo 导入成功就能自动解决的。本题没有证据表明 `argv` 被框架变成字符串、工具名被篡改，或框架改坏了矩阵形状。

## 已完成的本地修复

1. 模糊编辑依据相同的行锚点对齐候选后去重，保留原来的相似度阈值和真实多位置拒绝。历史快照离线重放后，#14只定位188–224行，#20只定位169–178行，均为一个候选；没有对研究文件应用编辑。
2. 同时修复模糊替换误吞后继换行，以及 CRLF 匹配把字面 `\r\n` 与实际换行混淆的边界。两者由隔离回归确认，不把它们计为本题额外失败次数。
3. 文本读取新增可选 `encoding`，默认仍严格 UTF-8；支持声明的 ASCII 兼容文本编码（含 GBK/CP936、GB18030、CP1252、Latin-1）。不猜测、替换坏字节或转码原文件。解码失败是明确的 `text_decode_error`，不再仅凭UTF-8失败就认定二进制。
4. 编码感知的分页仍保留一次字节完整性扫描、行号、负偏移和原始版本哈希；不同解码不会误命中同一重复读取缓存。显式读取当前版本后，原有完整写入工具可按其既有 UTF-8 语义重写；未读/版本变化继续拒绝覆盖，原字节继续进入已有修订记录。

没有新依赖、全局 Prompt、默认模型调用、独立持久化存储或自动研究修复。增加一个可选工具参数，现有会话读取范围键在非默认编码时附加编码标记；默认UTF-8键保持不变。FileEdit 仍针对UTF-8源文本；对遗留/损坏编码的修复应在明确读取后使用有意的完整UTF-8重写，不自动转换。

## 验证与限制

新增10项隔离回归；首批9项修复前6项断言失败、2项报错，真实多位置拒绝的对照通过；另加的纯空白目标回归先复现空跨度替换，再验证其拒绝行为；修复后均通过。包括真实生产循环中的外部字节修改 → 拒绝陈旧写入 → 默认解码失败 → 显式解码读取 → 版本匹配后完整重写，并验证修订仍保留原始损坏字节。

相关回归共94项，1项环境跳过，其余通过；Ruff和mypy通过。测试使用本地假模型与临时文件，无真实远端生成请求。本次没有续跑、评分或改写本题研究代码/产物，也未发布或覆盖已安装Windows程序；源码修复在未发布工作区。

Energy_001最终取消来自另一题 Worker 崩溃后调度器设置的STOP，与本题累计63次工具失败不是同一个结束机制；现有会话和产物保留。

## 63次失败逐项对应

时间列沿用事件的UTC时间；本地北京时间需加8小时。调用ID可在原始 events.jsonl 中精确定位。

| # | UTC | 工具 | 主分类 | 核对结论 | 调用ID |
|---:|---|---|---|---|---|
| 1 | 16:00:37 | command_tool | Windows Shell 用法 | cmd.exe 中调用 head；命令未按已暴露的平台契约编写。 | `call_2c93e0ba7af942d1b43cd4e9` |
| 2 | 16:00:59 | file_read_tool | 越界读取/不匹配的编辑目标 | INSTRUCTIONS.md 请求第90行，已经越过文件末尾。 | `call_960e3cbba1234100922d6a6a` |
| 3 | 16:01:05 | command_tool | 依赖缺失/第三方 API | 初次探测未安装 pyomo。 | `call_65fb6cc38c1340bdbe3a0351` |
| 4 | 16:01:36 | command_tool | 依赖缺失/第三方 API | 初次探测未安装 pulp；同一命令还混用了分号。 | `call_f34360b3e4af4ecd8f180ac8` |
| 5 | 16:01:45 | command_tool | 依赖缺失/第三方 API | 当前 PuLP 4.3.1 不提供模型假定的 PULP_CBC_CMD；命令还含其他未验证的导入。 | `call_fa3b3062714940b781865e4c` |
| 6 | 16:02:01 | command_tool | Windows Shell 用法 | Windows 多行 command 被启动前拒绝；没有执行其中的Python代码。 | `call_d505f1e7f8ad47c3afe3839c` |
| 7 | 16:02:53 | command_tool | Windows Shell 用法 | Windows 多行 command 被启动前拒绝。 | `call_2ce83d2b03be49a389fac838` |
| 8 | 16:03:14 | command_tool | Windows Shell 用法 | Windows 多行 command 被启动前拒绝。 | `call_dd6ce7700754449981860804` |
| 9 | 16:03:17 | command_tool | 依赖缺失/第三方 API | Pyomo 找不到 glpk 的 glpsol 可执行文件。 | `call_3a8512a447f24c119d740916` |
| 10 | 16:03:20 | command_tool | 依赖缺失/第三方 API | 使用当前 PuLP 不支持的 PULP_CBC_CMD 导入。 | `call_89dd82e9c127434aaadb93fd` |
| 11 | 16:03:24 | command_tool | 依赖缺失/第三方 API | LpVariable 调用传入当前安装 API 不支持的 lowBound。 | `call_99dabbe9b6ce453a989c7cd5` |
| 12 | 16:03:27 | command_tool | 依赖缺失/第三方 API | 改成另一个不支持的 lowerBound，未按实际签名调用。 | `call_1e3bb652d5f347f087aab9e7` |
| 13 | 16:04:28 | command_tool | 模型代码/数据/路径 | 把已改成 NumPy 数组的 row 当作按字段名索引的行。 | `call_90ae092691714ffcb18a46f2` |
| 14 | 16:05:23 | file_edit_tool | 编辑器假歧义 | 同一目标188–224行被±2行重叠窗口计成11处候选，实际只有一个对齐位置。 | `call_65f67e29a3674563b9fc95c0` |
| 15 | 16:07:51 | command_tool | 模型代码/数据/路径 | 对长度为23的结果轴访问索引23，越界。 | `call_aab1650cc7224c8cbd4b1c23` |
| 16 | 16:10:19 | command_tool | 模型代码/数据/路径 | 绘图横轴168与纵轴20不匹配。 | `call_9df0a1433a684b9db23db284` |
| 17 | 16:10:28 | command_tool | 模型代码/数据/路径 | 把 Bus11 直接传给 int()。 | `call_8f4139e1073e41d8a073c9e9` |
| 18 | 16:12:45 | command_tool | 模型代码/数据/路径 | 再次传入168/20的绘图形状。 | `call_1d7d6f185cf945dab80cf36e` |
| 19 | 16:14:33 | command_tool | 模型代码/数据/路径 | (23,168)与(1,23)广播维度不兼容。 | `call_b925d15ddc014de68987952b` |
| 20 | 16:14:54 | file_edit_tool | 编辑器假歧义 | 同一目标169–178行被带空白的窗口计成4处候选，实际只有一个对齐位置。 | `call_a770e34af912450e895f219f` |
| 21 | 16:15:23 | command_tool | 模型代码/数据/路径 | 再次出现(23,168)/(1,23)广播不兼容。 | `call_226f6964d3b44dc3a13715e7` |
| 22 | 16:15:54 | command_tool | 模型代码/数据/路径 | 变量 t 未定义。 | `call_bfa8f396bf474e4e8bda5797` |
| 23 | 16:17:10 | command_tool | 模型代码/数据/路径 | 把 Pandas DataFrame 当 NumPy 数组用二维下标访问。 | `call_f0a56cf340b44a38b0b461f8` |
| 24 | 16:17:31 | command_tool | 模型代码/数据/路径 | 继续用二维元组索引 DataFrame。 | `call_4202e6ec44804c4aa1574c5b` |
| 25 | 16:17:51 | command_tool | 模型代码/数据/路径 | 一维 SH 结果使用二维下标。 | `call_3b937a95158542e081dfcc84` |
| 26 | 16:18:23 | command_tool | 模型代码/数据/路径 | 修了另一个变量后仍保留同一一维/二维索引错误。 | `call_a8ccf85022e8438da04157a1` |
| 27 | 16:18:25 | file_edit_tool | 越界读取/不匹配的编辑目标 | old_string==new_string，但目标本身不存在；拒绝把未发生的编辑报成功是正确的。 | `call_c5875af21489480aa4cb3f4b` |
| 28 | 16:19:45 | command_tool | 模型代码/数据/路径 | 变量 x 未定义。 | `call_92c85bd90e764fedab11f31f` |
| 29 | 16:20:20 | command_tool | 模型代码/数据/路径 | 列表推导式的方括号与圆括号不匹配。 | `call_951ae7502e7b4e288c547b0c` |
| 30 | 16:23:18 | file_edit_tool | 越界读取/不匹配的编辑目标 | 给出的旧代码不在实际文件中，模糊匹配也不满足阈值。 | `call_f8f8ad53c9ae4b709eb061b9` |
| 31 | 16:24:41 | command_tool | 模型代码/数据/路径 | 函数返回值数量与解包数量不一致。 | `call_01e511944a7040468542001e` |
| 32 | 16:24:49 | command_tool | 模型代码/数据/路径 | 仅导入模块也执行整套实验，重复触发相同解包错误。 | `call_7e0819287d5543bbab44285e` |
| 33 | 16:25:34 | command_tool | 模型代码/数据/路径 | Pandas iloc 位置超出范围。 | `call_bc3e2cacb0f348468d602b37` |
| 34 | 16:26:37 | command_tool | 模型代码/数据/路径 | 空线路数组仍访问第0行。 | `call_a98518146dd74e51b9b5dcc8` |
| 35 | 16:27:13 | command_tool | 模型代码/数据/路径 | 变量 NL 未定义。 | `call_e9ee7c2d58294700a05fad46` |
| 36 | 16:32:24 | command_tool | 模型代码/数据/路径 | 一维数组调用 axis=1 求和。 | `call_1f8c58a25453436684e87045` |
| 37 | 16:32:50 | command_tool | 模型代码/数据/路径 | 变量 k 未定义。 | `call_b2df441bc2ce4989aa9dad29` |
| 38 | 16:34:51 | command_tool | 模型代码/数据/路径 | 7201个元素不能 reshape 为(20,168)。 | `call_7a98b7a5dba340afba0c4f38` |
| 39 | 16:36:55 | command_tool | 模型代码/数据/路径 | 再次执行相同错误的 reshape。 | `call_9ad7cf7cee6348bba36658b9` |
| 40 | 16:38:10 | command_tool | 模型代码/数据/路径 | 标准输入运行时按错误的 __file__ / BASE_DIR 推导了上一级 data 路径。 | `call_b2e8da6870204ad28f8196ef` |
| 41 | 16:40:17 | command_tool | 模型代码/数据/路径 | 变量 NG 未定义。 | `call_536efeccf1404733a34cfcef` |
| 42 | 16:42:58 | command_tool | 模型代码/数据/路径 | 访问模块不存在的 n_l 属性。 | `call_d3b9869ffba54e1498571559` |
| 43 | 16:44:03 | command_tool | 模型代码/数据/路径 | 自写替换脚本的旧字符串断言失败。 | `call_2e9ee4dea01e45659adfdb2a` |
| 44 | 16:44:38 | file_edit_tool | 越界读取/不匹配的编辑目标 | 旧字符串把 N_G 写成 NG，且缩进等内容不等于实际文件；拒绝是正确的。 | `call_792ce83fd2f94e80af6b279f` |
| 45 | 16:44:59 | file_edit_tool | 越界读取/不匹配的编辑目标 | 只换路径分隔符，继续提交同一不存在的旧字符串。 | `call_7c1157b342bc4d43b890421f` |
| 46 | 16:45:19 | command_tool | 编码破坏及恢复链 | 此前 Get-Content \| Set-Content 未指定编码，源文件出现 e2 80 3f 等损坏序列，Python 按UTF-8加载失败。 | `call_0009888ffa0f4d128004804c` |
| 47 | 16:46:01 | file_write_tool | 编码破坏及恢复链 | 文件已被外部 PowerShell 命令修改，旧版本写入被正确拒绝。 | `call_a0a033941dce4a318e77f917` |
| 48 | 16:46:09 | file_read_tool | 编码破坏及恢复链 | 内置读取只能尝试UTF-8，误称为二进制/未知格式，缺少显式编码入口来刷新观察版本；属于框架缺口。 | `call_490597a2d16e48b4a3266187` |
| 49 | 16:46:18 | command_tool | 编码破坏及恢复链 | 自写 Python 仍用 UTF-8 严格解码已经损坏的字节。 | `call_d4dc11a4e64a4ef480de7b2d` |
| 50 | 16:46:51 | file_write_tool | 编码破坏及恢复链 | 仍未成功读取当前版本，再次覆盖被版本保护正确拒绝。 | `call_880b47bafdb740bda5f1c1f9` |
| 51 | 16:49:03 | command_tool | 模型代码/数据/路径 | 再次按错误的标准输入脚本基准推导了数据目录。 | `call_0e1918c06f594f7cbc38f26a` |
| 52 | 16:49:20 | command_tool | 模型代码/数据/路径 | 脚本错误计算 BASE 并 chdir 到工作区的上一层，随后打开相对 code/experiment.py，路径不存在。 | `call_3e8c43e28ea64a98b290018d` |
| 53 | 16:51:24 | command_tool | 模型代码/数据/路径 | 7201个元素不能 reshape 为(20,168)。 | `call_7018ffbabe2d4c7c992f8dd9` |
| 54 | 16:52:56 | command_tool | 模型代码/数据/路径 | 变量 NDX 未定义。 | `call_dcf9bbe276bb494cb35bc3ab` |
| 55 | 16:58:20 | command_tool | 模型代码/数据/路径 | import numpy as np as NP 是非法 Python 语法。 | `call_eee65b4cf0e143088cec6295` |
| 56 | 16:59:12 | command_tool | 模型代码/数据/路径 | 变量 e 未定义。 | `call_3d1773a5b2e14d409b0fb26d` |
| 57 | 17:02:43 | command_tool | 模型代码/数据/路径 | 再次把 DataFrame 当作二维数组访问。 | `call_40cdc0805df04ec2b7d31632` |
| 58 | 17:03:14 | command_tool | Windows Shell 用法 | cmd.exe 中调用 grep/head。 | `call_fa99d53f7df04f7997584bae` |
| 59 | 17:03:23 | command_tool | Windows Shell 用法 | cmd.exe 中调用 tail。 | `call_faed395bde2d40caa02eb82f` |
| 60 | 17:12:05 | command_tool | Windows Shell 用法 | 使用分号和 $? 等不属于 cmd 的语法，且已显式重定向输出到文件，捕获流为空。 | `call_5c7ed0d4d5564f2593383234` |
| 61 | 17:13:29 | command_tool | 模型代码/数据/路径 | 访问数据中不存在的 name 字段。 | `call_a48dccd8739e4cfe858122bc` |
| 62 | 17:14:16 | command_tool | Windows Shell 用法 | cmd.exe 中调用 grep 并混用分号。 | `call_ce8760549d774e028fe555ae` |
| 63 | 17:15:25 | command_tool | Windows Shell 用法 | cmd.exe 中调用 head，混用分号与重定向，失败且捕获流为空。 | `call_0d70aee9ac3340b2b5073a07` |
