# ProofMason 实验采集和存储验收

适用于新 Campaign。代码、工作树 HEAD、模型客户端、并发数、策略、日志模式、数据和 limits 都参与恢复校验。运行期间将实验工作树固定在同一提交。其他代码应在独立工作树开发。不要把新代码用于续跑旧版本 Campaign。

## 运行配置

在现有 run 或 resume 命令中使用同一组参数。以下仅展示配置片段，不会启动模型。

```text
--workers 3 --slots 2 --log-mode research
--limits '{"segment_wall_seconds":28800,"disk_floor_gib":15}'
```

- 每次 run 或 resume 在本次 Budget 启动后获得一个新的分段时间窗口，包括重新加载项目耗时。可另设跨段累计 wall_seconds、tokens、max_dispatches。示例没有美元或 token 封顶。费用未闭合时先人工核实，使用已有 recover-close-tail。缺少价格时只报 Token。
- SIGINT、SIGTERM 和分段到期请求暂停。停止新派发，拒绝后续编辑，允许 wait/yield 和客户端收尾。关闭宽限期届满仍缺回执会留下 pending。已持久接受的后台事务可能延后完成。退出码 2 时查看 pause_reason 和 pending_usage。
- 每段结束时从 ProofCommits 投影截止前的已接受前缀，冻结到 RUN/snapshots/segment-NNNN。记录采用半开区间，边界同一毫秒的接受不计入该截止。已完成而晚到的工作可在下个阶段使用。崩溃中断没有生成快照的阶段不能当作完整检查点。
- Planning 单独保存 plan-summary.json。生成时钟从 Budget 开启起累计，暂停期间不增长。独立截止审计单独执行。连续 8 小时生成加上规划时间会超过 8 小时端到端预算，论文比较应明确采用哪种口径。
- 只读共享父 heap，私有用户目录保存新增 heap。research 会压缩已结算日志、归档完成任务的检查子目录、回收封存和失效上下文的缓存。debug 保留缓存。30 GiB 预警，20 GiB 时尝试回收挂起 Theory 的私有缓存，15 GiB 暂停，8 GiB 请求紧急停止。运行前核实磁盘及 inode。多容器同时写盘时这些阈值不保证预留量。

## 只读检查和独立审计

```bash
python3 -m regen status "$RUN"
python3 -m regen audit-cutoff "$RUN" --snapshot "$RUN/snapshots/segment-0001" --dataset "$DATASET"
python3 -m regen analyze "$RUN" --output "$NEW_DIRECTORY"
```

status 不创建 Campaign。analyze 只在静止边界获取共享锁，输出到新目录。audit-cutoff 从冻结源码冷构建并将结果写到 RUN/audits。成功构建的正向目标与本地接受、整仓验证分开报告。构建失败不推断单条目标错误。尚未实现独立反例生成，checked_refutation 为空表示缺少证据。实验日志不直接公开，发布前需单独脱敏。

## 研究问题与证据

| 问题 | 权威输入与分析约束 |
| --- | --- |
| RQ1 | plan-summary、预算操作、逐轮回执、首次提交和独立审计。Token 以 input+output 计算，缓存属于输入，推理属于输出。截止时尚未结算的成本保留未知区间。 |
| RQ2 | 工具交付、候选排名、真实消费和泛化谱系。lib_new_since 拉取与 lib_query 分开，候选数是排序窗口内数量。已读、尝试适配、成功适配和 Thm_Deps 消费不可互换。Helper 使用率区分全部消费者和通向当前已证 Spec 的消费者。 |
| RQ3 | Management Journal 的 enqueue、dispatch、decision、applied、published，配合结构化 yield。没有明确依赖证据的挂起不能当作等待 Provider。 |
| RQ4 | 单调计时、槽位执行与排队、Worker 阻塞、主机 CPU ticks、内存和磁盘。CPU ticks 是宿主机累计值，按相邻样本差分，不能直接归因给 Campaign。 |
| RQ5 | 交付证明体、有效版本的直接依赖图与按目标闭包。词法 have、hence、wp 计数不代表内核战术调用次数。 |

可通过 analyze --dispositions FILE 给出离线排除建议。JSON 按阶段编号映射到 disposition、reason、evidence_ref。仅限 excluded_infra_failure 或 pending_review。排除不改变实际账单、资源上限和原始数据。有提交、导入或封存的阶段不能直接排除。审稿人需核实证据及是否遗留可复用知识。以 health 表核对事件丢失和非正常结束。

## 可重复验收

在 proofmason-v4 工作树执行。真实测试只运行 Docker 和 Isabelle，不访问模型。确认未出现 skipped。

```bash
python3 -m unittest -v regen.tests.management.test_experiment
python3 -m unittest regen.tests.management.test_management_deterministic regen.tests.management.test_pipeline regen.tests.management.test_recovery_boundaries
export PROOFMASON_REFINE_DATASET="$DATASET"
python3 -m unittest -v regen.tests.construction.test_theory_construction.TheoryConstructionLiveIsabelleTests
python3 -m unittest -v regen.tests.management.test_management_live_isabelle
```

