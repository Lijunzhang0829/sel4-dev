# Module 04 · Generation Management（`regen/management/`）设计与验收定稿

依据为 ProofMason v9 §2、§4、§5、§7、§8，以及 Module 01–03。本文约定模块接口与通过条件。源码核对范围为 `proofmason-v4` 工作树（HEAD `be4fbee6`，含尚未提交的更改）。第 1 节记录实际代码路径。第 2–5 节定义目标合同，第 6 节区分验收条件、执行方法与实测结果。

## 1. 管理范围和现有接点

Management 从已通过声明预检的初始组织启动一个 Campaign，管理临时 Worker、原生并发、预算、跨工作区事务、封存和仓库终验。Agent 自主选目标、切换 Spec、检索和泛化。Construction 逐条接受证明。Checker 给出原生证据。Library 负责检索与消费归因。管理决策由状态和配置确定，运行期间无需父 LLM。

| 对端 | 已有入口与工件 | 对接合同 |
| --- | --- | --- |
| Planning | [build_bundle](../../regen/planning/schema.py#L274) 生成 `repository-plan.json`、`file-generation-list.json`、`projections/*.json` | 校验 plan_id、projection_sha256、基础环境及固定 Spec 唯一覆盖。保存冻结输入与初始顺序。用投影建立运行期 package，独立维护后续归属。建议导入和知识关联仅给 Agent 参考。 |
| Construction | [TheoryWorkspace](../../regen/construction/workspace.py#L182)、TheorySession、ProofCommits、NativeCheckerPool | 统一派发、回收、接手和事务保留。管理层只读已提交证明。新上下文的 GREEN 必须由 Construction 通过原生复验重新产生。 |
| Harness | [ManagementHooks](../../regen/construction/agent_harness.py#L189)、TheoryAgentHarness、start_theory_service、build_resume_brief | 生产适配器实现四个 Hook，增加物理 LLM 进程启动、隔离、退出与使用量采集。Stub 限定在测试。 |
| Checker | [CheckExecutor](../../regen/checker/check_executor.py#L393)、[IsabelleChecker](../../regen/checker/isabelle_node_checker.py#L329)、[seal_evidence](../../regen/checker/seal_evidence.py#L61) | 同一池约束批量检查、Sketch、原生匹配、上下文复验、构建和终验。证书校验绑定当前任务、真实 imports、环境及导出范围。 |
| Library | [ProofLibrary](../../regen/library/engine.py#L50) 的 attach_workspace、index_certified_export、reconcile_from_journals、campaign_metrics_report | 注册工作区和同一 Campaign 身份。接受经验沿用 Construction 的 commit 通知。Management 投递已提交证书、提供已提交导入图和恢复补放，读取统计。 |
| Infrastructure | [Planning 的隔离进程模式](../../regen/planning/workspace_planner.py#L144)、model_isolation、provider_runtime、[堆复制预算](../../regen/infrastructure/resource_budget.py#L95) | 复用隔离与审计原语，按 Theory/派发实例绑定工具目录、日志和进程。独立建设 Campaign 时间与模型用量账本。 |

### 1.1 源码复核结论

| 核对点 | 代码路径与判定依据 |
| --- | --- |
| 已有 GREEN 的消费者导入 | 生产 Hook 走 [import_provider](../../regen/management/imports.py) 和 [reverify](../../regen/construction/reverification.py)。逐条复验通过后才轮转版本。旧版 `apply_certified_import` 仅供空消费者兼容测试。 |
| 可见性与消费 | [index_import_revision](../../regen/library/engine.py#L164) 按上下文版本拒收过期通知。SQLite 的 `live_artifacts` 视图排除被替换的版本。认证导出按证书版本查找，原生消费按两端有效版本去重。 |
| 排空与授权 | [TheoryWorkspace](../../regen/construction/workspace.py#L182) 同时跟踪异步任务、未收割回执和同步原生操作。`TheorySession.wait_check` 先核对任务归属和 epoch。管理操作阻止新提交，等待期间释放工作区锁。 |
| 导入闭包与封存 | [IsabelleChecker](../../regen/checker/isabelle_node_checker.py#L329) 将直接 header 和构建拓扑分开。[封存构建](../../regen/construction/agent_harness.py) 分别调用 `build_sealed_session` 和 `build_generated_session`。只有通过原生校验且登记发布的证书可被消费。 |
| 跨 Theory 故障恢复 | [Journal](../../regen/management/transactions.py) 先写决定，后物化两个工作区。恢复先补写未完成的决定，再允许 Construction 打开草稿。 |
| 窗口确认 | [query_since](../../regen/library/engine.py#L1678) 固定页宽、策略、候选顺序、版本与租约。Socket 写回成功后才登记已送达的页。更换租约后从持久游标新开窗口。 |
| 资源与成本 | [Budget](../../regen/management/budget.py) 按派发 ID 记账。模型输入已包含回送给模型的检索内容，检索字符和估算 token 单列。报告区分所有事实与仅 helper 的有效消费对。 |

## 2. 模块拆分和状态归属

一个 Campaign 仅有一个活动协调器。用运行目录独占锁约束重复启动。协调器串行决定派发和跨 Theory 提交，把 LLM、复制、Isabelle 与数据库检索放在锁外。按现有实现规模先用下表的职责拆分，免去独立服务。

| 实现文件 | 职责 |
| --- | --- |
| `campaign.py` | 加载冻结输入、构造依赖、处理事件、暴露派发、运行、报告与停止接口、装配生产 ManagementHooks 和终止条件。 |
| `scheduler.py` | 双队列、资格筛选、分配和回收身份、阻塞原因、FIFO。 |
| `workers.py` | 单次派发从 Session、Socket 到进程退出的完整生命周期，隔离、心跳、停机、使用量回收。 |
| `transactions.py` | 跨模块事务的请求去重、版本保留、候选引用、持久决定与恢复补写。 |
| `imports.py`、`publication.py` | 分别协调消费方上下文修订和生产方封存，维护已认证版本、闭包和导出投递。 |
| `lifecycle_tx.py` | 双边 Spec 迁移、必要时新建 Theory、空 Theory 归档与退出活动集合。 |
| `budget.py`、`recovery.py` | 全局预算与独立用量 WAL、恢复核对、异常尾段人工闭合。 |
| `integration.py` | 唯一 Final Repository Verification 入口与完整或部分报告。 |

**状态的权威来源**。冻结的 plan 与 Spec 快照确定初始目标全集。各 Theory 的 ProofCommits 决定本地已接受版本和证据。日志的 `event_sha256` 绑定整行及其前驱，发布和退役事件的 `checksum` 只绑定归档工件。两者必须独立写入并在重新打开目录时分别核对。Campaign 追加式事务日志决定跨工作区提交、队列顺序、租约派发和证书登记。已提交的 Theory header 决定直接 imports，provider bindings 把每条边固定到证书版本。DAG 和 Library 可见性由这些记录派生。当前草稿、笔记与障碍需独立持久化，不能仅靠 GREEN 日志恢复。预算 WAL 独立累计，队列缓存、统计和检索索引可据源记录修复。

## 3. 派发、执行与停止

### 3.1 两个队列与三个独立维度

- Theory 生命周期为 `unattempted → running → suspended → running`，有在途异步任务时经由 `running → draining → suspended` 移交，或从 running 移交后台 `sealing → sealed`。封存失败按 §4.3 进入 `seal_retryable`、带修复任务的 `suspended` 或 `blocked`。空组先退出派发，再检查退役资格。仅 unattempted 和 suspended 进入等待队列。队列项持久化入队序号，重复通知按事件身份去重。
- 原生任务独立记录 `queued / executing / terminal_unconsumed / consumed`。用 `waiting_check` 展示排队和等待检查的情况。发起检查的 Theory 保留原租约，可做 Construction 允许的无冲突编辑；同一 Theory 不再派发第二个写入者。
- 事务记录正在排空、验证、提交或恢复的动作。某个 Theory 暂时阻塞时保留原队列次序和具体原因。管理保留只影响有关 Theory，普通检查沿用现有快照和目标保护。

**调度顺序**。空闲 Worker 存在时，按稳定 FIFO 扫描可运行的 Unattempted，再扫 Suspended。校验基础环境、实际导入、可恢复工作区、未完成目标或明确修复任务、租约和冲突事务。全局 Checker 忙仍可派发独立 LLM 工作。可运行项不足时让剩余 Worker 闲置。再次 yield 进入暂停队尾。Library 新增经验供按需读取。P0 采用 `resume_policy=fifo`。按 PDF §8，R(T) 排序为 P2，届时只在没有可运行新 Theory 时比较符合 §2 结构相关性、去重和未尝试条件的工件，同分或全零按 FIFO。

**无进展与无工作**。Agent 依据原生结果、障碍与检索记录选择继续、切换目标或 yield。管理侧记录重复障碍和真实等待。全体暂时阻塞且存在推进中的事务、退役后置动作或定时重试时等待对应事件。若没有可推进任务、没有运行实例，也没有待到达的结果，输出具体阻塞原因，进入可恢复的 blocked 状态。非空 Theory 全部 Spec 已 GREEN 且无待修复项时自动发起封存预检。带修复任务的 Theory 优先交给 Worker 处理，禁止原样反复封存。

### 3.2 一次派发与接手

1. 以 `dispatch_id` 绑定 Campaign、Theory、Worker、epoch。原子保留 Worker 与 Theory，使用预期状态领取租约，已有有效租约时拒绝普通派发。启动失败也要结算本次记录并回收资源。
2. 创建独立工具服务与模型进程。只读输入、按租约隔离的 Socket 和 `/tool.py`，仅挂载该 Theory 的可写笔记目录。宿主端控制正式文档、证书、日志和 Library。重建摘要时优先当前版本、工作重点、障碍、少量开放目标与游标，全量列表分页读取。旧进程不能复用新 Socket 或写入新实例的工作目录。
3. 正常 yield 在工作区锁内核对租约并设置 `_closing_epoch`，阻止新编辑和检查。已登记的原生任务仍可在核对原租约、归属和版本后提交。Campaign 下，默认 yield 有异步任务待收割时持久化 `draining` 和交接摘要，工具立即返回 `status=draining`，Agent 应结束本轮。Worker 退出时若仍有在途任务，也移交后台。物理进程退出后释放 Worker 配额，原 Theory 保持禁派状态。后台在工作区锁外等待，收齐回执后复核 epoch、保存 checkpoint、撤销写租约并重新入队。下一次派发通过 `drained_checks` 读取未解决条目。同步 yield 失败仅清除自身 epoch 的关闭标志。
4. 当前 Harness 在 Session 自行 yield 后调用 `on_yield`。保留此入口，按 checkpoint_id 幂等入队；若中断发生在两者之间，恢复扫描补齐。旧通知迟到时不能覆盖新租约。正常退出但未显式 yield 或 seal 时，由宿主依据持久状态执行同样的安全收尾，全部已完成则转封存。
5. 异常退出、超时、人工停止时先隔离旧 epoch 并阻止新提交，终止进程组和旧工具服务，核对在途任务、已提交条目与用量。未核清的 Worker 保持隔离。迟到编辑、检查提交、游标确认和管理请求均无写权限。强制接手必须走显式撤销路径。

### 3.3 资源与成本

**检查等待与超时**。Agent 的 `wait_check` 默认每次等 180 秒，未完成时返回 `task_status=still_running`、当前阶段和命令位置。可继续处理独立目标，之后用同一 task_id 收取结果。后台排空每秒检查一次停止信号，持续运行时没有 180 秒总限。暂停或停止时请求取消，取消后 30 秒仍未确认终止则隔离该 Theory，禁止旧租约提交。隔离不代表底层进程已退出。其余 Theory 不因单次排空失败而停机。

**前缀和候选分开计时**。前缀准备默认 900 秒未观察到阶段、命令或行号变化才触发停滞保护，外部协议的总期限仍生效。候选证明保持原生时限。Isabelle 已返回普通 RED 或原生超时且进程可复用时，继续同批检查。若宿主机 watchdog 确认进程已丢弃且没有收到原生响应，立即返回 `retryable_native_timeout`，剩余条目标成 `not_checked`，避免在同一批次中再次冷启动。


**原生任务登记和槽位**。外部配置为 `max_llm_workers`、`native_slots`、Campaign 的时间和模型预算及原生安全超时。底层 NativeResources 的驻留参数留在适配层。记录主机共享配额与执行线程池宽度。

- [check_sketch](../../regen/construction/workspace.py#L908) 与 [native_rerank](../../regen/library/engine.py#L1476) 在工作区锁内检查租约、关闭和事务标志，同时登记 `_active_sync_native_ops`，覆盖排队、执行和清理。锁外调用原生操作，`finally` 中减计数并唤醒等待者。FTS、脚本展开和普通分页不占原生槽。
- 导入、迁移双方、yield、封存和退役先阻止新冲突操作，再等异步队列、执行中、终态未收割任务和同步登记全部清零。等待者释放工作区锁；提交或关闭运行时前在锁内再次检查。管理后台任务以 tx_id 保留操作权，避免等待自身。
- Management 在实际执行线程设置 `CURRENT_RESOURCES`，结束后在 `finally` 恢复。调用 `_check`、`audit_complete_theory`、`build_sealed_session`、`build_generated_session` 时外层不再手动 lease。审计经 `_check` 取得槽位。[NativeResources.lease](../../regen/checker/check_executor.py#L195) 支持同资源池、同 Checker、同线程重入，禁止持槽等待另一 Checker 或另一线程重新获取该槽。
- 隔离目录创建的临时 `candidate_checker`（如上下文复验）经 `NativeResources.lease` 后会进入 `pool.resources.residents`；无论候选成功切换或中途失败，必须在 `finally` 中显式关闭其 `_batch_worker` 并从 `residents` 与池注册表中注销，防止失败事务残留 `regen-batch-*` 容器。

**用量与停止策略**。全局预算决定 Campaign 是否继续。模型调用和单 Theory 的阈值用于控制连续占用，按运行配置显式启用并冻结，不设默认数值。
- 每次调用前按唯一 operation_id 写 start，运行中写持久 heartbeat，退出后记录 end、实际 usage 和 commit。以 provider 记录结算输入、输出与缓存，重试单独收费，同一回执去重。检索估算单列。跨目标调用保留共享开销。Spec 级只做归因和异常提示。
- [Worker](../../regen/management/workers.py) 按行读取 JSONL。每收到一条有效 `turn.completed` 就将本派发的累计用量写入 [Budget](../../regen/management/budget.py) 的 `observed_usage` 和 `tokens`。所有并发派发共享同一本 WAL 账本。每个操作只计一次，未闭合时用已观测值，闭合后用最终值。总额为输入加输出，缓存输入不重复计费。尚未收到回执的模型生成仍可能超额。墙钟按 Campaign 活动区间计，重叠 Worker 时长另列。
- `yield_theory`、迁空或 `request_seal` 撤销写权限后，原进程保留至自然退出或收尾期限。默认宽限 60 秒，硬预算与外部停止优先。读取时等待半行补全，退出时再解析无换行的末条记录。普通文本诊断可跳过。损坏的 JSON 对象、未闭合轮次或缺失用量使该派发保留待核对尾账。已持久化的轮次仍计费。
- 可选的单次派发和 Theory 累计 token 软阈值在安全检查点提示复盘。派发上限触发受控排空和挂起，下次派发重计。Theory 累计上限跨 Worker 和恢复保留，达到后暂停新增模型调用并标记 `blocked_budget`，记录解除条件，禁止立即重派。已完成的目标仍可进入预算允许的后台封存。阈值仅按实际可控粒度执行，支持实时硬截断时才声明该能力。
- 预算耗尽或收到 stop 即关闭新派发和新工作入口，安全收尾在途任务、回收进程、写检查点与 partial 报告。已提交证据和已耗成本保留。Worker 退出只表示释放执行资源，仓库完成由终验决定。

## 4. 跨模块交互与事务

### 4.1 工具协议

保留 Module 03 的工具名。宿主绑定 campaign_id、theory_id、dispatch_id、lease_epoch，从 Session 取得版本并对照 Agent 看到的预期值。同一派发内改变状态的请求可携带可重试的 request_id，Harness 缓存最近 256 个请求。同 ID 同载荷并发共享一次执行，命中缓存时拒绝载荷冲突。排空占用、超时和临时阻塞允许按原载荷重试。只淘汰已结束的请求，全部在途时对新 ID 返回忙。淘汰后仍须依靠租约、版本和事务检查。后台操作返回 tx_id 和可查询状态，重连后可从摘要读取结果。长操作在接收和提交两个时点校验权限。正式移交后台封存后用获授权的事务版本提交，旧 Worker 失去控制权。

| 动作 | 输入与时序 | 成功、失败和重试 |
| --- | --- | --- |
| `request_import` | provider_theory、seal_id、expected_context_revision，补充触发 entry、所需事实引用与理由。宿主捕获源摘要、journal head 和 ownership_revision。 | 初版对 Agent 同步返回，管理事件循环继续服务其他 Theory。成功返回新版本、imports 和 source_sha256，失败返回原版本及诊断。同证书重试幂等，替换已固定版本需单独修订。 |
| `propose_migrate_spec` | spec_id、目标 Theory、理由和预期源归属版本。管理层绑定目标版本，运行中的目的端也需进入安全边界。 | 成功通知双方新归属、版本与草稿摘要。冲突需刷新。目标为已有 Theory 或新建请求，将首次归属与创建合成一笔事务。 |
| `yield_theory` / `on_yield` | Agent 提交障碍与摘要。checkpoint 只读取 Library 已确认的游标。忽略旧客户端传入的 `library_cursor`，仅由 Library 确认推进。 | checkpoint_id 唯一入队，退出后释放 Worker。未确认窗口允许重读。 |
| `request_seal` | 同步排空并执行 §4.3 预检，绑定 source_sha256、归属、上下文、证书闭包和接受链头。 | 预检失败时保持租约并返回条目和诊断。成功持久移交后返回 `sealing + tx_id`，停止该次派发。同步测试适配器可返回最终 sealed。 |

**通用提交协议**。对涉及的 Theory 按稳定顺序保留事务，阻止冲突动作。通过短锁捕获版本，在独立候选目录准备工件、运行 Checker；等待期间释放协调器锁。提交前复核保留权、版本、图和证据。将包含新旧版本及候选摘要的决定持久写入 Campaign 日志，再按 tx_id 幂等物化到有关工作区、证书目录和队列。物化完成前封闭相关读写，Library 只看完整已提交视图。未决定的候选可丢弃，已有 commit 决定的事务只能补完。恢复先处理决定，再打开会按 package 解析文档的工作区。单条 Local GREEN 继续只通过原有 ProofCommits 提交。

**增量读取与确认**。[query_since](../../regen/library/engine.py#L1678) 为每个 `since_windows` 固定 Campaign、Theory、上下文版本、检索策略、起止游标、候选顺序和页宽。拒绝越界、换页宽和跨身份复用。按成功交付页记录集合，重复交付幂等。分离读取和确认，末页随请求的 `ack=True` 只能确认已交付的完整窗口；尚未交付的末页先返回内容，随后凭窗口与页回执确认。空窗口可直接确认。缺页、断线或写失败时保留旧游标并允许补读。只有全页齐备、窗口起点等于当前游标、版本与有效租约仍匹配且未关闭时才原子推进到上界。重复确认返回既有结果。换 Worker 后由新租约重开未确认窗口，旧租约无权推进。窗口内失效工件按原页位置跳过，避免重排导致漏读。

### 4.2 导入与复验

1. 校验指定证书、目标事实、允许来源、环境与传递闭包。未认证时返回可操作原因，Agent 可本地适配。检查真实导入图无环、同一 provider 版本一致。收集传递源码时按身份去重，同名不同内容直接拒绝。构建用的拓扑闭包与消费者 header 中的直接边分别保存。
2. 在隔离目录生成候选 header、provider 环境和 `context_revision + 1`。复核全部固定声明的类型化命题、参数、假设和上下文：对尚未 GREEN 的开放固定 Spec 在候选上下文运行 `check_declarations` 预检；对已接受条目直接比对新旧 v4 原生回执中的 `fact_signatures[name].prop_digest`（`isabelle-term-yxml-sha1` 内核项哈希）完全相等，零启发式拦截新导入引发的常量遮蔽或类型漂移。按原 `accepted_order` 从空的候选接受前缀逐条复验相同 proof body，每步仅使用新上下文中已复验的前置证明。候选期间不发布经验。
3. 复验通过后提交一次 `import_revision`。决定前任一步失败均丢弃候选，并在 `finally` 关闭及注销临时 `candidate_checker`，原 header、heap、草稿、证据与消费视图继续有效。决定后物化中断按 tx_id 补完。保留未完成草稿，更新源摘要，关闭旧运行时。

**导入决定与文件边界**。构建和复验只写 `contexts/<随机目录>`。写入持久决定前核对 `generated/`、`heaps/` 和每个 provider 源摘要。决定携带暂存目录名，物化时才改名为版本目录并关闭旧前缀。决定前失败清理候选，决定后中断保留工件并阻止继续写入。恢复可从暂存目录或已改名的目录幂等补完。激活时重复检查，缺失目录或源摘要不符时拒绝接手。

#### 4.2.1 直接导入、构建闭包和证书

- `direct_provider_theories` 按既定顺序生成 header 的直接 imports，无直接 provider 时使用 base_import。已提交 header 是直接边的权威来源。`provider_closure` 是对应的全部 provider 按依赖在前排序的唯一列表，用于准备 heap、生成 ROOT 和检查封存构建列表。恢复、原生回执、批量 Checker 和常驻 Checker 均需绑定正确环境。保留旧 `previous_theories` 调用者的历史语义。
- `context_provider_bindings` 为闭包每个 provider 保存 theory、checkpoint、seal_id、commit_id、源码摘要和 `direct` 标志。直接 DAG、循环检查及 `bound_provider_theories()` 使用直接边；可见性与依赖解析使用全部绑定。相同 provider 经多个路径到达时证书一致才合并，直接边优先标真。
- 同步扩展 [bind_seal](../../regen/checker/seal_evidence.py#L200) 和 [validate_seal](../../regen/checker/seal_evidence.py#L61) 的证据格式。旧证书只记录全部 provider 或最后一个。新证据分别验证精确 header、由证书递归重建的闭包、构建列表和源摘要，拒绝漏项、意外加边和版本冲突。旧证书继续按原格式校验。
- 例如 B1、B2 均导入 A，C 只导入 B1、B2。C 的 header 只含 B1、B2，构建闭包含 A、B1、B2。A 中实际可见的事实返回 `direct_imported_fact` 和 `direct=false` 的来源绑定。若 C 的原生回执直接命中 A 的定理，按 A 的证书归因；若仅命中 B1，则只记 B1，禁止从构建闭包推算消费。

#### 4.2.2 ProofCommits、Workspace 与 Library 的版本切换

- 保持普通 `document` 事件的新增条目约束。扩展 `import_revision` 的专用校验器，记录前后上下文、旧链头、直接边与版本闭包、每条复验回执或可核验的不可变引用，以及 entry 到新旧 `proof_revision_id` 的映射。逐条核对目标、声明、`prop_digest` 不变性、证明内容、顺序、前缀、依赖与原生审计。映射和回执必须恰好覆盖已接受集合，空消费者允许空集合。
- 切换时由同一提交重建 `meta.accepted_revisions`、helper 当前版本、消费账本、上下文与可见性缓存。Library 增加 `index_import_revision(revision_ref)`，按 Campaign、Theory、commit_id 幂等，在一个数据库事务里登记新版本、重建依赖、标记旧版本 `superseded`。脚本和 lineage 沿用原始来源，复验只计 Checker 成本，不重复登记适配、模型调用或知识新增。
- [reconcile_from_journals](../../regen/library/engine.py#L926) 按每条提交链顺序补放 document 和 import_revision，晚到的旧通知不能覆盖当前指针。证书导出使用封存快照锚定的 entry → revision 映射精确查询，禁止按入库时间挑最新行。缺少对应版本时先补建，再投递证书和解析暂缺的跨库依赖。索引落后时标记待补建，不能以旧索引宣布当前直接可用或输出最终指标。
- 历史版本保留审计与脚本回放，退出当前召回和有效消费统计。对运行中 Theory 取当前接受版本，对已封存 Theory 取证书固定版本。依赖边两端均在有效集合中才计入去重对数；泛化实证也按有效边重算。反复导入不增加未变化的消费关系，新上下文中消失的边退出当前统计。

### 4.3 封存、发布与实际消费

- **同步预检**。关闭冲突入口并排空，核对链头、归属、上下文和所有 provider。完整封存必须覆盖每个 owned Spec，保留每个已接受 helper。只存在于 `draft.thy` 且未被接受证明依赖的未提交 helper（含废弃 `oops`）自动排除，记录 ID 和草稿摘要，原样归档。若已提交声明、证明、固定目标或依赖闭包不一致，在移交前返回具体条目，保留 Agent 修复权限。禁止用过滤草稿的方式跳过未完成 Spec。
- **后台执行**。预检成功后持久化 tx_id、不可变输入和接受版本映射，撤销原写租约。封存只从已核对的提交快照渲染，依次检查完整源码、依赖和信任、真实导出、独立子 Session 构建。验证消费者加载工件与认证源码一致。
- 校验证书绑定的目标、源、上下文、导入、环境、依赖、信任和构建证据。提交后封存工作区，终止活动实例、释放临时资源。归档保留可重建源码、证书、journal、映射与成本。通过 `index_certified_export` 幂等投递。Library 暂时不可用只进入待补放状态，恢复时可从持久证书重建，禁止靠内存 seals_by_id 恢复。
- **索引补放**。导入和封存提交后，SQLite 操作错误或索引 I/O 错误写入 `library_pending`。协调器在无活动派发和后台任务时重试，启动和终验按接受链和发布证书重新索引。补齐后写 `library_replayed`。索引持续不可用时允许其他可派发任务运行，终验不得签发。导入轮转时在同一事务清理失效的 FTS 行，检索先限制活跃版本再取前 150 条，历史脚本保留。
- **失败分流**。构建超时、连接错误和可重试的 I/O 错误（EINTR、EAGAIN、EBUSY）进入 `seal_retryable`，在预算内按配置退避并限次重试相同快照，不占 LLM Worker；重试耗尽转 blocked。缺失文件或权限错误直接转 blocked。可由 Agent 修复的问题带诊断和具体允许操作转 suspended，即使固定目标全绿也可派发修复。涉及修改已接受证明时，必须先有可审计的失效与重新验证路径；若缺少该路径，或证据损坏、信任异常无法归因，转 blocked。禁止自动放宽校验或无限重试。
- B 的请求、实际导入和接受后原生依赖分别记账。绑定证书和实际限定名、fact_index，按 helper 与消费者 revision 去重。若任务显式允许部分正向导出，单独固定认证范围和未完成目标，完整检查导出闭包，保留可继续工作的 Theory。首版默认完整封存。部分证书不能触发全仓完成。

### 4.4 归属、新建和清理

- 复用 Construction 的双侧排空、顺序锁、声明索引和 Spec 状态检查。只接受未封存两侧和无任何专属工件的 unstarted Spec。若源侧已产生 proof、Sketch、helper 关联或提交历史，即使状态字段仍为 unstarted 也拒绝。目的端无论已有或新建，均用其 Checker 和当前 imports 对迁入后的完整声明索引执行原生预检。预检期间保留两侧排空标志，释放工作区锁。预检失败不得产生归属决定。已有 GREEN helper 留在源端。
- 同一决定更新两侧 package、contract_ids、draft、声明索引、归属版本、checkpoint 和活动目标清单。迁移不继承旧接受证据。目的端已运行时下一次工具调用可读到新归属；旧版本写入被拒绝。移走最后一个 Spec 后先停止空源的运行实例，随后检查清理资格。
- 每次迁移提交都登记按 tx_id 去重的清理后置动作。若源侧已空，禁止再次派发和自动封存，排空并回收后立即检查六条件。条件未齐时记录原因，等待有关事务结束或依赖变化再检查。中断续跑补执行未完成动作，兼顾历史空组，无需周期扫描。
- 新建仅由 Agent 给出具体上下文或组织收益以及现有目标不合适的原因。程序核实可判定的环境、命名、无环、唯一归属与预检条件。复用 Planning 的名称语法及上游名收集，按大小写不敏感方式排除库名、现有名称、预检保留名和 `Generated_`、`Complete_`、`Batch_Check_` 前缀。分组质量不打分。分配唯一名称与不复用的 file_slot，随首批合法迁入一次提交，加入未尝试队尾。
- **空 Theory 六条件**须同时成立。① 零 owned Spec 且均已重新归属。② 无 GREEN Spec 或 helper，无遗留目标专属工件。③ 无发布事实或实际消费者。④ 无其他活动 Theory 的导入或语义依赖。⑤ 无运行实例、原生任务、编辑、导入或发布事务。⑥ 已归档草稿、诊断、日志、迁移历史及成本。仅退出活动集合，审计历史和内容寻址工件保留。条件不满足则记录原因，避免反复派发空目标。
- 退役决定同时停用该 Theory 尚未撤销的泛化候选，Library 按 tx_id 幂等标为 `retired`，从默认查询、lineage 推荐、增量窗口（含已开启的窗口）和新增计数中过滤。退役时移除全文索引，旧 artifact ID 也不能展开，迟到的候选登记被拒绝。先结清派发用量再冻结退役成本，`cost_ledger.tokens` 与输入加输出一致。诊断、失败记录与成本仅留归档。索引补写期间按持久退役清单过滤，避免旧候选重新出现。

## 5. 中断续跑与终验

**P0 同 Campaign 续跑**。取得独占权，核对固定输入、计划、代码与未提交改动、模型、环境、配置和 trust policy。代码身份采用 Campaign 初始化时冻结的源码指纹（`git HEAD`、`regen/` 下 .py、.ML、.thy、.sh 文件的 SHA-256 清单和清单摘要），`resume` 时比对当前指纹与冻结指纹完全一致；既支持在未提交的开发工作树中运行跨进程续跑测试（`M8`），又能严格 fail-closed 拦截中途修改代码后续跑。核清旧进程与成本尾段，隔离旧租约，完成已决定事务，校验 journal 和 source/context/receipt 绑定。由 [CheckExecutor](../../regen/checker/check_executor.py#L393) 区分可核对的完成记录与 interrupted，按逐条提交判断剩余工作。已接受条目不再生成，必要时重新原生验证。恢复绑定的 provider 环境、工作区和检查点后，调用 reconcile_from_journals 补放经验与证书，重建队列和用量。无法确认旧进程或费用时保持 blocked，`recover-close-tail` 记录人工核对依据和实际补记金额或时长后再 resume。输入身份变化拒绝同 Campaign 续跑。P1 的 Hash Manifest Fast Resume 另行验证，Changed Campaign / Successor 暂缓。

**唯一仓库完成条件**。冻结终验快照，required Theory 为当前 Campaign 全部非 retired Theory，含运行期新建项。逐一核验完整封存，另核每个 retired 的持久退役记录、六条件和零残留归属。确认无未完成事务、未解决目标或依赖失效。从冻结全集核对每个 Spec 恰有一个有效 owner 和正向证明，核对最终源码、导入、证书、依赖与信任。

**洁净构建**。对当前 seL4 运行环境，在新目录从冻结的 `Semantic_Base` 构建 `session Generated_Refine = Semantic_Base +`，保留基础环境要求的 sessions，按拓扑顺序列出全部 required Theory。沿用 [build_generated_session](../../regen/checker/isabelle_node_checker.py#L1163) 的会话命名，目标源码逐字节复制并按证书的 source_hash 算法复核，禁止改写 header 或依赖运行期生成 heap。基础 Session 由冻结配置提供。独立构建成功才签发 Repository Seal，失败保留阶段、目标和诊断。

**可比较的报告**。向 `campaign_metrics_report` 传入 active、sealed、retired 的工作区全集，按 Theory 身份去重。已移出活动目录的工作区用只读归档提供等价账本，避免重新启动 Checker。用冻结 plan 的 Spec ID 集合逐项核对归属和完成数。最终 LOC 仅统计有效交付版本，含全部保留 helper 与复制证明。按 §4.2.2 汇总当前有效的原生消费对数并单列 helper 消费。历史成本完整计入，按 operation_id 与 WAL 对账，避免重复累加。分别报告实际模型输入、输出、缓存、检索交付量、适配尝试与成功、复验、构建及终验耗时。三策略在相同覆盖率下比较。

**资源观测**。以 Campaign 实际运行区间为观察窗，按时间积分配置容量。Worker 闲置率为可分配但空闲的 Worker 秒数除以总 Worker 容量秒数，另列占用中等待 Checker 的时间。Checker 利用率为实际占槽秒数除以配置槽位秒数，另列主机共享配额和原生执行区间。排队占比为各请求排队时长总和除以排队与占槽时长总和，单列取消和超时。可观测时记录 CPU 使用率和采样范围。缺失数据或分母为零标为不可用。记录预算告警、强制挂起及阻塞原因，正常缺少 eligible Theory 时允许闲置。

## 6. 验收矩阵

| 编号 | 场景和可判定的结果 | 证据 |
| --- | --- | --- |
| M0 | 直接消费 Planning 真实 bundle，篡改 projection 被拒。两个仅有建议边的 Theory 均可启动。用真实 Checker 跑过封存与多 provider 两个公开构建入口。 | 规划工件、原生构建回执 |
| M1 | 2 Worker、3 Theory。A yield 后先派未尝试 C，再恢复 A；不可运行的新 Theory 让位给可恢复项。重复派发同 Theory 失败。所有候选暂阻塞时无重复启动或空转。 | 确定性调度事件序列 |
| M2 | 同样两个运行实例分别配置 1、2 个原生槽。单槽出现排队且无重叠，双槽真实原生执行区间重叠。等待者仅一个租约；异 Theory 的 task_id 被拒。Sketch 或原生匹配在途时不能切换上下文。单槽下完整审计和构建在超时前完成，实际占槽峰值为 1，跨线程和跨 Checker 不持槽等待。同步操作抛错后排空计数归零。 | 真实 Socket、任务身份、原生时间戳 |
| M3 | yield 和新检查并发，已进入的任务被收割，新任务被拒。持久化后、on_yield 前中断只入队一次。接手恢复草稿、障碍和已确认游标；跳页或伪造大游标失败。旧 epoch 不能写入、发布或推进游标。直接跳到末页、改变页宽、断线或旧窗口确认均不能越过缺页。完整交付后重复确认只推进一次。并发编辑、Sketch 与原生重排受关闭标志约束。 | 确定性竞态、进程与 Socket 退出记录 |
| M4 | B 带有已接受 helper、Spec 和未完成草稿时导入 A。通过后旧证明均有新上下文回执，草稿保留；注入复验失败时旧 header、heap、版本和可见性完整可用。拒绝环、证书错配与过期请求。连续两次导入后原有一对 helper 消费仍为一对。注入 Library 延迟、旧通知乱序与重复重放，封存精确绑定最新有效版本。新回执不再命中的旧边退出统计。 | 真实 Isabelle、失败注入 |
| M5 | A 封存时并行尝试编辑、迁移、重复封存。只提交一份对应版本证书。三层传递依赖和两个直接 provider 都能构建，缺失或冲突版本被拒。提交后索引通知丢失可补建；真实使用和文本提及计数不同。菱形依赖中只直接导入两个中间节点，传递可见的 A 由实际自动化依赖归因。废弃 helper 只归档，缺 Spec 同步拒绝。注入超时、可修复错误与损坏证书，验证重试、挂起和阻塞分支。 | 真实 Isabelle、证书链和 Library |
| M6 | 在途 B 完成后再迁出 A。首个关联 helper 与迁移竞态只能有一方成功。分别在决定前、决定后和单侧写完时中断，重启始终唯一归属。新建失败无幽灵队列项。逐项破坏六个清理条件均阻止退役。迁出最后一项自动触发检查，提交后崩溃可补执行。退役候选在已开启窗口与新增计数中均不可见，历史 token 仍完整。 | 临时目录、故障注入与声明预检 |
| M7 | 两 Worker 并发消耗预算、重试、迟到 usage、模型退出无 yield、停止时有原生排队。无重复收费或退款，停止后排空进程；未知尾段阻止自动恢复。验证单次上限挂起、累计上限跨 Worker 生效和恢复后不重置。用已知时间轴核算闲置率、槽位利用率和排队占比。 | 可控时钟、进程及真实格式用量回执 |
| M8 | 同批第一条已接受、第二条未完成时终止进程。恢复仅重做未接受工作，已提交证书和游标可恢复；篡改身份、证据或存活旧 Worker 不能直接续跑。 | 新进程打开原运行目录 |
| M9 | 全部 Worker 空闲、仅部分证书、漏 owner、重复 owner、审计失败或 clean build 失败均无成功 Seal。两 Theory 通过认证依赖完成干净整仓构建，核对最终证明行数与消费。含合法退役组和运行期新组，核对同名 Generated_Refine、完整拓扑与封存源码逐字节一致。篡改退役记录、残留 Spec 或改写 header 均拒绝签发。 | 独立完整 Session 构建与最终清单 |
| M10 | 先使用真实隔离进程，再通过同一 Worker 入口运行小规模真实模型，覆盖启动、工具调用、主动暂停或受控停止、接手和封存。三种策略在确定性轨迹上先核对访问范围和成本，另行做等预算效果实验。 | 模型审计日志、进程回收、指标报告 |

### 6.1 代码生成双层验收测试套件（`regen/tests/management/`）

采用与 Module 01–03 一致的双层测试架构：**Layer A** 用可控时钟、并发栅栏与故障注入覆盖下列状态与崩溃点；**Layer B** 在 `HOL` / `Semantic_Base` 真实 Docker Isabelle 与真实隔离子进程 Worker 上验证原生构建、依赖归因与进程回收。

#### Layer A · 确定性状态机、竞态、预算与崩溃恢复套件（`test_management_deterministic.py`）

| 对应项 | 测试函数 | 构造与故障/竞态注入 | 可判定通过标准（Assertions） |
| --- | --- | --- | --- |
| **M1** | `test_M1_dual_queue_fifo_eligibility_and_blocked_quiescence` | `2 Workers, 3 Theories (A, B, C)`；A 先运行后 `yield`，另设一个前置不满足的 `D`。 | ① A `yield` 后空闲 Worker 先派 `Unattempted` 的 C，再恢复 `Suspended` 的 A（严格 FIFO）；② 并发对运行中 Theory 二次 `dispatch` 抛错拒绝；③ 不可运行的 D 不抢占可恢复项；④ 全部候选阻塞且无在途事务时协调器转 `blocked` 并给出精确阻塞原因，零空转循环。 |
| **M2（隔离与门禁）** | `test_M2_task_ownership_fencing_and_sync_native_drain_gates` | Theory A 与 B 共享 `CheckExecutor`；在 B 的 `check_sketch` 锁外执行期间发起 `yield_theory`，在 A 的 `lib_query(native_rerank=True)` 锁外执行期间发起 `request_import`，并注入一次同步原生抛错。 | ① B 用 A 的 `task_id` 调 `wait_check` 被拒绝且不写 B 的失败经验；② `_active_sync_native_ops > 0` 期间上下文切换与 `yield` 必须等待其归零；③ 同步原生操作异常退出后 `finally` 计数精确归零，不阻塞后续事务。 |
| **M3** | `test_M3_yield_closing_gate_idempotent_requeue_and_strict_window_ack` | 多线程同时通过 UNIX Socket 发 `yield_theory` 与 `edit_proof / submit_check / check_sketch`；模拟 checkpoint 落盘后、`on_yield` 前中断；构造 3 页（25 条）`query_since` 窗口。 | ① `_closing_epoch` 置位前已入队的检查被完整收割，置位后的并发写/检查/Sketch/重排全部拒绝；② 恢复补扫与迟到 `on_yield` 对同一 `checkpoint_id` 仅入队一次；③ 跳读第 3 页 `ack=True`、中途改 `page_size`、旧 epoch 确认均拒绝推进 `library_cursor`；按序读完 `1,2,3` 页后 `ack=True` 精确推进一次，重复确认幂等；④ `yield` 传入伪造大整数 `library_cursor` 无法放大持久游标。 |
| **M5** | `test_M5_sealing_fences_and_retry_exhaustion` | 后台封存持有栅栏时重试请求、提交冲突载荷并耗尽超时重试。 | 同请求 ID 只返回一个事务，冲突请求和迟到编辑失败，重试耗尽后转 blocked。 |
| **M6** | `test_M6_migration_crash_matrix_controlled_creation_and_empty_retirement`、`test_M6_helper_migration_race_and_retirement_guard`、`test_M6_six_retirement_checks_and_live_window` | ① 源端 B 检查在途时迁出 `unstarted` A，并与“给 A 加首个 helper”做双向栅栏竞态；② 在事务日志 `pre-commit`、`post-decision（未物化）`、`仅写完源侧` 三个断点崩溃重启；③ 测试受控新建 Theory 预检失败回滚；④ 迁走最后一个 Spec 后，逐一破坏空组六条件再全部满足。 | ① B 的在途 GREEN 正常入账后 A 才迁移，竞态仅一方成功；② 三个崩溃点恢复后全仓 `Spec` 恰好唯一归属，无双 owner 或丢 Spec；③ 新建预检失败无残留目录与幽灵队列项；④ 六条件任一不满足均禁止 `retired`；满足后自动退役，`ProofLibrary` 中该组的泛化候选（含已开启的 `since_windows` 与 `count_new_relevant`）立即不可见，历史成本在报告中完整保留。 |
| **M7** | `test_M7_budget_wal_thresholds_abnormal_exit_and_utilization_metrics`、`test_M7_two_processes_dispatch_and_cumulative_token_limits`、`test_M7_stop_drains_native_queue_and_rejects_failed_submission`、`test_M7_recover_close_tail_allows_resume` | 可控单调时钟 + 2 个真实子进程 Worker：并发上报 provider `usage`、一次重试、一次相同 `operation_id` 重复回执、一个子进程不调 `yield` 直接 `exit(0)`、一个触及单次派发上限、一个跨两次派发触及 Theory 累计上限、停止时仍有原生排队。 | ① WAL 金额与重试精确入账，重复回执零双计，无 `yield` 退出的进程自动安全收尾（全绿则转 `sealing`）；② 单次上限触发排空回 `suspended`，Theory 累计上限转 `blocked_budget` 且跨重启不重置；③ `stop` 后无孤儿进程；未知成本尾段阻止 `resume`，执行 `recover-close-tail` 补记后放行；④ 按固定时间轴精确核对 `worker_idle_ratio`、`checker_utilization` 与 `queue_ratio` 数值误差 `< 1e-6`。 |
| **M8** | `test_M8_crash_mid_batch_same_campaign_resume_and_tamper_rejection`、`test_M8_published_artifact_digest_survives_event_hashing` | 同一批 `[Spec_1, Spec_2]` 中 `Spec_1` 已逐条提交 `ProofCommits`、`Spec_2` 正在检查时强制终止协调器；另构造篡改 `projection_sha256`、修改 `regen/` 源码清单摘要、存在存活旧 Worker PID 三种异常现场。 | ① 新协调器进程 `resume` 后 `Spec_1` 保持 GREEN 不重做，仅恢复 `Spec_2`，已封存证书、Library 经验与游标完整恢复；② 三种篡改/未清场现场均 fail-closed 拒绝自动续跑。 |
| **M10（适配器）** | `test_M10_model_adapter_isolated_offline_client` | 使用临时 HOME 和离线客户端经 ModelIsolation 启动，调用 summary、read_entry 和 yield。 | 回收隔离进程，确认 checkpoint、缓存用量、软阈值告警与单目标 token 归因。 |

#### Layer B · 真实 Docker Isabelle + 隔离 Worker 进程端到端套件（`test_management_live_isabelle.py`）

| 对应项 | 测试函数 | 真实环境场景构造 | 可判定通过标准（Assertions） |
| --- | --- | --- | --- |
| **M0 & M2（原生）** | `test_live_M0_M2_planning_bundle_single_vs_dual_slot_and_no_nested_deadlock` | 直接加载 Module 01 `build_bundle` 产出的真实 `repository-plan.json`（含两条互指 `suggested_imports` 的 Theory）；分别在 `native_slots=1` 和 `native_slots=2` 下通过真实 UNIX Socket 并发提交证明，并在 `native_slots=1` 下执行一次完整封存审计与构建。 | ① 篡改 `projection_sha256` 启动即拒；互有建议边的两 Theory 均可无阻塞并行启动；② `native_slots=1` 下原生事件零重叠且封存审计/构建不自死锁（`peak_active == 1`）；③ `native_slots=2` 下两容器 ML `candidate_execute` 时间区间真实重叠。 |
| **M4** | `test_live_M4_nonempty_consumer_import_reverification_rollback_and_dedup` | 在 `Semantic_Base` 下，消费者 B 先证成本地 `local_h`、消费 `local_h` 的 `b1`，并留 `b2` 未完成草稿；随后① 注入一次复验失败（如声明/名称冲突）；② 正常 `request_import(A)`，再用 `A.a` 证成 `b2`；③ 再导入第二个独立 `A2`（连续两次 `import_revision`），同时注入乱序/重复 Library 通知。 | ① 复验失败时 B 的旧 Header、旧 Heap、旧 `proof_revision_id` 与草稿 100% 原样可用，且无残留 `candidate_checker` 容器或 `residents` 项；② 导入成功后 `local_h`、`b1` 均获得新上下文原生回执且 `prop_digest` 完全相等，`b2` 未完成草稿保留；③ 连续两次导入后，报告中 `local_h -> b1` 的有效原生消费对数恒为 `1`（`superseded` 旧边不累加），B 封存精确绑定最新有效版本。 |
| **M5** | `test_live_M5_diamond_transitive_seal_attribution_and_failure_routing` | 构造真实四节点菱形图 `A -> {B1, B2} -> C`：`A` 导出 `[simp]` 引理 `h_root` 并留一个废弃 `oops` 草稿 helper `h_unused`，封存期间并发尝试编辑/二次封存；`B1, B2` 导入 `A` 并各自封存；`C` 仅直接申请导入 `B1` 和 `B2`（Header 不写 `A`），`C` 的证明经 `simp` 实际触发 `A.h_root`（另加一条仅在注释提及 `B2` 引理的对照）；另注入一次构建超时和一次未完成 Spec 封存请求。 | ① 仍有未完成 Spec 的封存同步拒绝且保留租约；`A` 的废弃 `h_unused` 自动不进入导出 `.thy` 且原样归档，并发封存仅产出一份证书；② `C` 的 Header 仅含 `B1, B2`，`ROOT` 闭包含 `A, B1, B2`，编译与封存全绿；③ Library 查询 `A.h_root` 对 `C` 显示 `direct_imported_fact`（`direct=False`），`C` 的原生 `THM_DEP` 精确归因到 `A.h_root`（注释提及对照消费数为 `0`）；④ 超时进入 `seal_retryable` 并在不占 LLM Worker 下重试成功。 |
| **M9 & M10** | `test_live_M9_M10_cleanroom_repository_seal_and_worker_process_e2e` | 通过生产 `workers.py` 启动隔离子进程 Worker（仅挂载只读输入、隔离 Socket、`/tool.py` 与笔记目录）：包含 2 个有认证导入依赖的封存 Theory、1 个迁空后合法 `retired` 的初始 Theory、1 个运行期受控新建并封存的 Theory；跑完 `integration.py` 终验，再分别注入“少封存一个组 / 改写封存 `.thy` Header 1 个空格 / 篡改 retired 记录”做负例核验。 | ① 干净临时目录下不使用任何运行期 `Generated_Refine` heap，仅从 `Semantic_Base` + 导出 `.thy` 构建同名 `session Generated_Refine` 一次 GREEN 并签发 `Repository Seal`，所有 `.thy` 与各自 `seal-certificate.json` 的 `source_hash` 逐字节一致；② 任一负例均拒绝签发 `Repository Seal`；③ 最终报告的固定 Spec 完成数等于冻结全集总数，包含 `retired` 组历史开销的 Token/LOC/消费对数对账无误，退出后 `docker ps --filter "name=regen-"` 与孤儿 Worker 进程均为 `0`。 |

#### 长跑前的故障注入与判据

| 范围 | 必须观察到的结果 |
| --- | --- |
| M7、M9 收尾 | yield 后延迟 2.6 秒返回第二轮，封存移交后延迟 2.5 秒返回首轮。前者共计 12，后者计 12。普通诊断和末行无换行均不漏算。缩短宽限并截断末条 JSON 时保留前轮 9 个 token 和待闭合记录。 |
| M7 并发预算 | 两个隔离进程各报 6 后继续等待。全局 12 触发停止，不能执行等待后的第二次收费。另测未退出即拒绝派发、单方结算不翻倍、重开 WAL 后拒绝调低已观测总数。 |
| M6、M9 迁入 | 上游名和保留名在建组前拒绝。已有目标声明预检失败时双方摘要和归属不变。真实 B 先导入 A，再接收 Old 的 Spec，随后迁至 New。 |
| M4、M5 事务与索引 | 分别在决定前、决定后中断导入，核对旧前缀与恢复目录。删除生成目录或堆目录必须拒绝激活。模拟 SQLite 锁冲突，已发布证书仍有效，补放后只计一次。不可恢复的路径错误只调用一次构建。 |
| M3 请求去重 | 缩小到两个缓存槽，阻塞第一个请求并施加淘汰压力。其重复请求共享执行，超时与排空错误可重试，同 ID 更换载荷被拒绝。 |
| M4、M6、M9 成本与索引 | 连续导入后 helper 保留三个历史版本，FTS 无淘汰行。退役后旧 ID 不能展开，归档保留 5 个 token，整仓总额 29。 |

### 6.2 如何执行验收

从 `proofmason-v4` 工作树根目录运行。下列命令均不访问模型服务。测试使用临时 Campaign，退出后清理工作区。需要留存完整日志时，将标准输出和错误输出一起重定向到工作树以外的文件。

```bash
python3 -m unittest -v \
  regen.tests.management.test_management_deterministic \
  regen.tests.construction.test_theory_construction.TheoryConstructionDeterministicTests \
  regen.tests.library.test_proof_library_and_harness.ProofLibraryDeterministicAndHarnessHealthTests \
  regen.tests.checker.test_checker_core_primitives \
  regen.tests.checker.test_severe_bug_fixes \
  regen.tests.planning.test_initial_planning.InitialPlanningDeterministicTests

python3 -m unittest -v regen.tests.management.test_management_live_isabelle
python3 -m regen.management run --help
python3 -m regen.management recover-close-tail --help
git diff --check
```

- [Layer A](../../regen/tests/management/test_management_deterministic.py) 在常规 Python 环境中使用可控 Checker。M7 的进程、费用闭合用例和 M10 的模型适配器离线用例额外需要 Docker。容器测试使用 `python:3.11-slim`。M8 强制结束的是测试协调器进程。真实 ML 证据由 Layer B 提供。
- [Layer B](../../regen/tests/management/test_management_live_isabelle.py) 需要 Docker、Isabelle 镜像及可用的 Semantic Base。先确认 4 个用例实际执行，`skipped` 不计通过。M0 在 ML 内部记录开始与结束微秒时间，双槽要求 `min(end) > max(start)`，单槽要求无交集。排队、复制 heap 和启动容器均不算原生执行重叠。
- **M10 分两步验收**。进程和 RPC 合同使用固定脚本，按 JSONL 交付模拟的 `turn.completed.usage`。真实模型效果实验另行指定模型与预算。固定脚本成绩不能推出检索能节约多少 token 或证明行数。
- **故障判据**。M6 只允许决定前的原归属或决定后的新归属。M8 恢复时先核对代码和输入身份，检查活跃 PID 和未闭合操作。M9 每个负例必须在签发新证书前失败。只检查目录里存在一份历史证书不能判定本次通过。

### 6.3 运行入口与证据

`python3 -m regen.management run RUN_DIR` 和 `resume RUN_DIR` 都需要 `--bundle`、`--dataset`、`--limits`，并明确选择 `--worker-command` 或 `--model`。前者接收 JSON 字符串数组并在隔离容器内执行，后者复用配置中的镜像、模型隔离和凭据清理机制。仅在明确选择模型后启动模型调用。两个入口都支持 `--workers`、`--slots`、`--policy` 和 `--worker-close-grace SECONDS`。收尾宽限须为有限正数，续跑保持一致。预算 JSON 支持正整数 `wall_seconds`、`tokens`、`dispatch_tokens`、`theory_tokens`，在收到用量回执后实施上限。另可提供 `dispatch_soft_tokens`、`theory_soft_tokens` 作为告警值。当前工作树没有默认的 `regen/config/proof-models.json`，模型模式需用 `REGEN_MODEL_CONFIG` 指向受控配置。运行中可用 SIGINT 或 SIGTERM 请求停止。

| 工件 | 验收时应核对的内容 |
| --- | --- |
| `campaign.json` 和 `management/*.json` | 计划、投影、代码清单、运行环境、预算、派发和事务决定链。续跑必须保持原有身份。 |
| `theories/<T>/acceptance/` 与 `document/draft.thy` | 逐条 GREEN、新旧命题摘要及未提交草稿。证据以接受记录为准。 |
| `theories/<T>/calls/<dispatch_id>/` 和 `budget.sqlite` | 调用摘要、事件、标准错误和用量。未知用量保持未闭合，核对 PID、容器和实际费用后，通过 `recover-close-tail RUN_DIR OPERATION_ID --usage JSON --note TEXT` 补录该派发的完整累计用量，逐字段不得低于已观测值，再续跑。 |
| `theories/<T>/seal-certificate.json`、`publication.json` 或 `retirement.json` | 封存证书与发布决定一致，或退役证据满足六条件。 |
| `library.sqlite` 和 `report.json` | 活跃与历史版本、原生使用对、实际模型 token、检索估算、证明行数、占槽与等待时间。 |
| `repository-seal.json` | 完整 owner 映射、各 Theory 的证书 ID、从基础 Session 重建的原生证据和最终统计。CLI 成功退出码为 0，partial 或 blocked 为 2。 |

### 6.4 环境与验收边界

本机有两套不同的测试输入。Layer B 复用 Construction 的 `_live_semantic_base_checker_factory`。其中 `refine-planning-input-current/checker-assets/l4v` 为失效链接，该夹具取主仓 `verification/l4v`，复制父 heap 时排除 `Generated_*`。生产入口使用 `load_context`，严格拒绝缺失资产和混有生成 Session 的基础目录。CLI 独立验收采用 `ours-refine-astra-low48h-machine-a-20261202-001/dataset`，上下文 ID 为 `checker-context:47490514d88d5ab43691`。两组测试均只使用合成的固定声明。

**验收范围与限制**

- `blocked_budget` 是调度阻塞原因，底层工作区可保持 `suspended`。派发上限和累计上限依赖实际回执。达到软阈值时记录告警并附在后续工具响应中。按已成功访问和操作的目标集合归因，只有单一 Spec 的派发进入 `single_spec_dispatch_tokens`。多目标和缺少归属证据的用量保留在 `shared_or_unattributed_tokens`。当前没有逐 token 实时硬截断、按 Spec 精确拆分共享调用或 CPU 采样。
- 单次派发内的 `request_id` 去重保存在 Harness。跨重启依据持久事务、接受链和证书恢复，不能依赖旧 Socket 重放响应。
- 可重试封存超时由后台重试。当前已接受证明只允许保持不变，无法安全自动修复的封存错误转 `blocked`。尚无失效并改写已接受证明的修复流程。
- 真实模型调用与三策略等预算对比独立进行。统计管道可以验证计数，实际模型成本、辅助引理使用率和总 proof LOC 的改善仍须通过对照实验确定。

### 6.5 实测记录

验收日期为 2026-12-12。数值为这次小样本测试的运行证据。测试使用的声明、固定脚本和用量均为验收夹具，不能视为 seL4 实验结果。

#### 本次六项修复后的复验

- 联合回归 67 项全部通过，用时 59.776 秒。Management 共 23 项，新增 9 项。另 44 项覆盖 Construction、Library、Checker 和 Planning。双进程共享预算、收尾回执、截断尾账、暂存目录恢复、SQLite 持续不可用与重启补放均有断言。
- 真实 Isabelle M4 通过，用时 778.477 秒。封存发布、导入复验均注入 SQLite 锁冲突。补放后连续导入、逆序通知与全量重放均未造成重复消费。旧版本不再占用 FTS 召回窗口。
- 真实 Isabelle M9/M10 双槽通过，用时 495.441 秒。B 已导入 A 时接收迁入目标，声明预检在 `Generated_Refine` 中通过。封存后延迟交付首轮回执，整仓洁净构建通过，3 个固定目标、3 行证明、1 对跨 Theory 原生消费、29 个夹具 token，含 Old 的 5 个。缺封存、源码篡改、退役记录篡改均拒绝签发。
- 本次重跑以上两个真实用例。两者启动后又补充了协调器空闲时补放、待补放标记恢复和拒绝迟到候选的逻辑，这些增量由最后的联合回归覆盖。CLI 帮助、Python 编译和空白检查通过。检查时未见残留的 `regen-` 容器或模型守护进程。未调用付费模型。

#### 修复前的基线记录

- 联合回归共 58 项通过，用时 50.513 秒。其中 Management 14 项，其余 44 项来自 Planning、Construction、Library 和 Checker。此前并行运行多组 Isabelle 构建时，Library 的 500 次写入耗时 4589.3 ms，超过 4500 ms 门槛。构建结束后以相同门槛重跑通过。高负载下的性能稳定性仍需单独评估。
- 四个真实 Isabelle 用例分次执行并全部通过。完成后检查 Docker 和宿主进程，未发现残留的 `regen-` 容器、隔离 Worker 或守护进程。
- 单槽和双槽的 M0/M2 通过，用时 242.982 秒。双槽在两个容器的 ML 执行区间发生重叠。单槽完成了原生检查、完整审计和封存。
- M4 用时 780.181 秒。失败注入后保留旧上下文，连续两次成功导入后反向重放旧通知，再补扫 journal。有效本地消费对数仍为 1，封存版本与最终接受版本一致。
- M5 用时 1072.632 秒。A 封存时旧租约编辑和重复封存均被拒绝，超时触发一次后台重试。C 只直接导入 B1 和 B2，传递可见的 A.h_root 经 `simp` 实际消费，注释提及未增加计数。整仓洁净构建通过。
- M9/M10 的整仓场景分别运行了单槽和双槽，双槽用时 527.723 秒。A、B、New 三组完成并封存，Old 退役。3 个固定目标、3 行证明、1 对跨 Theory 原生消费、0 对 helper 消费。测试账本合计 29 个 token，含退役组历史的 5 个。三种负例均拒绝再次签发。
- CLI 在独立 Python 进程中执行 `run` 与 `resume`，相同输入和同一份代码下重复洁净构建，Theory 证书 ID 保持一致。账本仍为 12 个测试 token，全部归入唯一目标 `one`。首次验证时曾发现发布工件摘要被事件摘要覆盖，已分离字段并补充了独立回归。

### 6.6 后续范围

快速哈希清单恢复（Hash Manifest Fast Resume）和基于结构相关性的调度按 PDF §8 分别保留到 P1、P2。Changed Campaign、部分正向发布和等预算消融独立验收。


### Scheduling 长检查回归

- `python3 -m unittest regen.tests.checker.test_prefix_progress regen.tests.management.test_management_deterministic` 覆盖持续推进与无进度、重复等待、租约隔离、调度器换人、停止取消、Watchdog 后未执行条目和账本结算。
- 设置 `PM_SCHEDULING_FIXTURE` 指向含原始 `Scheduling-chk-8e9b04a69ddd` 任务的实验目录，运行 `python3 -m unittest regen.tests.management.test_scheduling_replay`。测试在临时目录复制已接受的 33 条证明和原任务快照，使用真实 Isabelle，保留 ML 候选时限，仅将宿主机等待候选响应缩到 15 秒。验证后台收割时其他 Theory 能获得唯一 Worker 配额、原任务没有新增 GREEN、剩余条目未检查、可重新派发和读取回执。整个过程不启动模型。

### 单次兼容升级与累计截止点

在停机并完整备份后，首次 resume 可指定 `--upgrade-code OLD_SHA256 NEW_SHA256`，两个值均为 code_fingerprint 的 source_sha256。每个无回执派发须逐一传入 `--unknown-operation ID`。只接受白名单内的修复模块、相同的非代码身份和纯墙钟限额。进程或容器仍存活、缺失派发清单不匹配、存在用量证据、归属已改变或证明链不一致都会拒绝此次登记。保留 campaign.json。budget.sqlite 的单次登记事务同时保存新旧身份、证明头、历史计时和缺失回执证据。upgrades/upgrade-0001.json 可从事务重放。此后使用完全相同的新代码直接 resume。

`interrupted_usage_unknown` 不占 Worker 配额，用量为空，报告 receipts_complete 为 false。若取得账单，可用 recover-close-tail 提供用量及依据。保留中断前已计时间和全部已接受证明。累计截止参数 `--until-generation-ms` 不包含 Planning，且不会延长单段或总预算。例如初始规划 220 秒时，累计 8 小时的生成截止为 28580000 毫秒。分段比较时须区分修改前后的版本。

验收运行 `python3 -m unittest regen.tests.management.test_upgrade`，另在完整备份副本上检查 20 条 Theory 提交链、封存、Library 表内容、三路 Isabelle 声明检查以及第二次无升级参数的恢复。
