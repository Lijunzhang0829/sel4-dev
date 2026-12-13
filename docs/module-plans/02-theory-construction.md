# Module 02 · Theory Construction（`regen/construction/`）构建方案与验收定稿

> **职责边界**：每个 Theory 对应一个与物理 LLM Worker 解耦的持久工作区。Construction 保留既有单 Theory 受控文档编辑、条件 `sketch` 与逐条隔离检查流程，首版聚焦三项影响结果可信度的增量机制：**① 逐条证明的原生依赖回执（支撑 Helper 泛化实证与实际消费统计）**、**② 首次证明工作与 Spec 归属状态的原子推进（与 Management 迁移互斥）**、**③ 真实 Isabelle 双槽隔离与并发执行验证**。异步回执的前缀编辑放宽降为后续可选优化，首版沿用现有快照保护锁。

---

## 1. 工作区行为与状态流转合同

| 行为阶段 | 定稿设计合同 |
| --- | --- |
| **接手与目标选择** | Agent 接手时读取 owned Specs 简表、已接受证明、未完成草稿与最近一次检查反馈；初始计划不绑定证明顺序。单纯浏览声明或查询 Library **不冻结** Spec 归属。 |
| **编辑草稿与 `in_progress` 原子推进** | 固定 Spec 声明与 `owned_context` 来自 Initial Planning，禁止改写。Agent 可单条或批量修改 proof body（`edit_proof` / `edit_proofs`），或通过 `edit_theory` 新增本地 helper。**新增任何 helper 必填 `intended_consumers`（至少含 1 个本地固定 Spec ID）**；首次为某 `unstarted` Spec 写入 proof body、sketch、关联 helper 或提交检查时，在**同一笔编辑/提交事务**内将其推进为 `in_progress`（漏填、外部 ID 或 `ownership_revision` 过期均整笔拒绝）。 |
| **快照检查与编辑锁保护** | 提交检查时冻结 `DocumentSnapshot`，绑定目标、真实 proof body、作用域、已接受前缀与 `context_revision`，开放槽位以 `oops` 隔离。在途检查期间，对受保护条目（已 `GREEN` 前置证明与被检目标）、文档结构及 `imports` 的修改在**编辑入口同步拒绝**；对未选中且未受保护的开放槽位允许继续 `edit_proof` 修改草稿，检查返回后保留新草稿。 |
| **逐条接受与临界区租约复核** | 批量编辑一次落盘，但候选目标按源码顺序逐条隔离投影、逐条审计接受（单条失败不连坐独立目标）。后台检查线程在执行 `commit()` **实际追加接受记录的临界区内**，必须复核当前有效 `lease_epoch`、`ownership_revision` 与绑定基线状态（仅在 `wait_checks` 返回点检查过晚）。 |
| **条件 `sketch` 与跨 Theory 经验** | `sketch` 允许在受控沙箱中临时假设候选 helper 以检验分解闭合性，绝不产生 `Local GREEN`、成功经验或消费记录。从 Proof Library 检索到的跨 Theory 脚本须在本地上下文适配重证；直接引用外部 theorem 仅限已认证导出且已写入当前 `.thy` 实际 `imports` 的事实。 |
| **挂起（`yield`）与封存请求** | 整个 Theory 暂时停滞时向 Management 请求主动 `yield`：**必须先收割在途检查（或显式取消并确认任务已终止、已完成的逐条提交已入账）**，再保存草稿、障碍与 `library_cursor` 释放 Worker，新 Worker 无需接管旧控制器内存中的 `_async_snapshots`。本地目标全部完成后请求后台封存。 |

---

## 2. 三项核心增量机制与源码级落地红线

### 2.1 Helper 受控泛化与 `BatchWorker` v3 逐条依赖回执
- **两时机受控触发**（不建后台自动泛化 Agent）：
  1. **新建 helper 时消偶然具体性**：若推理仅依赖范围/结构条件（如 `i < n`）而非写死常量（如 `3`），尝试参数化陈述；若强依赖特定字长、位置或边界，直接保留具体形式。
  2. **检索到相似 helper 时按需合并参数**：可直接实例化则直接复用；差异集中在参数时尝试构造覆盖两者的陈述；泛化失败或代价偏高则回退具体证明。
