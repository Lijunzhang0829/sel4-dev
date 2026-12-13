# Module 03 · Proof Library & Theory Subagent Harness（`regen/library/` + `regen/construction/agent_*`）构建方案与验收定稿

> **职责边界**：将单 Theory 的 **Subagent Harness**（`regen/construction/agent_harness.py` + `agent_tools.py`）与全仓 **Repository Proof Library**（`regen/library/`）作为同一轮交付，在 Construction 的真实 `ProofCommits` 提交点与真实 Isabelle 工件上联调。首版围绕核心闭环——**未封存 Local GREEN 经验的实时入库 → 基于真实残余子目标与类型化特征的结构化召回 → 按需展开与本地适配/认证导入 → 精确归因与成本核算**；失败经验首版仅保留独立记录与读取接口（区分证明受阻、环境故障与超时），不混入成功经验默认排序。

---

## 1. Theory Subagent Harness 三端口落地合同

每个被派发的物理 LLM Worker 获得独立沙箱工作目录与 UNIX Socket `/tool.py` 客户端，服务端绑定一个带 `lease_epoch` 的宿主 `TheorySession`，所有操作经由以下三个明确端口收口：

| 端口 | 暴露动作 | 定稿行为合同 |
| --- | --- | --- |
| **Construction 端口**<br>（本地文档与检查） | `summary` / `read_entry` / `edit_proof` / `edit_proofs` / `add_helper` / `check_sketch` / `submit_check` / `wait_check` | Theory 身份与 `lease_epoch` 由服务端强制绑定；Agent 可在自身工作目录自由记笔记，但修改证明必须走 `TheorySession` 版本与编辑锁检查。编辑接口支持显式附带 `adapted_from=[artifact_ref]` 以绑定借鉴来源。 |
| **Library 端口**<br>（检索、展开与增量） | `lib_query` / `lib_expand` / `lib_new_since` | `lib_query` 返回紧凑短卡；`lib_expand` 按需展开指定版本的命题、假设、脚本或依赖；`lib_new_since` 读取上次确认游标后的增量知识。检索工作集按 **`(theory_id, target_entry_id, draft_source_sha256)`** 持久化，跨 Worker 接手可无缝续接。宿主端精确记录每次检索/展开实际交付给模型的字符数与估算 token。FTS 检索与脚本展开**无需占用 Isabelle 槽位**；仅显式请求当前上下文原生定理匹配时才借用 Checker 资源。 |
| **Management 端口**<br>（`ManagementHooks` 窄接口） | `request_import` / `propose_migrate_spec` / `yield_theory` / `request_seal` | Management 拥有 Worker 配额、派发停止、导入 DAG 与认证证书；Construction 拥有本地提交与在途检查。`request_import` 必须携带目标 `provider_theory`、指定 `seal_id` 与调用方当前预期 `context_revision`，由 Management 提交时复核无环与版本。单模块联调使用 `StubManagementHooks` 驱动调度，但**封存证书、导出映射与依赖回执必须来自真实 Isabelle 构建与审计产物**（单纯调用 `workspace.seal_and_archive()` 仅冻结工作区，不签发可导入凭据）。 |

### 1.1 两项关键运行时边界修正
1. **锁外异步/解耦通知 + 按不可变 `commit_ref` 回源读取**：
   - 修正 `workspace.py` 中 `commit_entry_critical` 在 `self._lock` 锁内同步调用 `experience_publisher` 并直接传内存文本的做法（避免 SQLite 写锁竞争阻塞 Theory 编辑，也防止回调异常造成“journal 已入账但调用方收到报错”的不一致）。
   - `commit_entry_critical` 在锁内完成 `ProofCommits.append()` 与元数据保存后，构造确定性 `commit_ref = {campaign_id, theory_id, commit_id, sequence, entry_id, proof_revision_id, context_revision, evidence_path}`，**释放 `self._lock` 后**再通知 Library `index_local_commit(commit_ref)`。
   - Library 一律通过 `ProofCommits.replay_snapshot(commit_id=...)` 与不可变 `check.json` 读取当时的精确声明、脚本、上下文与审计回执，绝不读取后续可能已被改写的 `draft.thy`；若通知在进程崩溃中丢失，重启后直接从 `ProofCommits` 提交链幂等补放。
2. **Worker、工作区与原生 Checker 槽位三者独立释放**：
   - `yield_theory` 先排空或取消并收割在途检查，再持久化障碍摘要、**已确认处理完毕的 `library_cursor`** 及目标检索工作集，最后释放 `lease_epoch` 与驻留 `BatchWorker`。新 Worker 从磁盘工作区与检查点恢复，不依赖旧控制器内存态。

