# 历史证明中可复核的引理换用

在 `proofmason-refine-reuse-a6-auto-8h-20261226-001` 的 287 个验收目标中，**6 个目标（2.1%）**在报错的同一步只换了一个事实名，重试越过原失败位置，提交前又有保留此改动的 Probe 返回 `finished`，最终验收代码沿用该改动。[高探索组](../reuse-audit/historical_groups.json)为 3/29（10.3%），其中核心组为 3/10（30%）。三组重叠。六例都换用了基础库中的另一个事实，涉及五对不同名称。这个比率描述存档中可核查的改动，不能估计两个成功证明可以互换的比例。

## 什么情况下能观察到换用

| 按不同目标计 | 全部 287 | 高探索 29 | 核心 10 |
|---|---:|---:|---:|
| 有 Proof 或 Helper Probe | 248 | 28 | 10 |
| 验收版提交前有已执行正文能对齐同一声明 | 240 | 28 | 10 |
| 同一声明中的外部引用集合有删有增 | 84 | 22 | 8 |
| 能对齐到含外部引用的原生失败命令 | 104 | 26 | 9 |
| 该失败命令的外部引用有删有增 | 30 | 14 | 7 |
| 同一步只换一个名称，后续越过该步，验收版保留 | 6 | 3 | 3 |
| 上一行中，整次重试输入只改一个名称 | 4 | 3 | 3 |
| 整次输入只改一个名称，且该次直接返回 `finished` | 1 | 1 | 1 |

第三行对比整条声明，第四行起对比报错位置，二者是不同统计口径。整条声明内可能仍在其他位置使用旧事实。按失败命令计，496 次可比较且带外部引用的错误中有 6 次符合单一换用，约 1.2%。高探索和核心组为 3/302 和 3/212。按含这类错误的目标计则为 6/104、3/26、3/9。一个目标可有多次失败，困难组也有更多机会留下痕迹。

## 失败后查到了什么

时间从原失败 Probe 结束算起，按同一线程、同一逻辑目标的单调时钟计秒。下表中“第几次”是该线程在验收版提交前、正文已开始的 Proof 或 Helper Probe 中出错的序号和总数。“重试”取从原始输入开头到这条命令末尾只换一个名称的首次重试，允许之后有其他修改。行号链接指向最终理论。[逐例证据](history-pairs.csv)另存命题、命令、失败行、重试结果、查询、尝试和提交标识。