- **两层证据分离（消除循环等待）**：
  - **第一层（`Local GREEN`）**：泛化 helper `H_gen` 自身通过真实原生检查后，立即提交进入本 Theory 可信前缀（赋予独立声明 ID、名称与回执，不覆盖或静默改写已 `GREEN` 的旧具体 helper `H`），供本地消费者合法引用，也可发布已检查脚本至经验层。
  - **第二层（真实消费认证）**：仅当至少一个消费者的已接受 `proof_revision` 在**原生依赖回执**中命中该版本 `H_gen` 时，才登记“泛化 helper 已有真实消费者”（无需为凑计数人为制造第二个消费者任务）。
- **底层回执升级（`audited-batch-worker-v3`）**：
  - 现有 `batch_checker.ML`（v2）在 `.audit.xml` 中未输出逐条依赖，且 `batch_audit.py` 严格锁死 XML 字段。需同步升级 **ML 导出、回执协议版本（v3）与 Python 校验器**：在 `Thm.consolidate thms` 后调用 `Thm_Deps.thm_deps theory thms`，按目标分别记录 `(canonical_name, fact_index)` 并映射至对应 helper revision。
  - **直接具名依赖口径**：Isabelle 内核 `Thm_Deps.thm_deps`（`Pure/thm_deps.ML:54`）会穿透未命名中间推导节点并在首个可识别具名定理处停止；因此若 `B -> K -> H`，`B` 的回执仅计直接依赖 `K`，不重复虚增 `B -> H` 调用边。
  - **历史兼容**：保留 v2 回执只读回放能力，其消费证据显式标为 `uncollected`；仅当 v3 审计完成且返回空依赖集时才记为 `audited_empty`。

### 2.2 Spec 迁出交接协议与双边安全边界（与 `regen/management/` 接口）
- **区分“了解目标”与“已开始构建”**：只读浏览 `Spec A` 或检索相关事实不改变 `unstarted` 状态；一旦产生首份 proof body、sketch、关联 helper 或检查提交，原子切换为 `in_progress` 并冻结归属。
- **双边在途检查排空（防快照误杀）**：`theory_document.py:147` 强制校验文档固定 `contract` 集合与运行期 `package['contracts']` 完全相等。为防止迁走未开始的 `A` 导致源 Theory 正在后台检查的 `B` 在提交时因快照 `contract` 集合失配被误杀，Management 执行迁移前必须确认迁出、迁入双方 **`pending_native_checks == 0`**（覆盖排队中、执行中及已返回待消费任务），并在双边锁内阻止新检查插队，原子更新双方运行期 `package['contracts']`、`draft.thy` 固定声明块与 `ownership_revision`（全仓冻结 Spec 清单保持原身份不变）。

### 2.3 多 Theory 原生隔离与真实双槽并行
- **隔离单元**：每个并发 Theory 必须建立独立可写 `heaps` 副本、独立工作目录、独立 `IsabelleChecker` 实例与独立 `BatchWorker` 容器（参考旧 `repository_execution.setup()` 的隔离准备并接入新分支）。
- **配置与适配层保护**：上层仅暴露 `max_llm_workers` 与 `native_slots`；适配层内部保证 `NativeResources(slots=N, resident_limit=max(N, 2))`、`CheckExecutor(workers >= max_llm_workers)`，并在启用共享主机锁时如实记录主机槽位配额（主机仅 1 槽时只能验收排队，不得伪报双槽并行通过）。
- **时间重叠实证**：父堆克隆耗时单独计量；通过绑定 `request_id` 与 `worker_id` 的槽位事件、请求起止与 `batch_checker.ML` 阶段进度日志，核实两个独立 Theory 的 Isabelle 原生证明执行区间真实重叠（`2 × 16 GB` 仅作 seL4 规模容量规划值，不硬编码为小型隔离测试门槛）。

---

