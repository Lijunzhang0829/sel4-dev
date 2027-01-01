# X86/Lowering 单 Agent 试验问题记录

机器 B，运行 `codex-lowering-basic-single-20261231-001`。以下时间为 UTC。

## 2026-12-31 18:07:37 UTC 暂停与独立重检

**v1 试验已手动停止，耗时 2 小时 55 分 31 秒，296/654（45.26%）。** [暂停快照](../../reports/pm-internal/lean-basic-v2-dev/tests/paused296/status.json)对应的全部 296 项已在空状态容器完成批检查、部分构建和导出一致性验证，见 [REPLAY_OK 296](../../reports/pm-internal/lean-basic-v2-dev/tests/paused296/v1-audit.log)。未完成全仓内核重放。容器已退出，保留会话与工作目录，没有保留热进程。原选集与日志哈希通过。此轮只用于数据和工具验证。

**v2-dev 离线反馈试验。** 保持目标声明、模块、工具链不变，使用独立测试目录，不回写原实验。

- x0206 按 dstSz 分类后再构造合取证明。x0538 将局部名称 join 改为 joinWords，按诊断删除未使用的 List.getElem?_eq_getElem。两项在新状态下[合并检查和部分构建通过](../../reports/pm-internal/lean-basic-v2-dev/tests/paused296/pair.log)。
- v2-dev 对未改动的 296 项选集[严格检查未通过](../../reports/pm-internal/lean-basic-v2-dev/tests/paused296/strict.log)。首处 x0004 去掉 BitVec.zeroExtend 与 BitVec.setWidth_setWidth_of_le 后[单项通过](../../reports/pm-internal/lean-basic-v2-dev/tests/paused296/x0004.log)。尚未逐个消除整份选集的警告。三项人工辅助修正不计入模型成绩。
- 现有证据支持先修正证明或补齐依赖。若相同环境下原始参考证明也无法重放，或目标类型、导入、命名空间与上游不一致，再排查数据建模。

## 2026-12-31 18:04:31 UTC 原实验复核

**v1 仍在运行，296/654（45.26%），较 17:28 增加 60 项。** 20 份批检查回执覆盖全部已选入内容，独立终验尚未执行。绑定检查通过，未见 OOM 或第二次 checker timeout。未更换 Harness。

- 超时批次拆分后已有 44/46 项选入。x0538 的候选在 join 处报语法错误，x0206 报应用类型不匹配。后续 5 批新增 96 项。v1 拆批缓解了阻塞，进度回执和断点续检仍只在 v2-dev 验证。
- 回执累计 106 条失败记录，涉及 79 个不同目标，53 个已选入，26 个仍未选入。75 条记录带警告，存在重复。x0181 已选入，x0331 仍未选入。
- 批回执出现的 4 个 sorryAx 目标中，x0320 仍依赖未选入的 x0319。进一步计入事件日志中可识别的 Probe 等输出，共 12 个不同 ID 曾触发依赖拒绝，其中 8 个已选入。其余为 x0199、x0221、x0225 和 x0320。该口径包含探索性尝试，不宜与批回执失败数相加。
- 仍需复核原选集警告、截止快照和独立重放。完整参考集通过不能替代对生成选集的审计。当前未发现新的模板或规约缺陷。

[逐项诊断](../../reports/pm-internal/lowering-issues/refresh.k4gQ3m/failures.tsv) · [选集 ID 和回执快照](../../reports/pm-internal/lowering-issues/refresh.k4gQ3m/data.json)

## 2026-12-31 17:29 UTC 独立开发副本验证

原运行继续使用冻结 v1。17:28:41 快照为 **236/654**，原 46 项中已有 36 项选入。原运行绑定和冻结目录哈希通过。没有向原选集写入离线结果。下方逐项状态表描述此前的 v1 观察，最新开发状态见本节。

机器 B 开发目录为 `/data/zljj/pm-basic-lean421/reports/pm-internal/lean-basic-v2-dev`。[使用说明](../../reports/pm-internal/lean-basic-v2-dev/README.md) · [源码指纹](../../reports/pm-internal/lean-basic-v2-dev/dev.sha256)。测试使用独立容器和候选副本，没有调用模型。版本尚未冻结。

