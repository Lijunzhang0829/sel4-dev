# ProofMason 参考文献库

更新于 2026-12-21。本目录从 `shared-proof-workspace` 分支的工作树（`.worktrees/semantic-base-repository-planning/literature/`，原为未跟踪文件）迁移到 `proofmason-v5`，并按当前稿件重新整理。稿件入口为 [paper/main.tex](../paper/main.tex)，书目维护源为 [paper/references.bib](../paper/references.bib)。

## 分类原则

文献按在论文中的作用分为六类：

1. **基础设施**：seL4、Isabelle、Lean 以及证明检查运行时。用于背景、方法和 RQ4，不进入 Related Work 主体。
2. **数据集来源**：只在 §4.1 和表 1 引用，Related Work 不介绍。
3. **Related Work 主体**：按生成粒度分为三层——单个证明生成、多个证明或跨文件生成、仓库级生成。每层内部按具体做法合并。
4. **多 Agent 仓库协作（代码生成领域）**：用于说明组织、并行和集成的设计依据，Related Work 中最多一段带过。
5. **验收与形式化可信度**：支撑 §2 的冻结输入、语义保持和独立冷构建要求。
6. **未引用或待删除**：保留条目以便追溯，正式书目中建议删除。

“当前引用位置”列给出现稿中的引用位置；“待引用”表示已核实、尚未写入 `references.bib`。

## 一、基础设施

