# QueryEngine 运行状态与恢复约定

## 从工具读取状态

本地与远程委派在等待审批后复核会话、模式、父级限制和工作区权限配置。等待时收紧限制或来回切换权限，旧的允许答复不能继续授权，也不会新增会话许可。直接从询问切到完全访问仍能放行普通待审批请求，显式询问仍需手动回答。并行审批结束时只清除自己的等待状态，状态面板显示最近仍待答复的一项。

引擎构造时通过 `_init_model_runtime`、`_init_managers`、`_init_tools` 建立资源，`_init_tool_context` 为所有已绑定工具安装同一份 `ToolContext`。在无插件的完整版测试引擎中，v0.3.0 构造后可见 86 个键。当前可见 88 个，其中 52 个由白名单投影，另有 36 个兼容槽。新增的可见键来自运行策略和首次同步前即可读取的权限快照。Core 没有定时任务入口，插件、MCP 与桌面宿主也会改变键集合。键数不能代表持有的状态副本数。

- `messages` 等引用每次从引擎取值。会话加载、压缩、模型切换及失败回滚均可替换容器。跨越这些操作的工具要重新取值，先前取出的列表仍指向旧对象。
- `permission_state` 等快照由管理器在读取时导出并隔离。改快照不会改管理器。测试键是否存在、枚举键和消息同步无需导出。复制整个映射会主动读取所有快照，热路径宜按键读取。
- `tool_context` 实现 `MutableMapping`。支持索引、`get`、`update`、`setdefault`、`pop`、`copy()` 和 `dict(context)`。依赖具体 `dict` 类型的扩展应改用映射接口。给受保护键绑定另一对象或删除它会抛出 `TypeError`。宿主重复发布同一引用无副作用，因此引擎内保留的兼容写入必须遵守一个顺序：**先更新引擎自身的属性，再向 `tool_context` 发布同一引用或同一个值**（布尔、字符串等不可变值按同一性判断）。值发生真实变化时不得经 `tool_context` 写入，应只改引擎属性。`clear()` 只清理可写槽，`update(context.copy())` 还原其中的可写内容，保留引擎当前的引用和快照。不要把完整上下文作为插件状态保存到磁盘。
- 兼容槽供宿主和扩展接入。插件可写自己的命名空间，修改内置状态要走相应 API。下表中的“引用”允许看到原对象，技术上可以就地改动，因此此接口仅面向可信代码，不提供进程隔离。普通插件没有直接改写内置容器、回调、所有者标识或权限规则的契约。

## 字段清单

表中“存／复”分别说明会话保存和恢复。写“是”表示两者均有，写“重建”表示不序列化该对象。除标出的共享资源外，子代理拥有独立状态，继承数据时按事件或快照传递。默认由引擎事件循环串行修改，不能从后台线程直接改容器。表中“锁”指相应组件的协调机制，不保证任意组合操作原子化。未标插件可写的字段仅允许读取或调用公开接口。

