# Isabelle Query、事实可见性与知识过期

2026-12-27，ProofMason v5。基线为 [8 小时 Refine 归档](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/)。以下数字来自这轮冻结归档。替换行为另用当前工作树的临时合成用例检查。未启动新模型实验。

## Query 与来源归因

[Probe](../../../regen/v5/work/probe#L87) 的 `--purpose query` 由调用方指定。Isabelle 在 [Semantic_Root 和可选 Arch 上下文](../../../regen/v5/work/probe.ML#L1) 中执行命令。`--target` 用来归属目标，`--dep`、`--prefix` 和 `--library` 才会把相应内容装进前缀。临时检查不产生正式回执。`thm` 按名显示事实，`find_theorems` 搜索可见定理，`term` 解析项并显示类型。[pm find](../../../regen/v5/work/board.py#L304) 在生成物目录中检索，不调用 Isabelle。

[helper_decision](../../../regen/v5/work/board.py#L915) 的 `--source isabelle_query` 是可以多选的自报标签。6,030 条决策中有 2,300 条带该标签，其中 2,266 条选择 local、32 条 import、2 条 template。2,244 条同时且仅同时标记 local_context。只有 19 条带 ref，ref 是可选的通用引用，不能假定指向一次查询。

按 [knowledge.py 的关联键](../../../regen/v5/knowledge.py#L8) 和时间线追加顺序去重，要求先有相同线程（缺失时取角色）、非空 attempt、同一目标的成功 Probe。2,300 条里有 99 条匹配先前成功的 query，998 条仅有其他用途的成功 Probe，1,203 条没有匹配。现有代码将成功的任意用途 Probe 记为观察证据。即使是 99 条也没有证明查到了决策所涉及的引理。跨尝试、其他目标或报错前的部分输出也可能提供信息。这一口径衡量可追踪性，无法直接计算贡献率。

## Undefined fact

按 `probe_finished` 和诊断最后的 `PROBE_ERROR` 计数，每条请求计一次。7,078 次 Probe 剔除 2 次 service_lost，556/7,076 报 Undefined fact，其中 query 423、helper 86、proof 35、diagnostic 12。2,269 次 Query 中 1 次 service_lost、1,807 次 finished、461 次 error。423/2,268 为 18.65%，423/461 为 91.76%。[历史高探索量组](../reuse-audit/FILE-ABLATION.md#L19) 为 213/1,141，其余为 210/1,127。单次请求可以包含多个命令，报错前可能已有输出。

423 次覆盖 127 个目标，使用相同的 Arch 起始环境且无外加前缀。复核使用归档镜像，64 个 semantic-base 文件和 8 个父 Heap 的 SHA256 均与 [环境清单](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/environment-manifest.json) 一致。逐名调用 Isabelle 的 Proof_Context.get_thms，263 个原名在基础和 Arch 初始环境均未解析。分类以名字结尾为准，对 _def 去掉后缀后用 Proof_Context.intern_const、Consts.the_abbreviation 和 Consts.the_const_type 区分符号。此步骤没有重放每条输入在首错前可能执行的局部命令。

| 互斥分组 | 次数 | 不同名字 | 占 423 次 |
|---|---:|---:|---:|
| _def 词干是缩写 | 154 | 65 | 36.4% |
| _def 词干是普通常量 | 98 | 57 | 23.2% |
| _def 词干未按原名解析为常量 | 62 | 52 | 14.7% |
| .simps | 20 | 16 | 4.7% |
| 其他名字 | 89 | 73 | 21.0% |

[逐名明细](undefined-facts.csv) 中 visible_suffix_candidates 为枚举常见后缀后原生查询可见的名字，visible_qualified_candidates 为可见且以点加原名结尾的静态事实。两列只提供候选，不保证命题等价或可替换。71 个失败名重复出现，65 个跨角色重复。整批按请求哈希缓存无法合并这 423 个不同请求。

- [时间线](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/timeline.jsonl#L16590) 第 16590 和 16602 行展示 get_receive_slots_def 失败后查询 get_receive_slots.simps 成功。numDomains_def 可用 Kernel_Config.numDomains_def 限定。ready_queues_relation 是缩写，6 个角色共查询 ready_queues_relation_def 失败 13 次。
- 对照目标名、普通 aux、独立库及共享草稿的命名声明，只有 1 次原名精确匹配生成物。gamma_get 所在库已发布 32.36 分钟，c0164 的空前缀查询找不到它，后续加载依赖并在 [最终证明](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/cutoff/repo/Goal_c0164.thy#L60) 显式使用。其余 422 次无法仅凭名称确定 Agent 意图。

建议将按名查询做成逐名返回，区分缩写、限定名候选、已有提供方但当前未导入、当前未解析。各名字独立失败，保留其他结果。记录 probe_id、逐项解析结果及决策引用。只在能可靠识别语义环境、导入版本、当前局部作用域和命令前缀时共享负查询缓存。上下文变化后重新解析。

## 多久以后还有用

最终选集有 287 个主定理。按提供方和名字计，163 个目标带普通命名辅助引理，共 2,397 条，另有 39 个独立 Library，共 500 条。详见 [构成与内部引用](../reuse-20261226/RECALL.md#L15)。涉及 75 个直接声明独立库的目标，103 条目标到库的直接边。

时间取同一轮时间线的 utc_ns 差值。195 次 selection_committed 均为追加，首次发布取第一次包含该库的提交验收事件。时间只用作历史观察，不进入召回排序。

- [显式读取](library-age-at-read.csv) 共 142 次。71 次在首次发布超过 60 分钟后，37 次超过 120 分钟。若以首次发布和上次显式读取中较晚者为起点，仍有 19 次间隔超过 60 分钟。期间可能有其他形式访问。
- [最终通过版本的提交时点](library-age-at-submit.csv) 来自 [边表](../reuse-20261226/library-edges.csv) 的 submit 事件，显式点名取自 [声明引用表](../reuse-20261226/abstraction.csv)。负年龄表示消费者提交时该库尚未首次发布，包含同批首发。51 条直接边在提交时已发布。其中 14 条超过 60 分钟，覆盖 8 个库和 11 个目标，其中 8 个属于历史高探索量组。8 条超过 120 分钟，覆盖 6 个目标。14 条均能在最终代码中找到直接点名。这些结果不能换算为禁用旧库后的通过率损失。
- [c0068](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/cutoff/repo/Goal_c0068.thy#L74) 提交时引用已发布 186.84 分钟的 alpha_zeroD。[c0036](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/cutoff/repo/Goal_c0036.thy#L108) 引用 main_mop 时该库已发布 338.78 分钟。

## 失效与替代

[正式替换](../../../regen/v5/work/native.py#L874) 依据 imports 传递撤销未随批复验的后继。[协助任务](../../../regen/v5/work/assistance.py#L114) 在读取时检查目标、依赖版本和文件指纹。独立库的 [内容 ID](../../../regen/v5/work/native.py#L87) 含 aux、Arch 标记和导入目标 ID，未绑定导入目标的具体版本。已选目标不再携带某库时，该库退出当前检索目录。文本摘录、消息或模板没有正式依赖边。

用 Workflow 合成检查器和实际 accept 路径构造 A 被 B 导入、B 被 C 导入的链。单独替换 A 会撤销 B 和 C。三者一起复验且仅修改 A 时，B 和 C 仍在选集，事务包含三者的新依赖信息，但 [归因逻辑](../../../regen/v5/knowledge.py#L46) 只刷新 added 和 replaced，B 和 C 仍关联旧验收。只提交变更的 A 和原样 C、漏掉 B 时，命令以缺失依赖键退出，选集未变，出现提前写出的 invalidated 归档。这些是临时用例覆盖的行为，历史基线没有替换事件。

建议保留不可变内容版本，另记验证所依赖的命题、环境和传递版本。发生变化时暂停沿用旧验证结论，显式登记 revalidated。引入新版本时先验证替代关系，按消费者迁移并重验，保留旧证据用于恢复和审计。对未完成任务设置租约，对缓存按资源压力淘汰，对推荐优先级采用相关性和上下文可用性。不要按年龄删除证明。
