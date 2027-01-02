# ProofMason 实验设计与参考归档索引

2026-12-30 · 综合实验设计方案（由原 `RQ1.md` 扩展并更名）。本文档统一规划论文的四个研究问题（**RQ1–RQ4**），并汇总当前已完成的相关运行日志与参考数据，供正式实验对照与离线分析查阅。

## 实验总览

| RQ | 核心研究问题 | 实验形式 | 覆盖数据集 | 算力定位 |
| --- | --- | --- | --- | --- |
| **RQ1** | 仓库级证明生成中，多 Agent 协作在同时间与同成本下能带来多少收益？不同多 Agent 组织范式孰优？跨证明器通用性如何？ | 对外主对比（Single + 4 种多 Agent 范式 + Adaptive）+ 跨证明器泛化 | 4 个 Isabelle 仓 + Lean 4 / Coq / Megalodon 扩展仓 | 主力算力投入 |
| **RQ2** | ProofMason 提出的三个核心方法模块（动态协调、受控知识交互、`assist` 协同构造）各自贡献多少？ | 对内 Leave-One-Out 组件消融 + `pm_fork` 检查点配对 | `seL4 Refine`（+ 可选 `CRefine`） | 中等（3 轮主消融） |
| **RQ3** | 在形式化证明场景下，Proof Library、Task Board、Direct Messages、Shared Files 四类协同机制各自扮演什么角色？是互补还是替代？ | 2×2 通道受控对照 + L1–L4 / E0–E3 全量日志归因 | `seL4 Refine`（复用 RQ1 两头，仅新跑 3 轮） | 较低 |
| **RQ4** | ProofMason 的资源利用率、产出经济学与多 Agent 可扩展性如何？增量验证底座贡献多少？ | 时间轴资源剖析 + Agent/槽位缩放 + 离线确定性重放 | `seL4 Refine`（复用 N=1,8，补跑 N=2,4,6） | 较低 |

---

# RQ1　仓库级证明生成中，多 Agent 协作能带来多少收益？

本节将方法比较、预算敏感性、工具影响和跨证明器扩展统一归入 RQ1。组件消融与协同通道探讨见 RQ2、RQ3。

在程序、顶层规约及允许使用的背景知识固定时，**ProofMason 能否在相同时间和硬件下交付更多通过独立验收的证明？在相同模型成本下，这一优势是否保留？** 用 Single 衡量增加并行机会的收益，用不同多 Agent 方法比较组织方式，用 Adaptive 检验允许现场开发工具对结论的影响。方法间差异只能解释整套系统的表现，单独归因 Board 或引理复用需要消融。

## 1.1 比较方法与覆盖范围

| 组别 | 保留的能力与比较目的 | 覆盖 |
| --- | --- | --- |
| Codex Single-Fixed | 单个模型会话规划、记笔记、构造辅助引理，可异步占用全部检查槽。关闭子 Agent 和额外模型调用 | 四个核心集，长跑并取检查点 |
| Codex Multi-Fixed | 原版固定提示词，Codex 自主分工、共享文件和原生通信。通用多 Agent 基线 | 四个核心集 |
| AlphaProof Code-inspired | 规约已批准后自主证明。保留架构规划、团队分工、文件所有权、集中集成、独立验收。检验层级管理 | 四个核心集，待复现 |
| Agent Hunt-style | 保留任务锁、虚拟悬赏、动态子引理、竞领与结算。检验去中心化需求协作 | 四个核心集，待适配 |
| ProofMason | 运行冻结版规划、调度、Proof Library、Board（含 Artifact 与 `assist`）和直接消息。记录实际启用的组件 | 四个核心集 |
| Codex Multi-Adaptive | 从相同 Basic 副本启动，允许在隔离目录开发工具。开发、调试和失败均计费 | 补充，先跑 Refine、CRefine |
| AutoformBot | 持久依赖图、就绪队列、隔离工作区与集成。只运行固定目标的证明阶段 | 备选，不计入首轮 |

