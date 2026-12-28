# Proof Library 的基础、生成与局部知识

本次实现面向 ProofMason v5 的 Refine ARM 环境。Agent 使用同一个 `./pm find` 入口。每次命中分别记录知识来源、检索后端和可见范围。只有通过原有检查与验收流程的证明才能写入选集。知识过期、替代策略和验证成本预测不在本次变更中。

## 能支持哪些证明步骤

| 层次 | Agent 的问题 | 数据与边界 |
|---|---|---|
| 基础知识 | 已有哪条规则，哪个名字真实可见 | 从冻结的 Semantic_Base 和 Arch 解释导出。包括多定理绑定、常量类型、缩写及展开。其余别名和动态事实可能需要原生查询 |
| 生成知识 | 哪个任务已证明了需要的引理，如何导入 | 已验收目标、aux、独立库、候选草稿与规约保留原状态。草稿和规约不能直接作为已证明事实 |
| 局部知识 | 现在有哪些假设和中间结论，目标还缺什么 | 在临时 Probe 中执行用户指定的 Isar 片段，对比进入该片段之前与之后的上下文。只返回有界的事实、局部变量类型和当前子目标。不会加入其他目标的检索目录 |

例如历史高探索量目标 [c0068](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/cutoff/repo/Goal_c0068.thy#L74) 使用生成引理 `alpha_zeroD` 时需要局部事实 `sr` 和 `a`。后面又从局部事实 `vt` 得到 `vi`，结合基础定义 `valid_ipc_buffer_cap_arch_def` 做分类讨论。这给出了可以观察的复用过程。哪些前提已经满足、哪些需要补证，取决于实际证明分支。

[离线回放](replay-audit.md)中，29 个历史高探索量目标有 26 个同时具有基础事实查询与最终代码同名证据，以及后续显式引用局部事实的证据。它描述了知识需求。证明新接口能提高通过率需要另外开展同预算、同环境的生成对照。

## 在实验容器内使用

为每个尝试设置 `PM_AGENT` 和 `PM_ATTEMPT`，后者贯穿查找、决策和提交。

```bash
./pm find 'no_fail machine_op_lift' --target c0189
./pm find --fact get_receive_slots_def --fact get_receive_slots.simps --full --target c0051
./pm find --statement claim.thy --examples 1 --target c0164
./pm find --pattern 'no_fail _ (machine_op_lift _)' --target c0189
./pm find --local --context current.thy --target c0132
./pm find --term 'length ys' --context current.thy --target c0132
./pm find --fact 'guard_mask_shift[OF eq, where guard="take n (drop m ys)"]' --context current.thy --target c0132
```

- 关键字和局部命题检索保留原来的生成候选排序。混合检索默认展示至多 6 条生成候选，加至多 2 个基础摘要。只有基础命中时可列出 6 条。显式 `--limit` 限制合计条数。`--origin generated` 和 `--origin base` 可分别查看两个目录。[排序回放](merge-risk.md)量化了直接混排对生成知识的影响。
- `--fact` 可以重复至多 32 次，按顺序独立返回 `results`。未给上下文时，精确匹配优先查默认 Arch 索引。`--full` 展示完整索引正文。可能的缩写、近名和限定名称列为提示。仅在生成物中找到的提供方显示在 `providers` 中。缺少导入时提示 `requires_import`。未收录且没有直接提示的名称可回退到 Isabelle。单项错误请检查各自的 `status`。
- `--pattern` 支持单个 Isabelle 项模式。`--term` 返回解析后的项与类型。带属性、局部片段、依赖或前缀的事实查询使用临时 Probe，依赖运行中的 Probe 服务并共享原有槽位。原始复杂命令可以继续用 `pm probe`。当前未将原有任意 Isar 脚本自动改写成查表操作。
- `--context FILE` 指从默认 Arch 起点到待查询位置的原始 Isar 命令，包含引理声明，允许未结束的证明。可加 `--dep ID`、`--library Library_HASH` 以及 `--prefix FILE`。先加载目标闭包、额外前缀及指定库，再执行片段。显式库的前置目标需以 `--dep` 给出。`--target` 只标识消费方。局部查询会重新执行片段，长片段仍可能超时。不要将未关闭的证明当作已验收输入。
- `--local` 可用位置参数过滤事实名和命题文本。变量、目标和事实分别受返回条数约束。带额外上下文的普通事实查询若无法唯一确定其来源，会标记为 `context`。同一名字在一个分支中可用不保证在另一个分支可用。[c0132 原生检查记录](local-smoke.json)含可复现的片段行号、输入指纹与跨分支负例。

## 知识发现与实际使用

```bash
./pm decision c0189 - local --name no_fail_machine_op_lift --source library_retrieval --hit "$HIT_ID"
python3 -m regen.v5.knowledge /path/to/log/timeline.jsonl --details
```

第一行在工作区执行，第二行在宿主仓库执行。使用命中行的 `name`、`hit_id`，生成提供方填真实目标 ID 或 Library_HASH。对基础和局部事实使用 `-`。其他渠道可按实际情况追加 `--source`。日志保留命中元数据和原生查询的 probe_id、作用域摘要，不把局部证明正文或候选预览复制进 retrieved 事件。原有 Probe 目录仍保存请求与诊断，模型工具记录也可能包含正文。

离线审计要求相同线程、尝试、目标、先后顺序以及匹配的命中、提供方和名称。有版本信息时核对版本。相同局部标签按作用域与版本分开统计。检查 `unmatched_hit_references`、`decisions_by_matched_origin_backend` 和 `current_targets_by_matched_origin_backend_choice`。最后一项按决策类型列出关联当前验收版本的目标，保留 reject 等负选择。上述指标不证明内核实际使用了该事实。

## 安装、复用和复算

新工作区的 `task/launch.sh` 在正式计时和恢复预热前通过原有准入机制建立索引，导出后释放槽。运行报告位于 `/log/foundation.json`。同一工作区恢复时先校验 `/work/state/foundation`。跨工作区复用时将可信种子目录只读挂载至 `/foundation-cache`。若没有设置固定的 `PM_IMAGE_DIGEST`，启动器会重建索引。

```bash
IMAGE=$(docker image inspect --format '{{.Id}}' sel4-public:tuned)
python3 -m regen.v5.work.prepare_facts --assets "$ASSETS" --image "$IMAGE" --output "$SEED"
INDEX="$SEED/base.sqlite"
python3 -B docs/pm-v5/query-lifecycle/replay_queries.py --index "$INDEX"
python3 -B docs/pm-v5/query-lifecycle/merge-risk.py --index "$INDEX"
python3 -B -m unittest discover -s regen/v5 -t .
bash regen/v5/step-cache-smoke.sh "$ASSETS"
```

`ASSETS` 为冻结的 checker-assets 目录，`SEED` 为专用缓存目录。宿主离线导出需要本地已有镜像。环境键绑定镜像、ARM、索引格式、导出器、Isabelle 入口、语义源和父 Heap。启动时核对数据库 SHA256、大小和内部环境键。请只从可信的去证明输入构建和分发种子。哈希用于检查一致性，不能认证不可信来源。

本机已生成 [缓存清单](../../../reports/pm-foundation/67a5998fbe51b16011570c4f1501161253085359182d881dd775b4f70f4aaf3e/active.json)。本次环境有 72,581 个事实绑定、11,263 个常量和 844 个缩写，数据库大小 67,063,808 字节。两次容器冷准备分别为 176.65 秒与 176.60 秒，读种子并校验约 0.93 秒，本地校验约 0.57 至 0.59 秒。宿主和容器构建的 SQLite 写入版本字段有差异，84,688 条内容记录与 187,361 条名称映射的排序摘要逐组一致。