| 目标与声明 | 第几次 | 旧名 → 新名 | 对应查询结束 | 重试结束与结果 | 首次保留该步且 `finished` |
|---|---:|---|---|---|---:|
| [c0080 bqi_abs](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/cutoff/repo/Goal_c0080.thy#L1228) | 44/49 | `hoare_vcg_conj_lift` → `hoare_conjI` | `thm` +7.1 | +14.6 完成 | +14.6 |
| [c0083 delta_run_up](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/cutoff/repo/Goal_c0083.thy#L729) | 79/103 | `shiftl_t2n` → `shiftL_nat` | `find_theorems` +10.2 | +16.1 停在 316 行，原为 310 | +22.6 |
| [c0197 delta_pt_base](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/cutoff/repo/Goal_c0197.thy#L351) | 34/78 | `conjunct1` → `conjunct2` | 未见 | +19.4 停在 67 行，原为 64 | +54.8 |
| [c0026 entry_corres](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/cutoff/repo/Goal_c0026.thy#L132) | 53/56 | `AInvs.akernel_invs` → `AInvs.akernel_invs_det_ext` | `find_theorems` +62.8 | +75.9 停在 142 行，原为 139 | +92.4 |
| [c0045 cs_thread_valid'](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/cutoff/repo/Goal_c0045.thy#L29) | 3/5 | `capUntypedPtr_def` → `Retype_H.capUntypedPtr_def` | `find_theorems` +4.2 | +16.2 完成，另改后文 | +16.2 |
| [c0165 main_ut_full](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/cutoff/repo/Goal_c0165.thy#L16) | 1/4 | `shiftl_t2n` → `shiftL_nat` | `find_theorems` +4.8 | +41.0 停在 53 行，原为 16，另改后文 | +77.0 |

六例的首次匹配重试都是该线程为该目标执行的 Proof 或 Helper 正文里第一次可见新名称。五例在原失败与该次重试之间有成功查询。四例 `find_theorems` 在输出中返回了新名称。一例 `thm` 的输入已点名两条规则，能确认比较了内容，不能据此定位最早知晓名称的时刻。所有六次重试的尝试 ID 均与原失败不同。同一尝试内的观察窗口会遗漏它们。查询记录不覆盖浏览文件、私下交流、先前目标中形成的知识或所有别名。

* **c0080** 的协助者 beta 要在同一前提 `einvs` 下证明两个后件。[初次失败](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/work/state/probe/13cbfb2ebb0d4e1aa6e663ff34d67f89/diagnostic.log)后，[并排查询](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/work/state/probe/45385d31c0684f23a967748af15a564b/diagnostic.log)显示旧规则要求合取前提，新规则允许共用同一前提。只换这一条规则，[重试完成](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/work/state/probe/2078963528114dbab3b9b411a57c826b/diagnostic.log)，main 的验收版本保留该步。
* **c0083** 的 [剩余子目标](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/work/state/probe/ff98a204f8dd49c1967950818f7ba01f/diagnostic.log) 为 `shiftL (Suc 0) pageBits = 2 ^ pageBits`。先加 `pageBits_def` 仍失败，随后 [按自然数类型检索](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/work/state/probe/3a79ff3b09224563853be2d312587930/diagnostic.log) 找到 `shiftL_nat`。它针对 `shiftL`，旧事实针对字移位 `<<`。局部声明里不再用旧事实，但目标的其他声明仍然使用它。
* **c0197** 保留了 `is_aligned_add_helper[OF A]`，只改为取合取式的第二项。若只关心领域引理，应将该逻辑规则单独看待。**c0045** 更正了 Arch 和全局定义的选择。返回 `finished` 的草稿里该引理以 `done` 闭合，后面另一条声明仍含 `oops`。Probe 状态只记录该脚本执行结果，验收证据来自最终选集。

## 生成引理的证据范围

[声明层差分](history-declarations.csv)的 415 条记录中，只有 c0065 的一条记录同时删去和增加了生成名。[旧 Probe](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/work/state/probe/0cf716d73dbc438f9d73e6198b01ac1c/input) 第 7 行曾用 `corres_split[OF getObject_TCB_corres,…]`，失败实际发生在第 13 行。约 45 秒后的 [新草稿](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/work/state/probe/e75a0a51c866495d8e150a6d41d50e62/input) 改为取出一对线程对象，用 [gamma_tcb_rel](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/cutoff/repo/Goal_c0065.thy#L32) 得到两个等式和关系。约 176 秒后 [Probe 完成](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/work/state/probe/87ebf0f2b2374050ae84ebf48b114c7a/diagnostic.log)。二者都由 [c0010](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/log/cutoff/repo/Goal_c0010.thy#L37) 提供，主定理自身也调用该辅助引理。导入记录 `b1cb820509824f3fa65a91ef71422364` 仍写主定理名。这是一例整体策略改变，缺少同一步替换的证据。

4,270 次 Proof 或 Helper Probe 中，1,024 次记录了非空依赖闭包，核心组只有 55/1,301。在含外部引用且可对齐的失败命令中，能识别已生成引理的有 16 次，高探索组只有 1 次，核心组 0 次。这 16 次中未发现单名替换。手写上下文、假设和内联片段可能掩盖来源，不能据此断言生成引理从未被替换。

[正式提交](history-submissions.csv)另行核查。204 个批次中，19 个目标各有一次较早提交，其中 16 个提交内容有变化。同一声明里首个不同的证明命令没有仅换一个外部事实的案例。c0167 将同一本地引理从 `gj_run` 改名为 `gj_run_after`，c0032 原样移动辅助代码到共享库，c0192 和 c0200 原样移回。批次失败也不能推断其中每个目标都执行失败。

## 复现与边界

从仓库根目录运行 `python3 -B docs/pm-v5/substitution/history.py`。可用 `--stage`、`--index`、`--out` 覆盖归档、基础事实 SQLite 文件和输出目录。脚本核对历史分组、时间线、[基础索引摘要](../query-lifecycle/replay-summary.json)、原始请求指纹、提交内容和验收版本。输出含 [统计](history-summary.json)、[失败命令差分](history-commands.csv) 和上述逐例表。未运行新模型或 Isabelle 检查。

* 按逻辑目标对接收前的 Probe 和最终 `aux`、`proof` 两个字段做匹配。3,801 次在验收版提交前结束且已执行正文，3,157 次有同名且声明和显式前提词法相同的片段。剔除注释、折叠空白，仅在识别事实名时遮蔽引号及 cartouche。基础库按同环境 Arch 索引合并别名，生成名限制在可见导入闭包中能唯一归属的声明。相同拼写在两边出现时不因导入记录不同计为增删。
* 声明差分可以包含尚未执行的后文。[命令差分](history-commands.csv)另要求原生报错的命令名和行号唯一对应，自该声明起在这一步之前的命令均匹配。只换一个名称的六例均排除了未定义名，且分别找到了同一线程、同一目标、相同上下文哈希、原文从头至该命令仅该处不同的后续重试。旧命令与最终命令中所换的名称在索引中有不同的规范绑定。
* 这些对齐是保守的文本启发式，无法恢复完整的局部绑定、类型或自动证明依赖。单名改写的后继 Probe 提供原生执行证据，仍不证明两个事实等价、查询具有因果作用，或所引事实为内核必需。