| 复核项 | 实测结果 |
|---|---|
| 真实 200 + 46 对照 | [新算法配 v1 检查后端](../../reports/pm-internal/lean-basic-v2-dev/tests/parity.log)分组上限 12，失败后递归拆分。30 次合并尝试，608 秒内得到 41 项成功、5 项失败。失败 ID 为 x0026、x0194、x0206、x0538、x0609。另行禁用缓存重检 241 项成功，耗时不计入 608 秒。测试回调统计进度，落盘由独立 CLI 测试覆盖。原运行 1800 秒超时，后台负载和 CPU 权重不同，不能直接换算加速比 |
| 回执与恢复 | [SIGALRM 注入](../../reports/pm-internal/lean-basic-v2-dev/tests/timeout.final.log)验证保留首组回执、部分选入、停止 Resident 后续检，拒绝变更候选和冲突选集。[独立容器重启](../../reports/pm-internal/lean-basic-v2-dev/tests/persist.log)通过。需显式使用专属 PM_LEAN_STATE_DIR 和相同候选。未验证断电或恶意篡改 |
| 路径和查询 | pm 补齐 Lean 路径。[复现](../../reports/pm-internal/lean-basic-v2-dev/tests/repro.log)后对私有构造器错误明确回退到类型查询，保留原诊断和 query_complete=false，仍无法打印完整定义。[Probe 失败](../../reports/pm-internal/lean-basic-v2-dev/tests/query.final.log)提供 JSON 和非零退出码。调用方仍需检查管道状态 |
| 警告与审计 | [旧选集严格重检](../../reports/pm-internal/lean-basic-v2-dev/tests/real.log)因 CertMemAlu.lean 中未使用的 BitVec.zeroExtend 等警告被拒。旧证明不能直接转为 v2 成绩。部分检查过滤模板 sorry 警告，拒绝其他识别出的编译警告。完整构建保留严格开关和内核重放。[参考集](../../reports/pm-internal/lean-basic-v2-dev/tests/reference.log)通过 654 项和 13 模块重放 |
| 回归 | [5 项算法单测](../../reports/pm-internal/lean-basic-v2-dev/tests/unit.log)及 [CLI 回归](../../reports/pm-internal/lean-basic-v2-dev/tests/suite.log)通过。部署前仍需在统一配额下获取严格 v2 的真实生成结果 |

## 2026-12-31 16:56 UTC 更新

**已确认大批次超时，正在拆批重试。** 选集仍为 200/654。实验继续运行，未改动冻结版 Harness 或数据集。

| UTC | 日志证据 | 影响 |
|---|---|---|
| 16:25:44 至 16:55:44 左右 | item_184 在 Resident 第 2 通道提交 steps.json 的 46 项，使用 --partial。输出末尾为 error: checker timeout，stepso 为空，回执总数仍为 15 | 一次批次超时，未生成可供 accept 的回执。46 项均未直接选入，不能算作 46 项证明失败。外层命令末尾的 head 成功，掩盖了检查错误，退出码为 0 |
| 16:56 | item_211 报告超时，item_212 已提交 stepreg.json，22 个 ID 全部来自原批次 | 正在重试，尚未确认通过数。原选集不受影响。内存限制触发计数为 0，未见 OOM |

**原因与复测条件。** 冻结版 basic_cli.py 第 224、289 行对整个批命令设置默认 1800 秒超时。第 370–376 行逐项检查合并后的选集，第 405 行在循环结束后才写回执。因此 --partial 允许部分目标验证失败，但不保证超时后保留已检查项。生成过程中保持当前基线。下一版本优先评估分段回执与超时恢复，回归时验证前段可独立验收、旧选集回执仍会被拒绝，并确保管道不会掩盖错误。

## 2026-12-31 16:54:11 复核

**200/654 已选入，全部匹配通过回执，尚未独立终验。** 较 16:16 快照新增 22 项，其中 2 项是此前失败的 x0603、x0605，其余 20 项此前未出现在失败回执中。旧问题涉及的 19 个未选入目标还剩 17 个，新增 12 个失败目标，当前共 29 个未解决。15 份回执累计记录 98 次失败，涉及 73 个目标，44 个已在后续重试中选入。

[本次逐项索引](../../reports/pm-internal/lowering-issues/refresh.DAhIvI/failures.tsv) · [选集 ID、回执和诊断原文](../../reports/pm-internal/lowering-issues/refresh.DAhIvI/data.json)

## 2026-12-31 16:16:10 初始快照

选集为 **178/654**。14 份批检查回执中有 86 条失败项，涉及 61 个不同目标，其中 42 个在快照时已选入，19 个仍未选入。178 项的内容均匹配通过回执。未尝试的目标不计入失败。回执不覆盖未生成回执的失败命令，也不能替代独立终验。

[逐次诊断索引](../../reports/pm-internal/lowering-issues/failures.tsv) · [原始回执错误字段](../../reports/pm-internal/lowering-issues/receipt-errors.jsonl)。

## 逐项处理状态