---

## 2. Repository Proof Library（`regen/library/`）架构与六项定稿口径

保留**两个物理 SQLite、三个逻辑视图**：
- **只读基础库**：冻结的 `parent-premises.sqlite`（`Frozen Foundation View`）；
- **Campaign 动态库**：`runtime-library.sqlite`（承载 `Certified Generated Facts View` 与 `Dynamic Experience & Feedback View`，覆盖生成事实、成功证明经验、泛化 lineage、认证导出限定名映射、失败经验独立表及消费反馈账本）。

### 2.1 跨 Theory 依赖通过认证导出精确连接（禁止后缀猜测）
- 局部 `BatchWorker` 检查中的临时 Theory 名为 `Batch_Check_<hash>`，而跨 Theory 导入后消费者 `Thm_Deps.thm_deps`（基于 `Global_Theory.lookup_thm_id`）产出的 `canonical_name` 为封存 Theory 的真实内部限定名（如 `<CheckpointTheory>.<OptionalLocale>.<FactName>` 及对应 `fact_index`）。
- 在全 Theory 封存审计（`isabelle_node_checker.py` `proof_dependency_audit_ml` / `seal_evidence.py`）与 `index_certified_export(seal_ref)` 中，直接从 Isabelle 内核导出的每个目标 `targets` 提取真实 `(exported_canonical_name, fact_index)`，并在该 `(campaign_id, seal_id)` 范围内精确绑定至 `(theory_id, entry_id, proof_revision_id)`。
- 消费者 `B` 的原生依赖回执严格按 **`B` 提交时实际绑定的 `committed_imports` 与对应 provider `seal_id`** 解析：严禁从 `Batch_Check_*` 推算名字，也严禁跨 Theory 沿用本地唯一短名后缀回退。未匹配到的外部依赖保留原始 `(canonical_name, fact_index)`（待导出索引补齐后可重算），**唯有唯一精确映射成功才计入跨 Theory 定理消费**。

### 2.2 查询端与经验端采用各自权威的子目标来源
- **查询端（消费者 `B` 发起召回）**：`observation_ref` 必须完整绑定 **`{task_id, entry_id, segment, source_sha256, context_revision}`**（因单次批量 `submit_check([A, B])` 会产出多份分段 `000001/check.json`、`000002/check.json`，仅传 `task_id` 有歧义）。Library 校验绑定一致后读取失败命令前的原生 `goals` 与 `local_assumptions`；若该次失败无原生 proof state（如外层语法拒绝），自动退回固定命题与可用诊断并显式标明 `query_source`。Initial Planning 产出的 `knowledge_associations` / `suggested_imports` 仅作候选发现线索，不赋予可见性。
- **经验端（生产者 `A` 入库索引）**：
  1. **主索引粒度**：每个取得 `Local GREEN` 的 `helper` 与 `contract` 作为独立条目入库（`entry_kind = 'accepted_helper' | 'accepted_contract'`），并关联其支撑的同 Theory 消费者链；
  2. **Isar 显式子目标辅助入口**：从已接受的 Isar 结构化脚本中确定性提取带源码行号偏移的显式 `have` / `show` 命题（`entry_kind = 'isar_subgoal'`），命中后展开回所属成功脚本对应片段；
  3. **泛化候选**：未证明或草图阶段的泛化提议标记 `entry_kind = 'generalization_candidate'`，记录来源 helper、拟抽象参数、保留前提与预期消费者，绝不冒充已证事实。

### 2.3 原生 `audit` 采集类型化特征（升级 `audited-batch-worker-v4`，兼容 v2/v3 回放）
- 在 `batch_checker.ML` 的 `audit` 阶段，对每个通过检查的 `thm` 直接从 `Thm.full_prop_of thm` 提取轻量类型化结构摘要：
  - `prop_digest`（带规范化协议版本号的命题项摘要）、`concl_head`（结论顶层常量/操作符）、`consts`（排序去重的全限定常量名列表）、`types`（排序去重的类型构造子列表）、`prem_count`（外层前提数），并保留指向该提交审计产物的 `typed_term_ref` 与 `env_version`。
