# 仓库级证明生成与多 Agent 并行更新

核对日期为 2026-12-12，2026-12-21 随文献库迁移到 `proofmason-v5` 时更新链接并补充 AlphaProof Code 的 arXiv 版。ProofMason v9 的任务涵盖固定模型、规约和初始知识下的目标证明层构建，以及从已验证仓库出发的扩展和修订。本文据此比较工作如何分组、何时可派发、成果怎样进入共享仓库，以及消费者在什么条件下可以使用它。ProofMason v9 设计 PDF（ProofMason v9 设计文档（位于 shared-proof-workspace 工作树根目录，未迁移）） · 本地设计说明（ProofMason v9 设计文档（位于 shared-proof-workspace 工作树根目录，未迁移））

## AlphaProof Code

**发布。** Google DeepMind 于 2026-11-10 通过官方博客发布消息，并在项目网站公开技术报告 *AlphaProof Code: Verifying Signal’s Security at the Machine-Code Level*。核对到的发表载体是机构技术报告，尚未核实同行评审场刊。GitHub 工件公开了 Lean 规格、证明仓库、构建说明和独立复验入口。报告描述了生成编排和角色技能，公开仓库的文档主要支持构建和复验证明，完整生成 harness 的可复现入口尚未核实。[官方发布](https://deepmind.google/blog/introducing-alphaproof-code/) · [arXiv 2612.26424](https://arxiv.org/abs/2612.26424)（2026-12-16，本地 [PDF](./alphaproof-code_2612.26424.pdf)） · [在线报告](https://google-deepmind.github.io/code-verification/) · [发布版 PDF](./alphaproof-code_2026-11-10.pdf) · [证明工件](https://github.com/google-deepmind/code-verification) · [论文与代码映射](https://github.com/google-deepmind/code-verification/blob/main/docs/PAPER_MAP.md)

**团队。** 报告署名九人。Google DeepMind 的作者是 Swarat Chaudhuri、Andrew Ferraiuolo、Anton Kovsharov、Tej Chajed、Charles Sutton 和 Pushmeet Kohli。Google 的作者是 Sam Schlesinger、Karn Seth 和 Jonathan Katz。报告 §7 另记载，五人用约四周组织验证，分别在工作站上指导规格工作并启动不同部分的 proof campaigns。单次 campaign 通常有 40–80 个 Agent。[技术报告首页、§2.3、§7](https://google-deepmind.github.io/code-verification/)

**任务。** 这是一个仓库级软件验证案例。团队对锁定的 `libsignal` 编译产物建立 Lean 证明，符号证明与计算证明共享底层二进制证明基础，成品跨多个库模块。在线报告 §7 估计约 600 万行证明代码，并给出分项。发布版 PDF 使用约 650 万行的早期统计口径。两项数字应随各自版本注明，避免合并引用。arXiv 版（2612.26424）给出另一种口径：早期在较小可执行文件上约 650 万行，覆盖扩大后超过 960 万行，重写后最终约 400 万行。[在线报告 §7](https://google-deepmind.github.io/code-verification/) · [发布版 PDF](./alphaproof-code_2026-11-10.pdf) · [工件目录](https://github.com/google-deepmind/code-verification#repository-layout)

### 全局规划与生成流程

1. **人确定验证范围和顶层证明策略。** 作者选择待验证的性质、参考模型和工作顺序，指导整体规约结构与证明分层。规格撰写与跨模型审查经过多轮反馈，由人批准后固定到基线提交。可信规约修改走另行审查和批准的 amendment 流程。[技术报告 §2.1、§2.3、§7](https://google-deepmind.github.io/code-verification/)
2. **Architect 维护高层分解，Orchestrator 负责派工。** Architect 设计并持续修订高层证明分解。Orchestrator 根据进度组建或调整团队，把较长期的目标交给 team lead。Lead 汇总未完成的义务、已完成引理和阻塞，向 worker 提供现有引理并协调共享参数。Orchestrator 自身不编辑 Lean 文件。报告给出了角色分工和过程描述，初始模块归属、依赖提取和派工优先级的算法细节仍缺乏可复现规范。[技术报告 §2.3、§7](https://google-deepmind.github.io/code-verification/)
3. **多个 worker 在同一次 campaign 并行产生 Lean 证明。** 各 worker 处理分配到的证明工作。每个文件同时最多一个 worker 写入。公共公告文件传播通知，team lead 收集进度与阻塞，支持 Agent 控制大型 Lean build 的批次、监测停滞和资源消耗。规格阶段使用 Gemini 4 Carbon 和 Claude Opus 5.5 交叉撰写与审查。报告把实际证明代码的生成归于 Gemini 4 Carbon Agent 团队，作者报告未亲自编写证明代码。[技术报告 §2.3、§7](https://google-deepmind.github.io/code-verification/)
4. **Integrator 合并中间成果，Gatekeeper 验收顶层定理。** Integrator 是共享仓库的唯一提交者，负责把验证过的证明并入库模块、去重并泛化引理。Gatekeeper 用可独立重跑的 `comparator` 对照隔离保存的批准规约及其传递定义，检查公理依赖，并由 Lean kernel 独立重放。共享成果通过库集成和已验证的引理传播，顶层完成由独立检查确认。公开报告未给出按消费者上下文适用性记录每条引理的独立跨模块发布协议。[技术报告 §2.3–2.4](https://google-deepmind.github.io/code-verification/) · [Comparator 工件](https://github.com/google-deepmind/code-verification/tree/main/comparator)

**比较时的证据范围。** AlphaProof Code 已展示真实软件验证项目中的仓库级分解、多 Agent 并行生成、共享库集成和独立复验。公开结果来自一个有人设定策略和持续指导的项目。报告提到修改实现或重新编译带来的证明修复，也提到后续减轻修复成本的基础设施；这些是项目经验，尚不能作为固定规约的增量证明基准或等资源的单/多 worker 对照。[技术报告 §7](https://google-deepmind.github.io/code-verification/)

## 其他证明生成与维护工作

| 工作 | 组织、并行与验收 | 和 v9 的比较 |
| --- | --- | --- |
| RepoProver | 在共享 Lean 仓库中分派教材形式化任务，sketcher 写陈述，prover 补证明，reviewer 审查 PR。 | 多 Agent 在同一证明项目并行工作，适合比较任务角色与版本控制流程。其输入还包括需要转换的自然语言教材。[论文](https://arxiv.org/abs/2604.03071) · [代码](https://github.com/facebookresearch/repoprover) · [本地 PDF](./repoprover_2604.03071.pdf) |
| AutoformBot | 持久任务 DAG 派发就绪节点，worker 使用独立 worktree。合并队列把候选逐个 rebase 后批量构建，失败时二分定位破坏构建的提交。 | 与 v9 有相同的项目级并行和集成问题。其 DAG 来自教材形式化任务，可对照 v9 如何以固定语义上下文组织目标，并在运行中建立新引理依赖。[论文 §4.3](https://arxiv.org/html/2605.29955) · [代码](https://github.com/facebookresearch/autoform-bot) · [本地 PDF](./autoformbot_2605.29955.pdf) |
| OPAL | 从 Lean blueprint 确定须保持的终点定理，允许重构辅助代码并通过独立检查器验证语义保持。 | 适合比较已有证明仓库变更的验收和指标。任务侧重既有证明优化，已有 18 个项目、162 个评估实例。[论文](https://arxiv.org/html/2611.40707) · [本地 PDF](./opal_2611.40707.pdf) |
| Isabelle Pool Server | 池化 session，支持逐步、证明块和整 theory 检查，并提供 checkpoint。论文报告 1 与 8 worker 的 checker 吞吐。 | 直接对应 Isabelle 检查资源和状态恢复，可以帮助解释生成 worker 增加后是否受 checker 限制。[论文 §5](https://arxiv.org/html/2611.24788) · [本地 PDF](./isabelle-pool-server_2611.24788.pdf) |
| CoCo-Prover / Maestro | CoCo-Prover 在多顶层目标上以两级图跟踪共享引理，顺序路由目标组。Maestro 在一项任务的共享 proof plan 中并行证明 helper 或探索路线，原文也允许多个根目标联合分解。 | CoCo-Prover 适合仓库级证明构造的任务对照，Maestro 适合困难目标的分解与恢复对照。AlphaProof Code 和 AutoformBot 补足项目内跨模块并行的先例。[CoCo-Prover](https://arxiv.org/html/2610.09681v1) · [Maestro](https://arxiv.org/html/2610.25920v2) |

### AutoformBot 的数据集、对照与结果

ATLAS 的输入是 26 本开放数学教材及课程讲义。预处理从源文本识别 4,007 个目标，包括定义、引理和定理。每本书独立生成一个依赖 Mathlib 的 Lean 项目。Claude Opus 4.6 的整体产出为 **2,855/4,007 个目标（71.3%）、超过 45,000 个 Lean 声明和 483,918 行代码**，所有项目均能构建，各书仍有未完成的目标。论文表 1 的总开销约 1,832 亿加权 token。附录 A 对普通输入、缓存读取、缓存写入和输出采用不同权重，较小的 Haiku 4.5 调用还会折算。[原文表 1、§5.1、§6、附录 A](https://arxiv.org/html/2605.29955) · [ATLAS 工件](https://github.com/facebookresearch/atlas-lean)

逐书结果差异较大。Real Analysis 通过 175/177（98.9%），Algebraic Combinatorics 通过 37/39（94.9%），Number Theory I 通过 460/576（79.9%），Lie Groups 通过 74/185（40.0%）。规模应按每本书和实际计分目标来比较，声明总数还包括构建项目所需的辅助声明。[原文表 1](https://arxiv.org/html/2605.29955#S5)

原文的受控对照全部在 Richard Stanley 的 *Algebraic Combinatorics*（39 个目标）上进行，比较 AutoformBot 内部配置。论文未报告在同一任务和预算下与通用 Codex、Claude Code 或 RepoProver 的外部系统对跑。[原文 §5.2、图 6](https://arxiv.org/html/2605.29955#S5.SS2)

| 受控对照 | 条件 | 结果 |
| --- | --- | --- |
| 基模 | 完整 pipeline，每个 task 一名 worker，12 亿加权 token | Claude Opus 4.6 达 92%，Gemini 3.1 Pro 达 46%。 |
| 反馈模块 | Claude Opus 4.6，每个 task 三名 worker，6 亿加权 token | 完整系统 77%。仅保留初始静态 DAG、去掉 Orchestrator 持续重规划后为 64%。去掉 Supervisor 后为 51%，去掉 Trace Analyzer 后为 57%。 |
| 并发试跑 | 同一个 task 分别用 1、3 或 5 名 worker 竞跑，先过检查的结果获胜 | 运行 4 小时时，3 和 5 worker 配置约为 62%–68%，1 worker 配置为 44%。 |

任务级竞跑和项目级并行是两种机制。调度器能够同时推进不同的就绪任务。图 6(c) 改变的是**同一个 task 的候选尝试数**，由 1 增为 3 或 5。该结果测量并行试探同一任务的收益，无法单独说明把固定目标按 Theory 划分后并行生成的收益。[原文 §4.1、图 6(c)](https://arxiv.org/html/2605.29955)

计分也有重要差异。原文使用项目构建、依赖检查及三个 LLM judge 评价陈述忠实度、证明完整性和代码质量，但**目标完成率采用非传递口径**。一个目标如果自身证明正确地调用另一条尚带 `sorry` 的目标引理，调用者可以计为成功，带 `sorry` 的上游引理仍不计成功。教材本身未给证明的结果在其政策下可作为公理处理。71.3% 适合解释按该定义交付了多少教材目标。用于 ProofMason 固定规约对照时，应重新检查目标的整个生成依赖闭包，核对固定语义上下文，再独立构建集成后的仓库。[原文 §3](https://arxiv.org/html/2605.29955#S3) · [ProofMason 验收与实验口径](../paper/sections/evaluation.tex)

## 多 Agent 如何更新代码仓库

| 工作 | 并行与冲突处理 | 可借鉴的对照 |
| --- | --- | --- |
| Co-Coder | 由接口蓝图得到文件与符号依赖，将强耦合文件共置并单独处理依赖枢纽。上游就绪即可派发下游，跨组之间无需全局层级屏障。 | 与按文件切分和顺序生成比较，在两个仓库构建基准的 28 项任务中报告最高 2.10 倍墙钟加速、35% API 降本。对应 v9 的分组粒度与并行效率。[论文 §3–5](https://arxiv.org/html/2606.00953) · [本地 PDF](./co-coder_2606.00953.pdf) |
| CAID | Manager 依据任务依赖向独立 worktree 派工，worker 异步产出，经过合并和测试进入共享分支。 | 隔离可减少覆盖和冲突，但合并、修复及额外模型调用仍会消耗墙钟和预算。可复用其顺序与并行对照思路。[论文 §2–3](https://arxiv.org/html/2603.21489) · [本地 PDF](./caid_2603.21489.pdf) |
| STORM | 共享工作区中记录每个 Agent 读取过的文件版本，在写入时检查上下文是否仍新鲜。检测到旧读集就拒绝提交并重试。 | 对应 v9 的 context revision 和过期结果处理。适用于对照 worktree 隔离与早期冲突拒绝的返工成本。[论文 §2–3](https://arxiv.org/html/2605.20563) · [本地 PDF](./storm_2605.20563.pdf) |
| NP-Bench | 预先声明写范围与消费接口，按生产者到消费者的顺序合并，之后做集成测试。 | 论文的接口迁移示例中，两个修改可以干净合并，但消费者仍沿用旧接口。对应检查文本隔离之外的依赖和语义一致性。[论文 §4–6](https://arxiv.org/html/2610.07261) · [本地 PDF](./np-bench_2610.07261.pdf) |
| Compose | 一份迁移合同交给多个持久 Agent。不同写入范围并行，重叠范围顺序执行，按重复修改进行合并审查。 | 在 350 个仓库的第一次迁移迭代中，285 个通过两项验证。其并行主要发生在仓库之间。适合说明大型迁移的资源和验收治理。[论文 §3、案例研究](https://arxiv.org/html/2612.06202) · [本地 PDF](./compose_2612.06202.pdf) |
| *When Are Parallel Subagents Effective for Coding?* | 对仓库构建比较原生 subagent 与强单 Agent，并做等成本或等时间分析。 | 随机抽样上约提高 1–5 个百分点的测试通过率，成本最高达单 Agent 的 3.8 倍。应检查并行收益来自有效分工、重启新上下文，还是额外推理和检查预算。[论文](https://arxiv.org/html/2611.33893) · [本地 PDF](./parallel-subagents-study_2611.33893.pdf) |

## ProofMason 的并行与安全复用边界

**同一份组织设计服务于两个决策。** 第一，按固定语义上下文和规格关系划分 Theory，使能够直接共享局部知识的目标共置，并向多个可运行的 Theory 分配 worker。每项规格有唯一归属，同一 Theory 同时只有一个写入者。第二，规划显式记录哪些知识有潜在消费者，以及消费所需的理论和语义边界。建议 imports 指引合作，实际 imports 与完成情况由运行期验证和发布事务决定。本地设计 §3–4、§7（ProofMason v9 设计文档（位于 shared-proof-workspace 工作树根目录，未迁移））

| 工件状态 | 消费者可以做什么 | 需要什么证据 |
| --- | --- | --- |
| 本地通过的 Proof Experience | 检索脚本、证明路线或 helper 分解，在自己的上下文中适配并重证。 | 生产者的局部检查凭证及当时的 context revision。消费者的证明结果由自身的原生检查确定。 |
| 认证并可导出的 Verified Fact | 在合法的 imports 与假设下引用 theorem。 | 确认证书、来源版本与已检查的依赖闭包，对应完整封存或认证的部分导出。 |
| 消费者已通过的证明 | 在其已检查的 theory revision 中保留并参与整仓集成。 | 消费者的原生复验及依赖证据。变更 imports 或相关前提后按受影响范围重验，最终做独立整仓构建。 |

因此，**规划确认潜在共享和安全复用的边界，运行时用 Isabelle 证据确认边界条件实际成立**。例如，两个 Theory 可以同时开始构建。生产者的成功轨迹先作为经验供消费者参考。只有来源 theorem 通过相应导出检查，且消费者构建出合法的导入及使用上下文，它才成为可用前提。检索命中、可导入、实际依赖和最终整仓接受各有证据。v9 将这套边界写进设计合同，在线经验索引、恢复与适配反馈的实现覆盖仍按合同中的状态记录。本地设计 §6.2–6.4、§7（ProofMason v9 设计文档（位于 shared-proof-workspace 工作树根目录，未迁移）） · 导入版本校验（v4 导入版本校验（regen/execution/import_revisions.py，当前分支无此文件）） · 独立仓库构建（v4 独立仓库构建（regen/execution/repository_integration.py，当前分支无此文件））

**评估口径。** 在固定的冷启动或增量任务中，同 worker 数比较不同 Theory 分组，定位组织对就绪宽度、重复证明及跨 Theory 等待的影响。同组织与总预算比较单和多 worker，记录到达同一独立验证覆盖率的墙钟时间。安全复用要同时测成功适配、真正使用的 theorem 依赖和导入后的复验成本，增量场景还要核对旧证明保持与最终整仓构建。项目级并行先例和固定规约下的安全复用证据各自支持不同的论文比较。v9 实验设计 §9（ProofMason v9 设计文档（位于 shared-proof-workspace 工作树根目录，未迁移））

## 竞争方法复核

以固定规约下的软件证明仓库构建与增量更新为主任务，最接近的两个专用系统是 **AlphaProof Code** 和 **CoCo-Prover**。AlphaProof Code 在仓库级并行分工、安全集成和独立验收方面重叠最大。CoCo-Prover 在固定实现与规格、多目标共享引理、条件依赖与回滚方面重叠最大。AutoformBot 是并行组织的近邻。公开工件允许 worker 并行领取就绪定理，并支持检索 blueprint 和经验证的依赖索引。论文的主要评估输入是数学教材，任务还包括声明和定义的形式化。它可供比较并行编排，接入固定规约任务需要改变其输入和验收流程。[AlphaProof Code §2、§7](https://google-deepmind.github.io/code-verification/) · [CoCo-Prover §3、附录 D.2](https://arxiv.org/html/2610.09681v1) · [AutoformBot §3–4](https://arxiv.org/html/2605.29955) · [AutoformBot 实现](https://github.com/facebookresearch/autoform-bot#run-agents-in-parallel)

| 对手 | 直接实验中的角色 | 进入主表的条件 |
| --- | --- | --- |
| 官方 Codex | 通用端到端对照，在冷启动和增量两种任务上承担相同的证明仓库交付。Vero-style 单列时标为 Codex 提示变体。 | 使用同一冻结输入、原生检查和全局成本口径。采用原生 subagent 的配置需记录并约束总并发与总开销。本地基线说明（共享基线配置（baselines/shared-harness，当前分支无此目录）） |
| CoCo-Prover | 优先适配的专用对照，检验固定规约下的仓库级构造和知识复用。结合 ProofMason 单 worker 结果可以控制并行差异。 | 在 Isabelle 上保留两级图、顺序成本路由及条件证明的晋升与撤回，独立验收相同目标和最终仓库。给定公共 proof 布局的适配只进入同布局对照。[原文算法与限制](https://arxiv.org/html/2610.09681v1) |
| AlphaProof Code | 仓库级并行系统的首要文献对照。若生成流程可复现，则比较相同 worker 上限下的组织、复用与集成。 | 首先拿到可复跑的生成流程或能够保留 Architect、Orchestrator、worker 和 Integrator 的适配，再对齐固定规约、规划输入和独立验收。公开 Signal 工件当前可供检查论文证明与验收机制。[技术报告](https://google-deepmind.github.io/code-verification/) · [工件](https://github.com/google-deepmind/code-verification) |

Vero proof-only 提供评测任务和验收参考。当前本地 Vero-style 配置与官方 Codex 共享运行时，主要差异为任务提示。[Vero §3.2、§4](https://arxiv.org/html/2608.13522v1) · 适配配置（共享基线配置（baselines/shared-harness，当前分支无此目录））