| 文献 | 发表 | 要点 | 当前引用位置 | 本地 PDF |
| --- | --- | --- | --- | --- |
| seL4: Formal Verification of an OS Kernel (`sel42009`) | SOSP 2009 | seL4 的功能正确性证明与分层精化。 | [引言](../paper/sections/introduction.tex#L7)、[评估](../paper/sections/evaluation.tex#L18) | [sel4.pdf](./sel4.pdf) |
| Bridging the Gap: Automatic Verified Abstraction of C (`autocorres2012`) | ITP 2012 | C 到 HOL 的自动验证抽象。 | [引言](../paper/sections/introduction.tex#L13) | [PDF](./autocorres2012.pdf) |
| The Isabelle/Isar Reference Manual (`isabelleisar`) | 手册 | theory、context 与 locale。 | [背景](../paper/sections/problem.tex#L28) | [PDF](./isabelleisar.pdf) |
| The Isabelle System Manual (`isabellesystem`) | 手册 | session、ROOT 与构建管理。 | [背景](../paper/sections/problem.tex#L28) | [PDF](./isabellesystem.pdf) |
| The Lean 4 Theorem Prover and Programming Language | CADE 2021 | Lean 4 的基础引用。仅在 Related Work 提到 Lean 系统时引用一次。 | 待引用（是否保留待定） | [PDF](./lean4_cade2021.pdf) |
| Distributed Parallel Build for the Isabelle Archive of Formal Proofs（Huch & Wenzel） | ITP 2024，[DOI](https://doi.org/10.4230/LIPIcs.ITP.2024.22) | Isabelle/Scala + SSH + PostgreSQL 的分布式 session 构建；Poly/ML heap 只能分叉不能合并，导致 theory 重复处理（AFP 浪费系数约 1.75）；单 session 多线程在 8–16 线程饱和；基准 session 缩放加 Amdahl 插值预测耗时；按 MRCPSP 建模，关键路径优先的启发式调度。AFP 在 35 分 40 秒内完成。 | 待引用：§3.3 检查运行时、RQ4 | [PDF](./isabelle-distributed-build_itp2024.pdf) |
| Isabelle Pool Server（Ren & Li） | arXiv [2611.24788](https://arxiv.org/abs/2611.24788)，2026-11 | 预热的 headless Isabelle 会话池、租约、checkpoint 与内存感知准入，面向 RL 和多 Agent 证明；报告 1 与 8 worker 的检查吞吐。 | 待引用：§3.3、RQ4 | [PDF](./isabelle-pool-server_2611.24788.pdf) |

与 ProofMason 的关系：前两篇 Isabelle 运行时工作分别针对批量 session 构建和通用热会话池；ProofMason 的检查粒度是 theory 内部不断变化的候选证明，需要按依赖闭包路由、前缀缓存、传递失效重验和冷构建终审。

## 二、数据集来源（只在 §4.1 引用）

| 文献 | 用途 | 当前引用位置 | 本地 PDF |
| --- | --- | --- | --- |
| `sel42009` | seL4 Refine 的规约来源 | [评估](../paper/sections/evaluation.tex#L20) | [sel4.pdf](./sel4.pdf) |
| Specifying a Realistic File System (`bilbyfs2015`) | BilbyFs 规约来源 | [评估](../paper/sections/evaluation.tex#L22) | [PDF](./bilbyfs2015.pdf) |
| C Algorithms (`calgorithms`) | Binomial heap 的 C 源码 | [评估](../paper/sections/evaluation.tex#L21) | 源码仓库，[revision 23d4537](https://github.com/fragglet/c-algorithms/tree/23d453792ed89a28ed7d2c8d4311a4d9f7822edd) |
| Vero (`vero2026`) | Intervaltree 的 56 条规约来源；同时出现在仓库级生成一层 | [评估](../paper/sections/evaluation.tex#L23) | [PDF](./vero2026.pdf) |

## 三、Related Work 主体

### 3.1 单个证明生成（给定上下文，一个证明义务）

| 做法 | 文献 | 要点 | 当前引用位置 | 本地 PDF |
| --- | --- | --- | --- | --- |
| 整体证明生成与修复 | Baldur (`baldur2023`)，ESEC/FSE 2023 | 在给定 theory 上下文中生成整段 Isabelle 证明，并根据诊断修复。 | [引言](../paper/sections/introduction.tex#L9)、[背景](../paper/sections/problem.tex#L14) | [PDF](./baldur2023.pdf) |
| 证明搜索与神经符号结合 | Stepwise (`he2026`)，OSDI 2026 | 神经证明步生成结合 Isabelle 符号搜索。 | [Related Work](../paper/sections/related-work.tex#L30) | [PDF](./he2026.pdf) |
| | FVEL (`fvel2024`) | 抽取 C 验证义务和 seL4 引理用于交互证明。 | [Related Work](../paper/sections/related-work.tex#L29) | [PDF](./fvel2024.pdf) |
| | PROMISE (`promise2026`) | 检索证明状态转移轨迹和相关引理来引导生成。 | [Related Work](../paper/sections/related-work.tex#L32) | [PDF](./promise2026.pdf) |
| 分解与中间引理 | POETRY (`poetry2024`)、Quarry (`quarry2026`) | 条件检查分解后递归证明中间猜想；ProofMason 的 sketch 检查直接借鉴二者。 | [引言](../paper/sections/introduction.tex#L9)、[方法](../paper/sections/method/construction.tex#L34) | [POETRY](./poetry2024.pdf) · [Quarry](./quarry2026.pdf) |
| | LemmaNet，ASE 2026，arXiv [2603.22114](https://arxiv.org/abs/2603.22114) | 在 Rocq + Frama-C/WP 上，离线分析源码得到语义层 VC，在线证明搜索中提出和适配辅助引理；评估包括 Linux 内核与 Contiki 模块。辅助引理只服务当前 VC。 | 待引用 | [PDF](./lemmanet_2603.22114.pdf) |
| 函数级程序验证与修复 | AutoVerus (`autoverus2025`)，OOPSLA 2025 | Rust/Verus 函数的生成、精化和错误引导修复。 | [Related Work](../paper/sections/related-work.tex#L41) | [PDF](./autoverus2025.pdf) |
| | VeruSteer，arXiv [2610.29755](https://arxiv.org/abs/2610.29755)，2026-10 | 多处 Verus 验证错误时学习先修哪一处。 | 待引用 | [PDF](./verusteer_2610.29755.pdf) |

### 3.2 多个证明或跨文件生成（多个目标，组织结构给定或部分给定）

| 做法 | 文献 | 要点 | 当前引用位置 | 本地 PDF |
| --- | --- | --- | --- | --- |
| 在给定 theory 内补全多条引理 | IsabeLLM (`isabellm2026`) | 补全给定 theory 和 session 中的引理证明，允许插入引理与定义。 | [引言](../paper/sections/introduction.tex#L9)、[Related Work](../paper/sections/related-work.tex#L16) | [PDF](./isabellm2026.pdf) |
| 检索仓库上下文和依赖 | RAG-Verus (`ragverus2025`) | 检索仓库依赖和证明示例，配套 RVBench。 | [Related Work](../paper/sections/related-work.tex#L42) | [PDF](./ragverus2025.pdf) |
| | VeruSAGE-Bench (`verusage2025`) | 比较有无预先提供辅助引理声明时的证明生成。 | [Related Work](../paper/sections/related-work.tex#L44) | [PDF](./verusage2025.pdf) |
| | VeriSoftBench，arXiv [2602.18307](https://arxiv.org/abs/2602.18307) | 500 个保留跨文件依赖的 Lean 软件验证义务；面向 Mathlib 调优的证明器迁移效果差，多跳传递依赖下成功率显著下降。适合作为引言动机证据。 | 待引用 | [PDF](./verisoftbench_2602.18307.pdf) |
| 多目标共享引理、控制成本 | CoCo-Prover (`cocoprover2026`) | 两级证明图跟踪共享引理，按成本顺序路由目标组。 | [Related Work](../paper/sections/related-work.tex#L65) | [PDF](./cocoprover_2610.09681.pdf) |
| | Maestro (`maestro2026`) | 共享 proof plan，多 worker 并行证明 helper，依据诊断重规划。 | [Related Work](../paper/sections/related-work.tex#L68) | [PDF](./maestro_2610.25920.pdf) |
| 跨任务建库或整理已有库 | VeriBase (`veribase2026`) | 从已完成任务泛化代码和定理，合并为可复用库。 | [Related Work](../paper/sections/related-work.tex#L55) | [PDF](./veribase_2611.01743.pdf) |
| | OPAL，arXiv [2611.40707](https://arxiv.org/abs/2611.40707) | 18 个 Lean 项目、162 个实例的库级证明优化；终点定理由 blueprint 固定，用可执行的语义保持契约防止 reward hacking。 | 待引用（也可放验收类） | [PDF](./opal_2611.40707.pdf) |
| 代码与证明联合生成 | P³ (`p32026`)、IDS (`ids2026`) | 联合规划实现和证明；根据验证反馈迭代修订实现与证明。 | [Related Work](../paper/sections/related-work.tex#L48) | [P³](./p32026.pdf) · [IDS](./ids_2605.23109.pdf) |

### 3.3 仓库级生成（模块组织、依赖和证明由生成器产出）

| 做法 | 文献 | 要点 | 当前引用位置 | 本地 PDF |
| --- | --- | --- | --- | --- |
| 软件仓库验证 | Vero (`vero2026`) | 多模块 Lean 仓库的代码与证明生成基准，分析 agent 构建的共享证明库。 | [评估](../paper/sections/evaluation.tex#L7) | [PDF](./vero2026.pdf) |
| | AlphaProof Code（Chaudhuri et al., Google DeepMind） | 技术报告 2026-11-10；arXiv [2612.26424](https://arxiv.org/abs/2612.26424)（2026-12-16，题为 *Formally Verifying Signal's Security at the Machine-Code Level*）。Architect、Orchestrator、Team Lead、40–80 个 worker、Integrator（唯一提交者）、Gatekeeper（`comparator` 独立验收）；人确定验证范围和顶层策略。证明规模随版本不同：发布版 PDF 约 650 万行，在线报告约 600 万行，arXiv 版约 400 万行（重构后），引用时注明版本。 | 待引用 | [技术报告](./alphaproof-code_2026-11-10.pdf) · [arXiv 版](./alphaproof-code_2612.26424.pdf) |
| 项目级数学形式化 | RepoProver，arXiv [2604.03071](https://arxiv.org/abs/2604.03071) | 共享 Lean 仓库中 sketcher、prover、reviewer 分工，按 PR 审查。 | 待引用 | [PDF](./repoprover_2604.03071.pdf) |
| | AutoformBot，arXiv [2605.29955](https://arxiv.org/abs/2605.29955) | 持久任务 DAG、独立 worktree、逐个 rebase 的合并队列和二分定位；ATLAS 覆盖 26 本教材。目标完成率采用非传递口径。详见[专题笔记](./repository-proof-generation-and-parallel-agents.md#autoformbot-的数据集对照与结果)。 | 待引用 | [PDF](./autoformbot_2605.29955.pdf) |
| | Paper2Lean，arXiv [2611.26272](https://arxiv.org/abs/2611.26272) | 依赖图抽取、陈述形式化、语义检查、证明构造与项目级集成的多 Agent 流程；OptPaper-20 约 500 个 Lean 文件。 | 待引用 | [PDF](./paper2lean_2611.26272.pdf) |
| | Sage-Turing Agent，arXiv [2611.21299](https://arxiv.org/abs/2611.21299)（v3 改名，早期版本题为 *Turing Agent*） | 定理形式化与证明形式化的双尺度 Agent，结构化分解、并行验证，在线构建辅助命题。 | 待引用 | [PDF](./sage-turing-agent_2611.21299.pdf) |
| | Theo (`theo2026`)、ProofLoom (`proofloom2026`) | 在不断增长的开发中构造库外定义和辅助引理。 | [Related Work](../paper/sections/related-work.tex#L75) | [Theo](./theo2026.pdf) · [ProofLoom](./proofloom2026.pdf) |
| | Munkres (`munkres2026`)、Choir (`choir2026`) | 大规模 Isabelle 形式化；分布式多 Agent 形式化协议。 | [Related Work](../paper/sections/related-work.tex#L77) | [Munkres](./munkres2026.pdf) · [Choir](./choir2026.pdf) |

ProofMason 在这一层的区别：固定规约下不依赖人工分解；区分局部接受、模块发布和消费者上下文检查；验收要求依赖闭包传递闭合并通过整仓冷构建。

## 四、多 Agent 仓库协作（代码生成领域）

详细比较见[专题笔记](./repository-proof-generation-and-parallel-agents.md#多-agent-如何更新代码仓库)。

| 文献 | 要点 | 在 ProofMason 中的用途 | 本地 PDF |
| --- | --- | --- | --- |
| CodePlan (`codeplan2023`) | 增量依赖与变更影响分析，规划仓库级代码修改。 | [Related Work](../paper/sections/related-work.tex#L63) | [PDF](./codeplan2023.pdf) |
| Co-Coder，arXiv [2606.00953](https://arxiv.org/abs/2606.00953) | 按接口蓝图共置强耦合文件，上游就绪即派发下游；最高 2.10 倍加速、降本 35%。 | 规划分组粒度的依据 | [PDF](./co-coder_2606.00953.pdf) |
| CAID，arXiv [2603.21489](https://arxiv.org/abs/2603.21489) | Manager 向独立 worktree 派工，合并测试后进入共享分支。 | 隔离与合并成本对照 | [PDF](./caid_2603.21489.pdf) |
| STORM，arXiv [2605.20563](https://arxiv.org/abs/2605.20563) | 记录读集版本，写入时拒绝过期上下文。 | context revision 与过期结果处理 | [PDF](./storm_2605.20563.pdf) |
| NP-Bench，arXiv [2610.07261](https://arxiv.org/abs/2610.07261) | 无冲突合并后消费者仍沿用旧接口。 | 消费者视角接口审查的动机 | [PDF](./np-bench_2610.07261.pdf) |
| Compose，arXiv [2612.06202](https://arxiv.org/abs/2612.06202) | 迁移合同交给多个持久 Agent，重叠范围顺序执行。 | 大型迁移的验收治理 | [PDF](./compose_2612.06202.pdf) |
| When Are Parallel Subagents Effective for Coding?，arXiv [2611.33893](https://arxiv.org/abs/2611.33893) | 并行 subagent 带来 1–5 个百分点提升，成本最高 3.8 倍。 | RQ2/RQ4 需要等成本比较的依据 | [PDF](./parallel-subagents-study_2611.33893.pdf) |

## 五、验收与形式化可信度

| 文献 | 要点 | 用途 | 本地 PDF |
| --- | --- | --- | --- |
| Diffo（He, Zhao, Chen），arXiv [2612.15219](https://arxiv.org/abs/2612.15219)，2026-12 | 将可执行 Lean 定义与原语言实现配对做差分测试，在 34 个公开 Lean 模型中发现 148 处错误。 | §2 冻结模型与规约的动机 | [PDF](./diffo_2612.15219.pdf) |
| OPAL | 见 3.2。 | §2 语义保持契约 | [PDF](./opal_2611.40707.pdf) |
| Axolocl (`axolocl2025`)，CAV 2025 | 从完成的证明中抽取局部 SMT 上下文加速验证。与本文关系较远，是否保留待定。 | [Related Work](../paper/sections/related-work.tex#L78) | [PDF](./axolocl2025.pdf) |

## 六、未引用或建议删除

| 引用键 | 文献 | 说明 |
| --- | --- | --- |
| `power2025` | PoWER Never Corrupts (OSDI 2025) | 当前稿件未引用；仅作图示风格参考 |
| `trainverify2025` | TrainVerify (SOSP 2025) | 当前稿件未引用 |
| `casc25` | CASC-25 | 当前稿件未引用 |
| `clm2026` | Context Language Models | 当前稿件未引用；仅作图示风格参考 |

## 七、补充阅读（未下载）

历史设计文档中提到过、尚未进入书目的论文：

| 论文 | 链接 |
| --- | --- |
| MetaGPT | [2308.00352](https://arxiv.org/abs/2308.00352) |
| LEGO-Prover | [2310.00656](https://arxiv.org/abs/2310.00656) |
| LEMUR | [2310.04870](https://arxiv.org/abs/2310.04870) |
| Agentless | [2407.01489](https://arxiv.org/abs/2407.01489) |
| Cobblestone | [2410.19940](https://arxiv.org/abs/2410.19940) |
| CodeMonkeys | [2501.14723](https://arxiv.org/abs/2501.14723) |
| LEGO-Prover 复核 | [2504.03048](https://arxiv.org/abs/2504.03048) |
| Paper2Code | [2504.17192](https://arxiv.org/abs/2504.17192) |
| DeepSeek-Prover-V2 | [2504.21801](https://arxiv.org/abs/2504.21801) |
| Scaling Agent Systems v3 | [2512.08296](https://arxiv.org/abs/2512.08296) |
| Goedel-Architect | [2606.06468](https://arxiv.org/abs/2606.06468) |
| Scaling Inference-Time Compute with Teams of Coding Agents | [2610.17471](https://arxiv.org/abs/2610.17471) |
| TensorLean: Formal Verification of Production GPU Kernels | [2612.05654](https://arxiv.org/abs/2612.05654) |

## 八、图示与写作组织参考

只用于图示、伪代码和表达方式，不作为方法或实验依据。

| 论文 | 参考位置 | 用途 |
| --- | --- | --- |
| [PoWER Never Corrupts](https://www.usenix.org/system/files/osdi25-leblanc.pdf) | Figure 1、Listing 6 | 细黑框、显式标注、克制用色、代码与正文分离 |
| [Axolocl](https://ilyasergey.net/assets/pdf/papers/axolocl-cav25.pdf) | Figure 6、Algorithms 3.1–3.2 | 分层架构、带标注的工件流、算法输入输出 |
| [CodePlan](https://arxiv.org/pdf/2309.12499) | Figure 2、Algorithm 1 | 紧凑流程图和带编号的控制流伪代码 |
| [Guided Equality Saturation](https://michel-steuwer.github.io/files/publications/2024/POPL-2024-2.pdf) | Figure 5、§3.1、Listing 1 | 简洁的证明搜索流程和伪代码 |
| [Context Language Models](https://arxiv.org/pdf/2609.37725) | Figures 1–3 | 带行为标注的源码片段，单一核心思想 |

## 维护方式

- 新增正式引用时，同步更新 `paper/references.bib` 和本索引的“当前引用位置”。
- 写入 BibTeX 前打开原文核对作者、编号、版本和所支撑的论断；arXiv 条目注明版本号。本次新增条目已通过 arXiv API 核对标题、作者和日期。
- PDF 按 `<短名>_<arXiv 编号或会议年份>.pdf` 命名，放在本目录。
- 本目录约 60 MB，目前未提交到 Git；是否纳入版本控制（或改用 Git LFS）待定。