下表中的 item 编号来自运行目录的 `log/events.jsonl`。只记录可观察结果，保留重复失败和重试。

| 问题与证据 | 状态及后续处理 |
|---|---|
| 容器没有 curl 和 ps，默认桥接网络预检未及时响应。item_13 无法运行 ps | **已绕过**。预检改用 Python，模型经受限转发连接。使用宿主机 docker top、stats 及 cgroup 采样。未给生成容器开放通用网络 |
| item_5 登录 shell 重置 PATH，首批找不到 lean。item_6 查找的默认 elan 目录不存在 | **本轮已恢复**。启动环境尚未修正。item_8–9 中 Codex 设置 /lean/bin 并重启 Resident，后续成功。下轮在与实际 Agent 相同的登录 shell 中预检，禁止只看管道末端退出码 |
| 宿主机满载，最初仅获约 2% 单核算力 | **已缓解**。15:14:08 将 CPU shares 从 32 调到 512，硬上限仍为 1 CPU 和 8 GiB。见 log/cpu-adjustment。下轮固定权重并记录后台负载 |
| item_104 读取 files/lemо 失败，末字符为西里尔字母 о。实际文件为 files/lemo | **已解决**。后续命令已使用正确路径。属于文件名误写 |
| item_113 对 X86.SepProp 做 #print 时 Lean 报私有构造器 _flat_ctor 未知，空输出继续传给 JSON 解析器导致 JSONDecodeError | **目标已通过，查询问题未关闭**。x0341 已选入。原始查询未见成功重试，私有构造器解析和管道错误处理仍待单独复现。先检查 Probe 返回码，再解析 JSON |
| 4 个目标因传递依赖含 sorryAx 被拒绝 | **已解决 3/4**。x0007、x0102、x0111 后续已选入。x0319 和 x0320 仍未选入。x0320 调用 x0319 的 eq_of_beqOp，需先证明该依赖或改写证明。保留公理检查 |
| 证明构造失败，包括未知常量或战术、类型不符、未解决目标、位向量重排、simp 无进展和可能的伪反例 | **部分解决**。x0603、x0605 已通过。x0181 尚未选入，曾使用未识别的 congrArg₂。没有据此修改规约或放宽验收 |
| 98 条失败记录中 71 条含警告，可能重复来自同一已选文件。x0331 的一条诊断只留下警告片段 | **待验证**。lean_inplace.py 的失败信息仅保留过滤后最后 5000 个字符。部分检查允许警告，完整构建会启用 -DwarningAsError=true。需在隔离副本区分占位符和生成证明警告，复核截断前的错误。含警告的记录数不能作为错误证明数 |
| 试验截止与审计 | **待截止后核对**。启动脚本等待容器退出后才复制选集，可能与宣告截止时间存在秒级差异。需核对事件时间、最终选入和 log/audit。部分选集仅作独立重检，完整 654 项才进行全量内核重放 |

## 数据和 Harness 复核

冻结清单与任务归档校验通过。654 个 ID 与参考声明完全对应，参考证明回填后 13 个模块均与原始源码哈希一致。参考集曾通过 13 模块内核重放。未发现需修改数据集的证据。若发现迁移或模板错误，保留本轮输入和结果，单独修订数据版本并重做模板、回填和正负例验证。

[基线冻结前的回归记录](../../reports/pm-internal/lean-qa.EcEVeY/README.md)覆盖已修复的并发超槽、Lean 4.21 Probe 下游复查缺口，以及辅助进程重复计数、独立提交测试误用依赖等测试问题。当前 4 槽仅约束共享同一状态的 Basic CLI。常驻服务空闲时仍占槽。热缓存完全命中与修改证明后的模块重检需分开统计。

## 2026-12-31 16:18 UTC 调度复核

机器 A 的 pm-head-eplus-1231-001 已停止，30 分钟生成预算用尽，选入 130/287。16 核、可用内存 33 GiB、工作盘剩余 29 GiB。可安排一轮 CISC-Kernel Single-Fixed，避免并行启动另一轮 Isabelle。沿用四槽，启动前核对模型额度及固定配置。历史 CISC 运行的 34 GiB 是容器上限，不能视为已预留的内存。机器 B 的 24 核负载约 48，可用内存 64 GiB，数据盘剩余 141 GiB。保留 Lowering，CRefine 继续暂停。

Refine 的 cost、collab、knowledge 三份 8 小时历史归档通过结果、截止选集、时间轴、完整性、环境清单和任务指纹预检，适合 RQ3/RQ4 离线预分析。20261224 的 v5-w3-c4-2h 归档未通过 cutoff/selected.json 核对，单独排除。以上资源为采样值。