- **协议严格演进**：由于 `batch_audit.py` 严格校验 XML 标签与属性，新增 `<signature .../>` 结构同步将日常协议升级为 **`audited-batch-worker-v4`（XML `version="4"`）**，同时完整保留 `v2`（无依赖、无签名）与 `v3`（有依赖、无签名）回执的只读回放能力。尚未经过 Isabelle elaboration 的泛化候选显式标记 `feature_source = 'syntax_only'`。
- **标准四步召回流水线**：
  `FTS5 / 标识符子词粗召回` → `类型构造子 / 全限定常量 / 结论顶层结构重排` → `返回带 usage_mode 与 entry_kind 的紧凑短卡` → `Agent 按需 lib_expand 或对当前上下文可见事实触发 premise_structure 原生匹配`。

### 2.4 SQLite WAL 并发、提交链幂等补建与固定窗口分页
- **单调事件流与冲突检测**：`runtime-library.sqlite` 开启 `WAL`、`busy_timeout=30000` 与 `FOREIGN KEY`；采用短写事务（进程内写锁 + `BEGIN IMMEDIATE`）。`library_events` 以确定性 `event_key` 去重：相同 `event_key` 且内容摘要一致时幂等忽略、不产生二次副作用；若同一 `event_key` 对应不同载荷摘要则立即抛错报警。验收要求 `seq` 严格单调递增、有序（允许 SQLite `INSERT OR IGNORE` 自然产生的序号空洞，不假设稠密连续）。
- **崩溃补建（`reconcile_from_journals`）**：扫描各 Theory 的 `ProofCommits` 权威提交链与已落盘的 `seal` 证书，按提交顺序重放缺失的 `index_local_commit` 与 `index_certified_export`；补建执行任意多次结果严格一致。
- **固定窗口增量翻页与游标隔离**：
  - `lib_new_since` 首次打开窗口时锁死当前最大序号 `upper_seq = U` 并冻结本次过滤快照，后续翻页严格在 `last_seq < seq <= U` 范围内分页；翻页中途其他 Theory 新增的 `seq > U` 事件留待下一窗口。
  - **游标推进纪律**：仅当完整窗口 `(last_seq, U]` 被当前有效 `lease_epoch` 确认消费（读完最后一页或显式 `ack` / `yield` 保存）后才推进该 Theory 的持久 `library_cursor`；针对单条目标的普通 `lib_query` 过滤检索**绝不推进**全 Theory 增量游标；旧租约 Worker 的任何游标更新或编辑一律拒绝；给 Management 调度的 `count_new_relevant` 恒为纯只读查询。

### 2.5 四种实时 `usage_mode` 与 `entry_kind` 双字段防误用
- 每次 `lib_query` 与 `lib_expand` 均按**调用者当时的已接受 `committed_imports`、`context_revision`、已接受前缀及作用域**动态现算，不缓存可见性：
  1. `direct_local_fact`：同一 Theory、同一 `context_revision` 下位于当前已接受前缀且作用域可见的 GREEN 条目；
  2. `direct_imported_fact`：生产者已认证导出，且调用者 `committed_imports` 已固定绑定该版本的 `seal_id`（即使生产者后续有新活动，仍按调用者已绑定的版本解析）；
  3. `importable_certified_fact`：生产者已有认证导出（`seal_id`）、调用者尚未导入且导入不构成环，短卡返回 `{provider_theory, checkpoint_theory, seal_id}` 供申请 `request_import`；
  4. `adapt_locally_only`：生产者尚未封存（仅 `Local GREEN`）、或属于历史上下文版本、或为 `isar_subgoal` / `generalization_candidate`、或导入成环——短卡与展开结果均明确标注**禁止直接按定理名引用，仅可在本地适配脚本后重新通过原生检查**。

### 2.6 三层复用动作拆解与 `L5` 三策略成本核算管道
- **严拆“已读 / 尝试适配 / 适配成功 / 原生定理消费”**：
  1. `expanded`：调用 `lib_expand` 即自动登记已读及交付字节/token；
  2. `adaptation_attempted`：编辑草稿时显式声明 `adapted_from=[artifact_ref]`，且**该草稿版本首次送交原生检查**时记 1 次适配尝试（仅展开未送检记 0 次；未声明来源的手工改写记为 `unattributed`，不臆造归因）；
  3. `adaptation_succeeded`：上述绑定了 `adapted_from` 的候选检查取得 `Local GREEN` 并成功入账；
  4. `native_theorem_used`：由原生依赖回执（同 Theory v4 `Thm_Deps` 或跨 Theory 认证导出精确映射）确认的去重 `(provider_revision_id, consumer_revision_id)` 对数。