## 3. 首轮验收测试矩阵定稿

### 3.1 单 Theory 语义与跨 Worker 验收（C1–C5）

| 用例编号 | 用例名称 | 验收通过条件 |
| --- | --- | --- |
| **C1** | **同批顺序可见性** | 源码中 `A` 在 `B` 前，`B` 引用 `A`，`C` 独立。首轮 `A` 失败时，`B` 不得借占位前提通过，`C` 仍可独立提交 `Local GREEN`。修好 `A` 后二次同批提交 `[A, B]`，`A` 先提交，`B` 在同一批内引用真实 `GREEN` 的 `A` 并通过。 |
| **C2** | **异步编辑与入口保护** | 检查 `A` 期间，编辑 `A`、已 `GREEN` 受保护条目、文档结构或 `imports` 在**编辑入口**即被同步拒绝，在途检查不受影响；对未选中且未受保护的开放槽位 `B` 允许用 `edit_proof` 修改草稿，`A` 完成后提交成功且 `B` 的新草稿保留。 |
| **C3** | **条件 `sketch` 隔离** | 临时假设 `H` 令 `A` 的草图闭合时，`A` 与 `H` 的 `Local GREEN` 计数均为 0，Proof Library 查不到成功经验或消费记录；真实证明 `H` 与 `A` 分别提交后，各自生成独立回执并登记证据。 |
| **C4** | **实际 helper 消费（正反例）** | 登记开发意图 `A -> H_gen`，最终 `A` 改走独立路线；消费者 `B1` 的已接受证明真实使用 `H_gen`，消费者 `B2` 在证明脚本中提及 `H_gen` 但由其他规则完成证明。报告保留开发意图 `A -> H_gen`，**实际消费仅计 `B1 -> H_gen`（不计 `B2`）**；同一回执重复读取或重放不累加计数；传递链 `B -> K -> H` 不虚增 `B -> H` 直接调用。 |
| **C5a** | **跨 Worker 主动 `yield`** | Worker 1 提交 `H`、留下 `A` 草稿并在排空/终止在途检查且入账已完成结果后主动 `yield`；Worker 2 从持久工作区恢复同一 Theory 继续编辑 `A`，已接受 `H`、回执与累计成本完整保留，无需依赖旧控制器内存态。 |
| **C5b** | **跨 Worker 异常接管** | 强制回收 Worker 1 租约（递增 `lease_epoch`）并由 Worker 2 接管后，Worker 1 迟到的草稿编辑与后台检查在 `commit()` 临界区的迟到提交均被硬拒绝；回收前已原子入账的 `GREEN` 保留，重复回执幂等不重计。 |

### 3.2 跨模块接口与多 Theory 原生并发验收

| 用例编号 | 配置 / 场景 | 验收通过条件 |
| --- | --- | --- |
| **M-Race** | **Spec 迁出与本地构建竞态** | ① 源 Theory 正在后台检查 `B` 时请求迁走未开始的 `A`：系统等待 `B` 按原 `package` 正常提交 `GREEN` 后再完成 `A` 迁出（`B` 回执绝不被误杀）；② 反向竞态：若 `A` 迁移先提交推进 `ownership_revision`，源侧旧请求为 `A` 新建关联 helper 的编辑被整笔拒绝；若源侧先写入 `A` 的关联 helper 将 `A` 推进为 `in_progress`，Management 拒绝迁出。 |
| **P-1Slot** | **2 LLM Workers + 1 Checker Slot** | Theory A 与 B 同时编辑并提交检查；A 占用槽位检查期间 B 进入 `waiting_check` 排队，A 释放后 B 自动启动；双方候选源码、诊断反馈与接受账本严格隔离。 |
| **P-2Slots** | **2 LLM Workers + 2 Checker Slots** | 真实 Isabelle 运行日志证实 A、B 的原生证明执行时间区间重叠；A、B 各自声明**同短名** helper `H`（A 成功、B 失败），确认仅 A 获得 `Local GREEN`、B 无法引用 A 未封存的事实，且最终独立构建可完整重现已接受结果。 |