|字段|创建位置与所有者|读取方|写入方|生命周期、存／复|工具访问、跨代理和并发|
|---|---|---|---|---|---|
|`session_id`、`session_cwd`、`session_manager`、`_owned_session_manager`|初始化管理器，QueryEngine|持久化、权限、工具|初始化、会话切换、委派装配|会话 ID 随存档恢复，目录按宿主，管理器重建|前三项为引用。子代理可借父管理器，写入由会话写锁协调，关闭只释放自建管理器|
|`agent_id`、`parent_agent_id`、`agent_depth`、`agent_role`|引擎构造、委派|命令、沙箱、权限、任务路由|构造及恢复|代理，身份入档，恢复时保留宿主层级约束|工具调用者 ID 为宿主兼容槽，其他为引用。父子身份分开|
|`messages`、`_compact_boundary_index`|初始化管理器，引擎|提示构造、模型、压缩、恢复|轮次、工具结果发布、压缩、切换和加载|会话，消息是，边界按压缩过程维护|消息引用，子代理继承副本，单写入者|
|`in_progress_tools`、`recent_tool_activity`|初始化管理器，工具执行与回执存储|恢复、状态查询、压缩|意图登记、批次发布、清理和加载|会话，存／复为 `tool_activity`|引用，任务隔离。并发调用经协调器发布，禁止插件自行结算|
|`loop_state`、`model_request_attempts`|轮次构建与采样，TurnLoop|请求预算、重试、进度判断、用量|轮次、采样、恢复策略|本次运行，重建|内部局部状态，每个代理独立|
|`loop_transition_history`、`post_sampling_history`、`token_usage_history`、`session_token_usage`|初始化管理器，引擎|状态摘要、续跑、预算|轮次、用量记账、会话加载|会话，是|引用，按代理分开|
|`user_inbox`、`applied_user_inputs`、`goal`、`scheduled_deliveries`|初始化管理器，引擎|轮次、调度、恢复|用户输入、应用确认、目标和调度器|会话，是|内部状态，经排队接口提交，事件循环消费|
|`_tool_bindings`|注册自定义工具时由引擎登记|插件回滚与引擎关闭|注册、回滚、清理|本引擎，重建|跨引擎复用的实例独立绑定上下文，关闭失败保留绑定以便重试|
|`abort_event`、`user_input_event`、`active_run_task`、`active_stream`、`active_streaming_tool_entries`、`sync_tool_jobs`|引擎、采样和工具运行时|中断、等待、关闭|调度、回收、异常清理|引擎或本轮，重建|事件和任务表供等待，输入事件允许宿主接线。同步工作线程经 Future 回到所属循环。模型流通过 `StreamWatch` 协调停止和关闭；Anthropic 由流的上下文管理器退出|
|`permission_manager`、`permission_state`、`security_classifier`、`security_classifier_state`|初始化管理器，权限与分类器|审批、执行、恢复|审批接口、分类器和加载|会话，是，恢复仍受当前策略约束|管理器引用和隔离快照，委派按授权范围继承|
|`execution_sandbox`、`sandbox_manager`、`permission_handler`、`hook_manager`|引擎配置、权限与钩子|工具准入、生命周期|宿主、审批、钩子装配|执行模式、沙箱状态与启动标志入档，回调重建|宿主安装回调，父子按委派策略装配|
|`file_state_cache`、`file_state_cache_state`、`read_file_state`|文件缓存和工具上下文|读写前置检查、压缩|文件工具、恢复和消息同步|缓存存／复，已读索引按缓存重建|引用、快照、工具兼容索引。文件并发还需写前校验|
|`artifact_tracker`、`artifact_tracker_state`、`attachment_collector`|初始化管理器，产物和附件组件|工具输出、上下文|结果发布、附件采集和加载|产物记录是，收集器重建|引用与快照，跨代理传递产物记录|
|`memory_files`、`session_memory`、`memory_extractor`|文件记忆、SessionMemoryManager、MemoryExtractor|上下文构建、压缩、恢复|记忆更新和加载|会话，是|工具只见文件记忆快照。会话记忆由管理器导出到元数据，不另存工具键|
|`structured_output_manager`、`structured_output_state`、`plan_manager`、`todo_manager`、`ultraplan_manager`、`workflow_completion`|管理器初始化和工具绑定|完成条件、计划、工具|各自管理器、恢复|会话，是|管理器接口，结构化输出快照按需读取|
|`incremental_write_queue`、`auto_commit_manager`、`content_replacement_manager`、对应的 `incremental_write_queue_state`、`auto_commit_state`、`content_replacement_state`、`vcr_state`|初始化管理器，各独立组件|文件工具、提交确认、内容替换、回放|组件 API、加载|会话，是|状态键均为快照，前三项为管理器引用|
|`browser_manager`、`shell_task_manager`、`command_sessions`|引擎、命令会话工厂|浏览器及命令工具|启动、轮询、停止、恢复|浏览器和 Shell 状态入档，命令按日志还原，不复活进程|按调用者区分记录，进程由任务管理器回收|
|`subagent_registry`、`subagent_tasks`、`subagent_state_lock`、`register_subagent_record`|管理器初始化、工具绑定|代理工具、恢复、流水线|父引擎登记和结算、加载|记录是，任务、锁和回调重建|父代理持有登记表，异步邮箱及结算共用锁|
|`team_manager`、`collaboration`、`collaboration_run`、`coordinate_agents`、`pipelines`、`persist_pipeline`、`delegation`|模式设置、委派和工具绑定|协作、流水线、恢复|协调器、工作代理、加载|团队、模式、运行进度和委派信息入档，回调重建|团队可共享，父引擎协调登记及保存|
|`primary_model`、`model_provider`、`fallback_model`、`local_tokenizer_path`、`api_base_url`、`pricing_connection_id`|模型初始化和切换，引擎|请求、定价、委派|连接解析、切换和加载|模型运行信息入档，连接由宿主校验|前四项实时引用，其余为宿主兼容槽。子代理按角色选择模型|
|`thinking_config`、`mode_thinking_overrides`、`thinking_config_explicit`、`reasoning_effort`、`reasoning_profile`|模型初始化与 ReasoningMixin|采样、子代理配置|设置接口、切换、加载|会话，是|前三项按当前引擎读取，后两项用于兼容宿主配置，同模型按策略继承|
|`runtime_policy`、`edition`、`model_client_options`、`model_input_contract`、`native_search_options`、`context_profile`|EngineConfig、模型绑定|循环、子代理、搜索、输入构建|宿主配置和模型切换|配置及回调重建|策略从不可变配置直接读取，子代理继承。连接回调只供可信代码使用，禁止记录返回的凭据|
|`engine_available_tools`、`latent_tools_registry`、`disabled_tools`、`model_tool_names`、`discovery_view`、`activate_tools`、`agent_reference`|工具初始化和绑定|模型请求、工具发现|目录注册、激活和恢复|只保存激活名，目录和回调重建|子代理按角色和权限过滤，扩展经注册 API 添加|
|`skill_registry`、`agent_registry`、`plugin_specs`、`mcp_bridge`、`lsp_manager`、`schedule_add`|插件及协议初始化|发现、执行、管理界面|注册、连接、关闭|按版本和宿主重建|协议资源由连接管理器持有，插件通过扩展点注册|
|`tracer`、`cost_meter`、`turn_traces`、`session_cost`、`auxiliary_usage`|可观测性初始化，引擎|状态查询、预算、追踪|请求记账、轮次、加载|轨迹和计费摘要入档，导出器重建|父子可共享追踪器与计费器，借用方不关闭|
|`file_changes`、`workspace_moves`、`tool_feedback`、`side_chat`、`native_continuation`、`external_agent`|功能模块按需建槽|历史、桌面、续接|对应模块、加载|存在时按会话保存和恢复|功能模块专用，宿主事件经回调转交|
|`capability_event`、审查回调和插件私有槽|宿主、插件|绑定工具|槽的创建方|宿主、审查期或插件期，默认不入档|插件可写自有槽，需要跨线程时自行调度|
|`last_persist_ok`、`last_persist_error`、`last_run_result`|引擎、持久化和轮次结束|状态查询、失败分支|保存和提交结果|保存状态按本次操作更新，运行摘要入档|内部记录，由写入者决定是否提交和报告失败|