| 编号 | 测试方法关键字 | 验收条件 |
| --- | --- | --- |
| A01 | three_windows | 同配置连续 3 个短窗口、各有独立快照，累计 21 Token |
| A02 | cutoff_excludes | 截止后提交的 b 在本次冻结结果中仍为 pending |
| A03 | atomic_turn | 两次回执和操作总量对账，缓存和推理不重复加总 |
| A04 | exclusion | 排除必须有原因和证据，禁止排除有成果的阶段，不修改原账本 |
| A05 | reclaim_only_old、three_workers | 当前与基础目录保持原样，真实运行前后基础 heap 摘要一致 |
| A06 | three_workers、M0_M2、P1Slot_P2Slots | 三个并发会话最多占用两槽，出现排队。另测一槽串行和两槽真实候选执行重叠 |
| A07 | reclaim_only_old、M4_nonempty | 切换两次 import，旧缓存可回收，复验失败保留原上下文，原生依赖不重复 |
| A08 | archive_red | 归档删除原文件后，历史 observation 仍能查库，错误摘要拒绝 |
| A09 | lossless_zstd | 解压后的字节完全一致 |
| A10 | cutoff_excludes、three_workers | 草稿 helper 不进源码，未封存快照冷构建通过，修改后拒绝 |
| A11 | pause_on_low_disk | 低磁盘时没有新派发，释放后原配置重开 |
| A12 | queries_and_structured_yield | 两个检索入口、候选命题及阻塞 ID 落盘 |
| A13 | unreachable_helpers | 无法到达已证目标的依赖不计入有效消费 |
| A14 | volume | 25,000 个查询和 200,000 条候选写入及计数，查询夹具低于 100 MiB。该阈值不涵盖其他表或原始文件 |
| A15 | changed_runtime | 运行源码变化拒绝恢复，原身份可恢复 |

## 本次验收复现入口

```bash
python3 -m unittest regen.tests.management.test_experiment regen.tests.management.test_recovery_boundaries regen.tests.management.test_pipeline regen.tests.management.test_management_deterministic \
  regen.tests.construction.test_theory_construction.TheoryConstructionDeterministicTests regen.tests.library.test_proof_library_and_harness.ProofLibraryDeterministicAndHarnessHealthTests \
  regen.tests.checker.test_checker_core_primitives regen.tests.checker.test_severe_bug_fixes regen.tests.planning.test_initial_planning.InitialPlanningDeterministicTests

python3 -m unittest -v \
  regen.tests.management.test_management_live_isabelle.ManagementLive.test_A06_A10_three_workers_two_slots_and_partial_audit \
  regen.tests.management.test_management_live_isabelle.ManagementLive.test_live_M0_M2_planning_bundle_single_vs_dual_slot_and_no_nested_deadlock \
  regen.tests.management.test_management_live_isabelle.ManagementLive.test_live_M4_nonempty_consumer_import_reverification_rollback_and_dedup

# 使用新的输出目录和预备好的 Intervaltree 数据，不调用模型
bash examples/intervaltree.sh "$INTERVALTREE_DATASET" "$OUT"
python3 -m regen audit-cutoff "$OUT/run" --snapshot "$OUT/run/snapshots/segment-0001" --dataset "$OUT/dataset"
python3 -m regen analyze "$OUT/run" --output "$OUT/analysis"
python3 -m regen analyze "$OUT/run" --output "$OUT/repeat"
diff -qr "$OUT/analysis" "$OUT/repeat"
```

A07 还包括 cold_cache_restore_and_failure，验证挂起缓存驱逐后重建失败保留标记、成功后清除标记。A02 测试还逐个解析 status --theories、--checkers、--library、--storage 的 JSON 并检查退出码。

真实 Refine 测试使用准备好的 Semantic_Base 上的小型合成声明。三 Worker 测试直接驱动三个 Theory 会话，单槽与双槽对照使用真实 Socket 工具。性能测试应避免与大型并行构建争用磁盘。不要在恢复测试期间编辑 regen/。

## 本次离线样本

2026-12-14 的 Intervaltree 样本位于本地 reports/interval-segments-1797255842/。3 个目标通过独立构建，运行目录约 6.0 MiB，不含外部基础 heap、数据和规划目录。health.csv 记录正常关闭、零丢失。查询压力夹具占 15,065,088 字节。数据来自本机单次测量，不作为长期增长上限。该样本冻结后更新了 status 命令及测试，使用现有分析器只读查看即可。

后续独立实验工作包括 Codex/Vero 协议适配、跨方法 compare、人工证明配对和论文图表。生成器未实现自动否证。费用观测粒度为客户端实际交付的 turn.completed，不能据此推算轮内单条证明的精确费用。