原系统、后端适配、机制复现须分别标注。开跑前归档源码版本、提示词、角色映射和与原文的偏差。AlphaProof Code 尚未确认可获取完整生成器。不得把扁平角色模拟标成原系统。若改变 Agent Hunt 奖励或锁规则，须记录差异。CoCo-Prover 的专业角色路由、Maestro 的任务级联合分解和 Stepwise 的单引理生成留在 Related Work。参见[本地综述](../../literature/repository-proof-generation-and-parallel-agents.md)、[AlphaProof Code](https://google-deepmind.github.io/code-verification/)、[Agent Hunt](https://arxiv.org/abs/2603.06737) 和 [AutoformBot](https://github.com/facebookresearch/autoform-bot)。

## 1.2 数据集与输入边界

| 数据集 | 证明器及任务 | 开跑前核验 |
| --- | --- | --- |
| seL4 Refine | Isabelle，抽象精化（287 目标） | 固定架构、父会话、目标 ID 和允许引用的事实 |
| seL4 CRefine | Isabelle，C 实现精化（309 目标） | 独立冻结父层，禁止带入其他组生成的证明 |
| CISC-Kernel | Isabelle，内核验证 | 核对版本、导入、上下文和无答案输入转换 |
| eChronos | Isabelle，实时系统验证 | 核对会话依赖、目标提取与全局重建 |
| Vero / VeriSoftBench（子仓） | **Lean 4**，固定规约多模块软件验证 | 扩展集（验证跨证明器通用性）。冻结代码、顶层规约与基础库版本；验证 `lake` 增量 `.olean` 检查与无 `sorry`/非法公理的独立冷构建 |
| CompCert / LemmaNet（子模块） | **Coq / Rocq**，强依赖软件验证子模块 | 扩展集（验证跨证明器通用性）。选取 50–150 条强依赖定理子模块，移除目标证明后验证 `coq-lsp`/`coqc` 增量检查与 `Print Assumptions` 冷构建终审 |
| Agent Hunt | **Megalodon**，代数拓扑。原文报告 230 个定义和 393 个顶层定理 | 扩展集。先取得原始起点、锁定版本并复核分母。比较原生 Agent Hunt、Codex Multi、ProofMason，单独报告 |

每个数据集按一次完整仓库任务运行。按数据集保存源提交、证明器镜像、目标清单、语义上下文、初始堆、允许的父事实和输入哈希。各组同一起点、独立工作区、无跨运行缓存或历史日志。移除目标证明，检查父会话和索引不含答案。允许新辅助引理，禁止改规约、引入未证明假设、访问原始答案或外部证明。通过映射表核验每个原始目标恰好对应一个冻结 ID。数学定理和软件规约分开统计。

## 1.3 预算与公平性

- 默认模型为 `gpt-6.3-astra`，推理强度 `medium`，所有角色相同。固定 Codex 版本、硬件配额、上下文恢复规则和每个数据集的检查器版本。Isabelle 共 4 槽，显式设置 `PM_NATIVE_SLOTS=4`，冷检查、Probe、Resident 共用。单 Agent 同样可用 4 槽。Megalodon 单独标定资源。
- 暂按上一轮示例取 T = 12 h，N = 8 个**并发模型会话总数**，包含主 Agent、管理与集成角色。冻结启动器的 `PM_MAX_AGENTS=8` 下发 7 个子线程。若采用 8 个子 Agent，需统一改成总数 9，并重新标记预算。实际活跃数、并发峰值和 agent-hours 从日志测量。
- 多 Agent 生成预算为 `CAMPAIGN_SECONDS=43200`。Single 设 `PM_MAX_AGENTS=1`，上限 T × N = 96 h（345600 秒），取 12、24、48、96 h 快照。完成全部目标，或累计模型成本已超过所有多 Agent 组最高终点成本且完成关键快照后，可提前结束。若 N 改为 9，延长上限改为 108 h。恢复时沿用累计消耗，不重置预算。
- 同时间比较采用 12 h 时已经生效的选集。长跑的 12 h 截面注明 Agent 已知长截止时间，必要时另跑独立 12 h Single 验证截止策略影响。系统初始化、方法内规划、工具开发与在线检查采用统一计时边界。独立冷验收另计，并报告端到端时间。
- 同成本比较汇总所有角色的实际模型用量，按冻结费率区分未缓存输入、缓存输入、输出，避免重复计入推理 Token。对每个多 Agent 终点，在 Single 轨迹取累计成本不超过该值的最后完整快照，报告实际差额。多组曲线只比较共同覆盖范围。另报等 Token 结果。未达到预算标为未覆盖，缺用量或费率时不声称等成本。T × N 仅为上限。
- 预先确定重复次数、运行顺序、硬件隔离和故障重跑规则。首轮单次结果作为探索证据。记录 OOM、超时、限额等待、恢复与失败运行，不按完成率挑选运行。

## 1.4 共享 Harness 架构分层（Checker-Agnostic vs. Checker-Specific）与方法边界

为确保多 Agent 协作方法可跨证明器迁移（Isabelle/HOL、Lean 4、Coq/Rocq、Megalodon），将共享 Harness 显式拆分为**证明器无关的通用层**与**轻量级证明器适配层**：

| 层 | 职责与统一要求 | 方法可决定 |
| --- | --- | --- |
| **可信环境（只读）** | 规约、证明器镜像、硬资源限制、时钟、日志和外部冷验收只读 | 无权改写或绕过 |
| **Checker-Agnostic Core** *(证明器无关通用层)* | 冻结规约清单与目标映射、版本绑定选集事务、异步队列与槽/内存准入、单命令超时与批次部分验收状态机、替换传递失效图、生成/终验分离计时与全量审计日志 | 通用协作协议与策略调用时机 |
| **Checker-Specific Adapter** *(证明器适配层 · 4 个标准原语)* | 针对具体证明器实现 4 个等价原语：① `extract_and_index`（声明切片与基础事实索引）；② `incremental_probe`（零信用快速试证，如 Isabelle 热前缀/Step Cache、Lean 4 REPL、Coq `coq-lsp`）；③ `check_closure`（依赖闭包检查，如 Resident / `.olean` / `.vo`）；④ `cold_build`（独立无模型全仓冷构建终审） | 选择何时调用、服务生命周期与缓存策略（周期构建默认关闭） |
| **方法层（Methods）** | 启动前冻结并公布每组实现、提示词、权限及入口 | 角色规划、Task Board、Proof Library、通信、`assist` 协同构造、工作区隔离与集成 |
| **Adaptive 例外** | 从同一副本开始，可信验证和资源闸门保持隔离 | 可开发包装器、索引、缓存、调度和新工具，保存改动及成本，不跨轮携带 |

Fixed 使用原版限制，允许笔记、候选证明、批次 JSON 和原生消息，禁止运行中编写自动化脚本、调度器或索引。若要允许自写协调脚本，另列变体。其他方法可在启动前挂载其冻结的管理实现。对齐底层能力并披露权限差异。Adaptive 与 Fixed 的差异包含自建管理工具权限，不能仅归因于某项底层优化。生成期统一禁用正式全局构建。若原方法需要在线集成检查，先核验批检查能否保留原语义，不能保留时披露偏差或单列实验。

## 1.5 验收与指标

所有方法默认在独立环境执行 `pm build --full`，先核对全部目标 ID，再验证构建回执与截止选集一致。部分重放仅用于覆盖率诊断。生成、输入准备及正式 Build 分开计时。SeKVM 的四组统一使用[同一个验收入口](../../regen/competitors/sekvm/README.md)，正式计时不包含先前版本额外执行的 check-batch。旧结果保留原标签。Hunt v2 按公开规约估价，使用本地提前完成奖金规则，单列为机制复现变体。

1. 在每个截止点留存不可变的目标选集、证明内容、依赖、替换失效记录和累计用量。按当时状态独立重建，禁止用后来完成的辅助引理回填。Probe 成功、未选择的回执及仅提交未完成的检查均不计分。
2. 主指标为独立验收通过的不同顶层 ID 数及其占冻结目标数的比例。另报全部目标无缺口且全仓构建通过的二值结果。辅助引理不进入分子或分母。验收失败时保留本地选集数作诊断，未独立确认的结果不能报为通过。
3. 每个数据集绘制验证目标数随生成时间和模型成本变化的曲线。记录达到同一覆盖率的时间、总成本、每成功目标成本、峰值内存和失败率。零成功时单位成本记为不可计算。
4. 记录实际 Agent 并发、槽持有时长、忙于检查的槽秒数、排队时间和重启次数。占槽率与有效利用率分别除以 4 × 生成秒数，避免把空闲常驻服务计作有效检查。
5. 分开记录需求发布、他人完成、自行解决、成果送达、确认、实际引用、跨文件依赖、重复证明与集成冲突。以生产者和消费者身份及验收依赖核实复用。消息发送不能证明使用。悬赏金额、引理数与模型 Token 分列。缺少可观察证据记为未知。

## 1.6 Basic Fixed v5 适配审计

**结论：保留现有 Basic 作为 Isabelle 固定工具基线。完整 RQ1 还需要独立实验编排、统计和数据适配。** 不修改现有发行包。

审计对象为本地分支 `harness-basic-fixed-v5` 的 `0ec74341ff1bd4bcbb4df677f8dad1be883d54e6`。发行目录为 `reports/pm-internal/harness-basic-fixed-0ec74341/`。以下源码路径相对该发行包的 `src/regen/v5/`，避免误读当前开发分支。

| 需求 | 结论 | 依据与剩余工作 |
| --- | --- | --- |
| 固定工具与资源 | 支持 | `INTERFACES.md` 列出 13 个生成命令及 2 个离线命令。显式服务控制、只读 resources、实际槽锁和内存准入已具备。无自动选槽或周期构建 |
| Single / Multi-Fixed | 配置支持 | `task/agent_harness_campaign.py` 的 cli_args、MODEL、EFFORT、BUDGET 和 `task/launch.sh` 支持上述参数。默认总数 3，须覆盖。检查实际启动日志和模型权限 |
| 长跑与等成本 | 部分支持 | 支持累计预算、恢复及终点验收。须验证多时间点快照、全角色用量去重、成本对齐和离线重放。服务 checkpoint 不能替代实验快照 |
| 层级、悬赏、ProofMason | 需外层适配 | 原版 `agents.max_depth=1`，无法原生递归派生团队。`basic/PROMPT.md` 和 `basic/CONTINUE.txt` 禁止自建自动化。须由冻结的外层管理器实现角色和共享状态，核对原语与总并发限制 |
| Codex Adaptive | 原版不支持 | 单独版本化启动和恢复提示词、可写副本、权限、差异审计。先测试无法改动可信层 |
| 四个 Isabelle 集 | 逐集验收 | `base.py` 只接收指定合约结构和 `Semantic_Base.Semantic_Root`。逐集验证转换、父堆、上下文、代表性依赖和冷构建，不能从 CLI 可用推断数据已就绪 |
| Agent Hunt 原生集 | 不支持 | Megalodon 需要独立后端与验收适配。保持同组内可用能力一致，单列结果 |

本次已核对 bundle 指向上述提交，发行包 bundle、zip、接口清单三项 SHA-256 校验通过，6 项 Basic 单元测试通过。复核命令从仓库根目录执行。

```bash
cd reports/pm-internal/harness-basic-fixed-0ec74341
sha256sum -c SHA256SUMS
git bundle list-heads harness-basic-fixed-v5.bundle
cd src
python3 -B -m unittest regen.v5.test_basic
```

正式开跑前先在各集完成小规模正反例、并发与恢复测试，确认错误证明、篡改规约和过期依赖无法通过。再检查预算截断、独立重放、日志完整性和各组权限清单，归档结果后启动全量实验。

## 1.7 X86/Lowering 单 Agent 低资源试验

机器 B 的运行目录为 `/data/zljj/regen-runs/codex-lowering-basic-single-20261231-001`。2026-12-31 15:12:06 UTC 启动，最长 12 小时。目标是在真实生成中检查任务可读性、依赖处理、候选检查、选入及重放。模型为 `gpt-6.3-astra` medium，关闭两种多 Agent 功能和网页搜索。实验独立于暂停的 CRefine。

| 项目 | 记录 |
|---|---|
| 数据集 | X86/Lowering `3bd1195c`，13 个模板模块，其中 12 个含目标，654 个唯一目标，268 个私有声明 |
| 版本 | Lean 4.37.0，冻结 Basic `a78a55f34d93`，4 个共享检查槽 |
| 配额 | Docker 1 CPU，CPU shares 起始为 32，15:14:08 UTC 调到 512（首个编译进程仅获约 2% 单核算力，见 log/cpu-adjustment），8 GiB 内存，单 Agent，宿主机高负载 |
| 前置验证 | 任务归档和模板哈希通过。此前完整参考证明通过 654 项检查和 13 模块内核重放，单独计作数据集验证 |
| 运行观察 | 首次登录 shell 重置 PATH，Resident 找不到 lean。Codex 自行设置 /lean/bin 并重启 Resident。保留首次失败的耗时与日志 |
| 结果口径 | 2026-12-31 18:07:37 UTC 手动暂停。用时 2h55m31s，296/654 已选入且通过 v1 空状态重检和部分构建。仅作验证性试验。v2-dev 严格重检发现警告，离线修正不计入成绩。见[问题记录](lowering-issues.md) |

用 log/binding、log/events.jsonl 和 home/.codex/sessions 核对版本、执行过程及用量。需核查实际截止时间、有无提前退出及直接修改状态的行为。该试验单列，只有对照组在可比负载和相同配额下运行时才用于多 Agent 收益估计。

## 1.8 X86/Lowering Single Codex · Basic v2-dev

本轮从空选集开始，机器 B 的独立运行目录为 `/data/zljj/regen-runs/codex-lowering-v2dev-single-20261231-001`。不载入 v1 候选、人工修正或模型会话。预检工作目录与生成目录分离。

| 项目 | 运行配置 |
|---|---|
| 时间 | 2026-12-31 18:31:33 UTC 启动，按 §1.3 采用 96 h 上限，最迟 2027-01-04 18:31:33 UTC。全部完成可提前退出 |
| 方法 | Codex CLI 0.177.3，gpt-6.3-astra medium，单会话，关闭两套多 Agent 功能和网页搜索 |
| 任务 | Lean 4.37.0，654 项。v2-dev 独立只读副本，dev.sha256 文件指纹前缀 7ad4da08a146。严格警告策略和可恢复批检查见[问题记录](lowering-issues.md) |
| 资源 | 1 CPU，固定 CPU shares 512，8 GiB，4 个共享检查槽。机器 B 启动时负载约 73，性能结论需控制宿主机竞争 |
| 取证 | log/progress.jsonl 约每 5 秒采样，选集变化才写记录。log/snapshots 在 12、24、48、96 h 到达时保留选集。退出时保留 final 快照。log/binding 记录运行脚本、任务及清单哈希 |
| 验收 | 按 log/selection.json 在独立空状态容器重检并核对导出，见 log/audit。只有全 654 项才进行完整内核重放。提前退出以实际覆盖范围报告，不能把 96 h 上限视为已执行时间 |

---

# RQ2　ProofMason 核心方法模块的消融实验

**核心问题**：ProofMason 提出的三个核心方法模块——动态协作编排、受控作用域知识交互、`assist` 子义务协同构造——各自对最终通过率、收敛速度与模型成本贡献了多少？

在代表性数据集（首选 `seL4 Refine`，预算允许增加 `seL4 CRefine`）上，保持与 RQ1 相同的共享 Basic 验证器、模型、推理强度、`PM_NATIVE_SLOTS=4`、Agent 上限与生成预算，以 **Full ProofMason（复用 RQ1 锚点）** 为对照，执行标准 Leave-One-Out 消融：

| 消融组 | 移除或退化的模块 | 对应方法模块 | 重点观测指标 |
| --- | --- | --- | --- |
| **Full ProofMason** *(复用 RQ1)* | 无（完整方法） | 全模块锚点 | 全仓通过数、困难组通过数、到达同覆盖率耗时、总成本 |
| **w/o Dynamic Coordination** | 仅保留初始静态语义划分，关闭运行期 `need` 优先级重排、动态 `assign`/`join`/`retire` | 动态任务编排 | 跨组依赖等待时长、重复证明数、各 Agent 负载均衡度 |
| **w/o Scoped Knowledge Exchange** | 关闭统一 Proof Library 的按需声明级读取（`show --declaration`/`--aux-lines`）与跨 Agent 共享 `Negative Fact Cache`（可设子变体：完全关闭 Proof Library） | 受控知识交互 | 跨角色辅助复用率、实时 `Undefined fact` Probe 排队时长、单线程 p95 input tokens、单位成本 |
| **w/o Collaborative Construction (`assist`)** | 关闭 `assist` 子义务委托协议与版本化草稿（`share`/`draft`），强制每个目标由唯一 Owner 独立完成（保留 L1–L3） | L4 协同构造 | **历史困难组（`both` 10 题 & `high_probe` 29 题）通过数与中位攻坚时长**、Owner 阻塞/其他 Agent 空转占比 |
| **w/o Clean Context Isolation** *(轻量补充)* | 允许子线程继承父历史而非 `fork_turns="none"` | 上下文隔离 | 单线程 p50/p95 input tokens、Prompt Cache 命中率、长程产出衰减 |

**细粒度低成本补充**：对于单一运行期开关（如 `PM_NEGATIVE_FACT_CACHE=0/1` 或按需声明读取 vs 整份 Theory 读取），可利用 `internal/pm_fork pair` 从中期检查点分叉开展 1–2 小时配对 A/B 试验，控制随机方差并节省预算。

---

# RQ3　形式化证明中多 Agent 协同机制的深度探讨

**核心问题**：在仓库级证明生成场景下，**Proof Library、Shared Task Board、Direct Messages、Shared Files** 这四类协同原语各自扮演什么角色？结构化机制与非结构化通道之间是**互补关系**还是**替代关系**？

本节延续 [COLLABORATION-EVIDENCE.md](COLLABORATION-EVIDENCE.md) 的 2×2 对照思路，将**受控通道实验**与**多通道行为归因**结合。

## 3.1 四类协同通道的受控对照（`seL4 Refine`）

所有实验组使用**完全相同的正式提交、依赖检查与验证接口**，差异仅限于允许 Agent 使用哪些跨 Agent 协作与知识交接通道。C1 与 C5 直接复用 RQ1，实际仅需新跑 **C2、C3、C4 三轮**：

| 实验组 | Task Board | Proof Library | Direct Messages | Shared Files（自由互读） | 检验目标 |
| --- | :---: | :---: | :---: | :---: | --- |
| **C1: Full Hybrid** *(复用 RQ1 ProofMason)* | ✅ | ✅ | ✅ | ✅ | 四通道全开基准 |
| **C2: Structured-Only** | ✅ | ✅ | ❌ | ❌ | **纯结构化上限**：仅靠 Board + Proof Library（含正式 `draft`/`assist` 接口），能否覆盖全部协作需求？在困难定理上损失多少？ |
| **C3: No Direct Messages** | ✅ | ✅ | ❌ | ✅ | **分离 Direct Messages 的边际作用**：关闭点对点原生消息后，实时协调延迟、死锁率与 L4 协同受损几何？ |
| **C4: No Shared Files** | ✅ | ✅ | ✅ | ❌ | **分离 Shared Files 的边际作用**：禁止自由互读工作区文件后，中间片段交接是否被 `draft`/`note`/消息替代？ |
| **C5: Informal-Only** *(复用 RQ1 Codex Multi-Fixed)* | ❌ | ❌ | ✅ | ✅ | **纯非结构化基线**：缺少 Board 与 Proof Library 时，仅靠消息和共享文件会暴露哪些瓶颈？ |

## 3.2 通道机理、替代效应与 L1–L4 行为归因

基于 Part A（C1–C5）与 RQ1 全量归档（`timeline.jsonl`、`schema2.json`、`evidence/*.jsonl`），通过 `regen.v5.analysis` 自动产出四项定量分析：

1. **2×2 边际作用与交互作用**：量化 Direct Messages 与 Shared Files 各自对结构化系统的边际增益（总通过数、困难组通过数、首次通过时间、重复证明数、模型成本）以及二者同时存在时的交互作用。
2. **渠道替代效应（Channel Substitution）监测**：核查关闭某通道后，Agent 是否利用剩余通道绕路（例如关闭 Shared Files 后，消息正文或 `note`/`draft` 中的代码传输量是否激增；关闭 Direct Messages 后，`board_note` 与 `board_need` 频次是否暴涨），区分**无损替代**与**高噪声/高成本替代**。
3. **四通道 × 协作层次（L1–L4）的功能图谱**：结合 `channel_combinations` 与正交证据漏斗（E0 请求/自报 → E1 暴露/交接 → E2 决策声明 → E3 验收选集版本绑定导入或完整文本留存），刻画普通目标与困难目标（`both` / `deadline_tail` / `high_probe`）在 L1–L4 与四通道上的分工规律。
4. **跨多 Agent 范式失效解剖与 Case Study**：横向对比 RQ1 四种范式（Codex Multi-Fixed、AlphaProof Code-inspired、Agent Hunt-style、ProofMason）的重复证明、上下文膨胀与阻塞模式，并选取 1–2 个典型困难目标（如 `c0080`、`c0061`）还原 L1→L2→L3→L4 完整协作时间轴。

---

# RQ4　资源利用率、产出经济学与可扩展性分析

**核心问题**：ProofMason 在长程仓库证明中的计算与验证资源利用率如何？随着 Agent 数量与验证槽位变化，系统是否会出现协同退化（Ringelmann 效应）？增量验证底座如何支撑并发扩展？

## 4.1 时间轴资源利用率与产出经济学（基于完整运行日志）

利用 `campaign_profile.py` 按半小时窗口统计：
- **两阶段瓶颈迁移分析**：刻画前期高速吞吐期（Checker 槽位排队受限）向后期深水攻坚期（推理与 L4 协同受限）的动态切换，对比各窗口净通过数、模型响应数、Probe 执行/排队时长、正式检查次数与 Step Cache 跳过命令数。
- **Token 经济学与上下文稳定性**：统计总输入、Prompt Cache 命中率、实际 uncached input 与 output tokens、平均每通过 1 个顶层定理的有效 Token 成本，以及各 Agent 线程的负载均衡度与 p50/p95 上下文长度。
- **验证槽位有效利用率与内存画像**：区分“占槽时长（含空闲常驻）”与“有效检查计算槽·秒”，统计依赖重载耗时占比、峰值内存与 OOM 次数。

## 4.2 Agent 规模与验证槽位缩放（`seL4 Refine`）

- **Agent 数量缩放**：固定 `PM_NATIVE_SLOTS=4`，比较并发模型会话数 `N ∈ {1, 2, 4, 6, 8}`（`N=1, 8` 复用 RQ1，仅补跑 `N=2, 4, 6`），绘制墙钟加速比、单位美元/Token 产出效率、Probe 排队占比与单线程 p95 上下文曲线，检验协同收益拐点。
- **验证槽位敏感性（可选）**：固定 `N=6` 或 `8`，对比 `PM_NATIVE_SLOTS ∈ {2, 4, 8}`，定位从生成受限向验证器受限转换的临界点。

## 4.3 增量验证底座的离线确定性开销分解

不额外消耗模型预算，使用仓库内离线工具复算底座贡献：
- **命令级 Step Cache**：使用 `regen/v5/step_benchmark.py` 在真实连续 Probe 序列上做开/关配对回放，报告耗时加速、跳过命令占比与峰值内存。
- **Resident 复用与依赖重载**：使用 `regen.v5.replay_context` 与运行日志对比常驻复用 vs 冷加载的上游重载次数与耗时占比。
- **生成期与独立冷终验解耦 & 部分验收**：对比关闭周期全仓构建 + 独立终验冷构建与历史开启周期构建的墙钟/槽位开销，并统计 `--partial` 批次部分验收挽救的独立通过目标数。

---

# 附录　已完成实验与参考归档日志索引

> **证据边界声明**：以下归档来自 ProofMason v5 迭代开发期与共享 v5 工具探索轮，部分运行的 Agent 上限（3 或 6）、Isabelle 槽位（4 或 5）、预算（2h / 8h / 12h）或是否开启周期构建与正式 RQ1（`N=8, T=12h, 4 槽 Basic Fixed`）口径不同。**它们作为方法验证、基线参考、RQ3/RQ4 预分析与离线回放输入纳入本文档，不直接混入正式 RQ1 主对比表。**

## A.1 已完成的关键归档运行总表（`seL4 Refine`, 287 目标, `gpt-6.3-astra medium`）

| 归档路径（相对仓库根目录） | 角色 / 配置 | 预算与实际耗时 | 选集 / 冷构建 | 观测用量（Uncached In / Out / Total） | 关键观察与参考用途 |
| --- | --- | --- | --- | --- | --- |
| [`reports/proofmason-refine-cost-a6-auto-8h-20261229-001`](../../reports/proofmason-refine-cost-a6-auto-8h-20261229-001/log/result.json) | **ProofMason v5 最新完整版**（6 线程, 4 槽, 生成/终验解耦, 负缓存开, Step Cache 开） | 8h 预算；生成 **17,142s (4h46m)** + 冷终验 **3,331s (55.5m)**；端到端 20,480s | **287/287** 选集；**287/287** 冷构建通过（0 OOM, 峰值 28.0 GiB） | 8.03M / 2.22M / 1.399B（缓存命中 **99.43%**） | **当前最强参考锚点**。单次调用全通；33/35 `assist` 整合；困难组 `both` 10/10 通过且 7/10 为 L4（普通组仅 2/277）；106/106 跨角色辅助复用严格可追溯；501 次负缓存命中；Step Cache 跳过 53,014/189,229 命令 |
| [`reports/codex-refine-shared-v5-a6-c5-8h-20261229-001`](../../reports/codex-refine-shared-v5-a6-c5-8h-20261229-001/log/result.json) | **Codex（共享 v5 工具）**（6 线程, **5 槽**, 自选策略, 关闭 advise） | 8h 预算；生成 **17,780s (4h56m)** + 冷终验 **3,540s (59.0m)** | **287/287** 选集；**287/287** 冷构建通过 | 8.52M / 2.23M / 1.552B | **共享 v5 工具行为参照**（详见 [shared-harness/README.md](shared-harness/README.md)）。即使多 1 个检查槽（5 vs 4），生成仍多花 10.6 分钟、多消耗 153M 总 Token；`assist` 仅整合 5/16；困难组 `joint_text` 3/10；严格查库关联仅 5/60 目标 |
| [`reports/proofmason-refine-reuse-a6-auto-8h-20261226-001`](../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/result.json) | ProofMason v5 历史完整基线（6 线程, 4 槽, 含周期构建） | 8h 预算；耗时 **24,784s (6h53m)** | **287/287** 选集；**287/287** 构建 | 8.29M / 2.23M / 1.622B | 用于对比“关闭生成期周期构建 + 负缓存 + 优化路由”前后的 2.1 小时生成加速；同时是 [collaboration-analysis/README.md](collaboration-analysis/README.md) 与 S-01（36/44 跨目标独立库复用）的审计基线 |
| [`reports/proofmason-refine-adaptive-a6-auto-8h-20261225-warm-002`](../../reports/proofmason-refine-adaptive-a6-auto-8h-20261225-warm-002/log/result.json) | ProofMason v5 历史完整基线（6 线程, 4 槽） | 8h 预算；耗时 **25,750s (7h09m)** | **287/287** 选集；**287/287** 构建 | 10.31M / 2.55M / 1.866B | 四种协作机制历史复核基线（见 [COLLABORATION-EVIDENCE.md](COLLABORATION-EVIDENCE.md) 与 [collaboration-warm-002.json](collaboration-warm-002.json)） |
| [`reports/proofmason-refine-collab-a6-auto-8h-20261228-001`](../../reports/proofmason-refine-collab-a6-auto-8h-20261228-001/log/result.json) | ProofMason v5 协作日志轮（6 线程, 4 槽） | 8h 预算；耗时 **27,334s (7h36m)** | **287/287** 选集；**287/287** 构建 | 9.97M / 2.73M / 1.813B | 完整 287 题协作轨迹与事件记录参考 |
| [`reports/proofmason-refine-knowledge-a6-auto-8h-20261228-001`](../../reports/proofmason-refine-knowledge-a6-auto-8h-20261228-001/log/result.json) | ProofMason v5 知识预测/重排短测暂停点（6 线程, 4 槽, KDP/重排开） | 7,811s 暂停 | 144/287 选集（暂停点） | 3.74M / 1.03M / 708.9M | 支撑移除在线 KDP/同分重排的实证依据（[short-20261228/README.md](short-20261228/README.md)），也是 `internal/pm_fork` 检查点配对试验基准 |
| [`reports/proofmason-refine-v5-w3-c4-8h-20261224-001`](../../reports/proofmason-refine-v5-w3-c4-8h-20261224-001/log/result.json) | ProofMason v5（**3 线程**, 4 槽） | 8h 预算耗尽（28,800s） | 267/287 选集；265/287 构建 | 7.37M / 1.75M / 1.281B | **RQ4 缩放预参考（N=3 vs N=6）**：同 8h 4 槽下 3 线程未全通（267/287），6 线程 4h46m 全通 |
| [`reports/proofmason-resume-12h-20261220-001`](../../reports/proofmason-resume-12h-20261220-001/log/result.json) | ProofMason v5（**3 线程**, 4 槽, 12h 续跑） | 12h 预算内完成 | **287/287** 选集；**287/287** 构建 | — / 1.77M / 1.231B | 3 线程 12h 全通参考 |
| [`reports/paired-v5-20261220-001`](../../reports/paired-v5-20261220-001/) | 早期同计划配对 2h（3 线程, 4 槽）：`codex` vs `proofmason` | 2h 预算耗尽 | Codex **203/287** vs ProofMason **231/287** | 见各自 `log/result.json` | 早期同规划同槽位 2h 配对（ProofMason 领先 +28 目标） |
| [`reports/codex-sameplan-resume-12h-20261220-001`](../../reports/codex-sameplan-resume-12h-20261220-001/log/status.json) | 早期 Codex 同计划续跑（3 线程, 4 槽, 12h） | 运行中快照（剩余 18,220s） | 271/287 选集（快照） | 4.74M / 1.22M / 699.8M | 3 线程 Codex 长跑中途参考 |
| `serverb:/data/zljj/regen-runs/codex-crefine-astra63-medium-s10-c4-12h-20261227-001` | **机器 B 固定 Harness Codex CRefine**（**11 线程**, 4 槽, 309 目标, 无 Resident/Step Cache） | 12h 预算；耗时 **35,132s (9h45m)** | **309/309** 选集；**309/309** 构建 | **18.85M / 4.89M / 3.076B**（23,016 次响应, 20.7% ≥200k） | **朴素多 Agent 痛点核心实证**：Probe 排队 **65.66 agent-hours**（占总 107.3 agent-hours 的 **61.2%**，p50=22.0s，max=544.8s）；233 次冷检查占槽 **16.72 槽·小时**（max=75min）；63 份共享草稿仅被读 1 次（98.4% 闲置）；11 线程 9.76h 仅查库 182 次；发出 307 次 `board_need` |

## A.2 共享 v5 工具下 Codex 与 ProofMason 关键行为参考（`20261229-001` 对照）

摘自 [docs/pm-v5/shared-harness/README.md](shared-harness/README.md) 与 [`proofmason-refine-cost-a6-auto-8h-20261229-001/analysis/schema2.json`](../../reports/proofmason-refine-cost-a6-auto-8h-20261229-001/analysis/schema2.json)（注意槽位为 5 vs 4，仅作行为特征参考）：

| 维度 | Codex（共享 v5, 5 槽） | ProofMason（v5 最新, 4 槽） |
| --- | ---: | ---: |
| 生成时间 / 冷构建终验时间 | 17,780s / 3,540s | **17,142s / 3,331s** |
| 最终验收通过（选集 / 冷构建） | 287 / 287 | **287 / 287** |
| Uncached Input / Output / Total Tokens | 8.52M / 2.23M / 1.552B | **8.03M / 2.22M / 1.399B** |
| `find` 检索次数（其中词项查询 `query_first`） | 1,967（242） | **5,125（2,429）** |
| `show` 读取 Provider 次数 | 712 | **1,860** |
| 跨角色辅助引理边 / 严格查库可追溯边 | 100 / 7 | **246 / 233** |
| 点名辅助引理的目标 / 严格查库可追溯目标 | 60 / 5 | **106 / 106 (100%)** |
| `assist` 发起 / 完成 / 整合 | 16 / 15 / 5 | **35 / 33 / 33 (94.3%)** |
| 核心困难组 `both`（10 题）联合文本保留 `joint_text` | 3 / 10 | **7 / 10**（其余 277 题仅 2/277） |

## A.3 `20261229-001` 资源利用率与两阶段瓶颈实测参考（RQ4 预验证）

摘自 [`proofmason-refine-cost-a6-auto-8h-20261229-001/analysis/campaign_profile.json`](../../reports/proofmason-refine-cost-a6-auto-8h-20261229-001/analysis/campaign_profile.json)：

- **前期高速吞吐期（0–2h，Checker-Bound）**：累计通过 **232/287（80.8%）**，每半小时净通过 119 → 60 → 27 → 26；Probe 半小时累计排队高达 **2,088s–3,023s**（超过执行时间 1,078s–1,978s），正式检查 40–115 次/半小时。
- **后期深水攻坚期（2h–4h46m，Reasoning & L4-Bound）**：攻克最后 **55/287（19.2%）**，每半小时稳定通过 5–9 题；Probe 排队骤降 70%（最低 863s/半小时），6 线程仍维持 1,092–1,255 次响应/半小时无空转，Step Cache 跳过命令升至 6,102–9,544 条/半小时。
- **底座与经济学指标**：4 槽纯计算利用 20,959 / 68,568 槽·秒（30.6%），正式检查中上游依赖重载仅占 **6.8%**（411s vs 目标检查 5,652s）；Step Cache 跳过 53,014/189,229（28.0%）命令，命中 p50 从 1.34s 降至 0.38s（**3.5×**）；平均每通过 1 个顶层定理仅消耗约 **28.0K uncached input + 7.7K output tokens**。

## A.4 相关专题分析文档索引

- 共享工具行为对照：[docs/pm-v5/shared-harness/README.md](shared-harness/README.md)
- 四通道协作观测协议与 2×2 构思：[docs/pm-v5/COLLABORATION-EVIDENCE.md](COLLABORATION-EVIDENCE.md)
- L1–L4 与 E0–E3 归因方法：[docs/pm-v5/collaboration-analysis/README.md](collaboration-analysis/README.md)
- 短测复核与 KDP/重排移除依据：[docs/pm-v5/short-20261228/README.md](short-20261228/README.md)
- Theory 规划与共享验证器隔离：[docs/pm-v5/THEORY-PLANNING.md](THEORY-PLANNING.md)
- 命令级 Step Cache 配对回放：[docs/pm-v5/STEP-CACHE-20261226.md](STEP-CACHE-20261226.md)
- 资源与容量离线回放：[docs/pm-v5/CAPACITY-REPLAY-20261225.md](CAPACITY-REPLAY-20261225.md)
- `internal/pm_fork` 检查点配对试验：[internal/pm_fork/README.md](../../internal/pm_fork/README.md)