## 依赖和事务边界

按 `scripts/gen_engine_state.py` 的 `sources()` 枚举 QueryEngine 和各基类，通过 AST 检查 `self` 的直接方法引用和属性赋值。该方法会遗漏动态转发、容器就地更新和模块函数内部的写入。重点依赖如下。

1. TurnLoop 通过采样进入 ModelStream，流式工具与恢复逻辑又回调轮次中的中断、预算和结算方法。流式接收、主循环和轮次结束仍是较长的函数，职责跨越采样、取消和消息发布。工具意图、回执、批次发布与状态投影已有独立边界，轮次局部计数由 `LoopState` 描述。
2. 持久化需要上下文、工具、推理设置和模型重建。压缩、模式切换和工具又调用持久化。会话恢复中的管理器重建、模型校验和运行记录恢复仍需共享失败边界。恢复前由 `RestoreSnapshot` 记住管理器、容器及扩展槽，失败时原地恢复。投影始终跟随所有者，无需反向写回工具字典。
3. 切换模型会同时更换连接、压缩器和历史。事务保留旧引擎字段与扩展槽，失败时恢复，旧客户端的回收由引擎统一协调。会话写锁也按资源创建者释放，子代理深度不能说明锁属于谁。仍有同步任务未完成时继续遵守关闭路径的保锁条件。
4. 轮次、用量和恢复原先都需重绑历史引用，消息同步还会调用十个管理器的导出方法，其中一次文件缓存重复导出。现在 `_sync_message_context()` 仅维护读文件兼容索引。保存仍通过 `_session_fields` 从所有者取值；普通工具结果投影在严格满足可恢复等价条件时复用已提交的回执屏障，其他状态仍保留检查点，不依赖工具读取过快照。状态矩阵见[会话检查点](persistence.md#工具阶段的检查点等价条件)。

## 校验

类型在定义处维护，运行 `python scripts/gen_engine_state.py` 生成声明，再用 `python scripts/gen_engine_state.py --check` 和项目 mypy 配置检查。工具意图和回执分别使用 `ToolIntent` 和 `ToolReceipt`，映射由 `ToolContext` 约束，扩展键依然动态。生成的属性声明中直接标记为 `Any` 的数量由 85 项降至 46 项。该统计不计算容器内的动态值，模型客户端、第三方资源和部分旧载荷仍需后续细化。

`tests/test_runtime_ownership.py` 覆盖重新绑定、子代理隔离、插件槽批量还原、快照惰性与隔离、模型切换失败、加载失败和写锁所有权。结合 `test_session_restore`、`test_recovery_concurrency`、`test_command_contract`、`test_agent_pipeline` 和 `test_execution_efficiency` 检查真实调用路径。