- **三种检索策略模式（统一由 `LibraryPolicy` 控制，支撑 `L5`）**：
  - `facts_only`：仅开放冻结基础事实与已认证导出的生成事实声明（屏蔽未封存经验与证明脚本展开）；
  - `raw_workspace_browse`：模拟旧版按名称/子串浏览其他工作区已接受源码并整段读取脚本；
  - `structured_library`：完整开放未封存经验、残余子目标查询、类型化特征重排、短卡预览与按需 `lib_expand`。
- **不重不漏的成本与代码量账本**：分别统计 ① 检索工具交付字符数与估算 token、② 模型 API 实际 `input_tokens / output_tokens / cached_input_tokens`（工具输出进入对话上下文后不再与模型 `input_tokens` 重复相加）、③ 去重原生 helper–consumer 消费对数、④ 包含全部保留本地 helper 与本地适配/复制证明在内的最终总 `proof LOC`、⑤ 固定 Spec 完成数（对齐覆盖率后再比成本）。

---

## 3. 本模块验收测试矩阵（L1–L5）

| 用例编号 | 用例名称 | 可判定的验收通过条件 |
| --- | --- | --- |
| **L1** | **未封存经验跨顶层目标召回与适配** | Theory `A` 的 helper `H` 取得 `Local GREEN`（`A` 仍有未完成 Spec 未封存）。Theory `B` 的顶层 Spec 与 `A` 不同，先执行一次真实 Isabelle 失败检查（RED）获得带原生残余子目标的 `observation_ref`，据此通过 `TheoryAgentHarness` 召回 `A.H`：短卡标为 `adapt_locally_only`；`lib_expand` 拿到 `A` 当时接受的精确脚本（即使 `A` 随后编辑其他草稿也不受影响）；`B` 绑定 `adapted_from` 在本地适配并通过真实 Isabelle 检查，记 `adaptation_attempted=1, adaptation_succeeded=1, native_theorem_used=0`；另一仅 `lib_expand` 但未送检的对照组 `adaptation_attempted == 0`。 |
| **L2** | **真实 Isabelle 认证导入与精确跨 Theory 消费** | 用真实 Isabelle 对 `A` 执行完整审计与 `Sealed_Refine` 封存构建，通过 `index_certified_export` 注册真实导出限定名与 `fact_index`。`B` 导入前查询显示 `importable_certified_fact`（附 `seal_id`），经 `StubManagementHooks.request_import` 导入后查询变为 `direct_imported_fact`。`B` 提交真实证明通过后，原生依赖唯一映射回 `A` 的确切 `helper_revision`。同时构造**同短名干扰项**与**仅在注释/文本提及但内核未使用的对照项**，验证二者均不产生错误跨 Theory 消费计数。 |
| **L3** | **泛化 lineage 与实证验证边界** | 登记从具体 helper `H_conc` 派生的泛化候选 `H_gen`（可按 lineage 查询，标为 `generalization_candidate` / `syntax_only`）；`H_gen` 自身通过原生检查取得 `Local GREEN` 后立即可作为 `accepted_helper` 经验被召回（带 v4 类型化特征），但此时 `verified_generalization == False`；消费者若仅使用了旧 `H_conc` 或仅展开过 `H_gen` 而独立证成，`verified_generalization` 保持 `False`；唯有已接受消费者回执的原生依赖确实命中 `H_gen` 的 `proof_revision_id` 后才翻转为 `True`，且失败经验与条件 `sketch` 均不混入成功召回结果。 |
| **L4** | **多写者并发、崩溃补建、固定窗口翻页与租约接手** | 两个生产者并发提交；模拟“journal 已落盘、Library 通知丢失”的中断后连续执行两次 `reconcile_from_journals`，验证每份经验与消费边仅入库一次，且相同 `event_key` 篡改不同载荷时显式报错。`B` 调用 `lib_new_since` 翻页中途 `C` 新增提交，验证新事件不挤占当前窗口、在下一窗口可见；`B` 在确认窗口前异常退出/换 Worker 接手，新 Worker 可重读未确认窗口，而旧 `lease_epoch` 既不能编辑也不能推进持久 `library_cursor`；`count_new_relevant` 反复调用不改变任何游标。 |
| **L5** | **三策略控制与成本/LOC 核算管道验证** | 在同一基础环境、合法可见范围与确定性驱动脚本下，分别以 `facts_only`、`raw_workspace_browse`、`structured_library` 运行 Harness：验证策略门禁严格生效（如 `facts_only` 拒绝展开未封存脚本），且核算器精确输出检索交付字符/估算 token、模型输入输出与缓存 token（无双重累加）、去重原生消费对数、含全部本地 helper 与适配脚本的最终 `proof LOC` 以及固定 Spec 完成数。 |
