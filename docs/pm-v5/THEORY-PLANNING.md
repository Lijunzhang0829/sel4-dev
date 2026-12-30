# Repository-level Theory Planning

## 目的

先根据固定规约决定哪些声明适合放在一起，再把相关工作分给本轮可用的 Agent。
证明过程中发现的真实依赖决定最终文件边界。初始计划可以随新证据拆分。
切换 Agent、交接或暂停不会改变固定规约。

本版有两个入口。在线入口只影响初始归属和任务板提示，保留逐目标验收、失效传播与完整冷构建。
离线入口在已经通过构建的归档上生成多目标 Theory 样稿。要让样稿成为交付物，
必须重新检查所有受影响的证明和消费者，并更新逐目标回执与完整构建审计。

## 输入和规划

- 输入取自 v5 的去证明 benchmark。只取 ID、名称、原始声明和作用域。分组不读取
  历史 proofs、辅助引理、实际 imports、原始文件归属、Agent 数量或困难目标名单。
- 拆分标识符并保留整体词项，按逆文档频率加权，用余弦相似度排序。
  只有每对成员都过阈值、作用域逐项相同、短名互异且大小不超限时才合并。
  默认相似度 0.25，组大小上限 4。这是首轮试验参数，尚未寻优。
- 复用 schema v7 的完整覆盖检查。初始 suggested_imports 为空。
  相似度只描述相关性，未通过的声明没有证明效力。
- `pm plan` 计算原有领域分配，再按组大小和原属角色票数放置，优先控制负载。
  组数少于参与角色数时允许拆分所有权。任务转移保持原组标识。
  `board_plan` 记录计划哈希、组数和责任归属哈希，`pm tasks` 返回 planned_theory。
  所有权用于分工，不限制其他 Agent 协作。
- 预检时各组只导入固定父环境，使用现有 Isabelle 声明检查器，每个目标以
  `oops` 结束。分批检查的回执不提供证明覆盖。批次没有互相导入，
  因而也不检验跨文件的证明、命名或属性冲突。

## 使用

从工作树根目录执行。INPUT 指向制作阶段时使用的原始、已去证明的
repository-planning-input.json，DATASET 是带 checker-context.json 的相应数据集。
使用全新输出目录。最初两条命令不会启动模型。

```bash
python3 -B -m regen.v5 "$INPUT" "$BASE"
python3 -B -m regen.v5.theory_plan "$BASE/task/benchmark.json" "$PLAN" \
  --max-size 4 --min-similarity 0.25 --preflight-dataset "$DATASET" \
  --batch-size 12 --jobs 3 --threads 4 --memory-mb 10240
python3 -B -m regen.v5 "$INPUT" "$STAGE" --theory-plan "$PLAN"
```

上例最多三个独立预检容器，每个内存上限 10 GiB。默认单容器。
省略 `--preflight-dataset` 可仅生成静态草案。分工模式只读入可由冻结输入
重新生成的草案，并在阶段清单中绑定哈希。省略 `--theory-plan` 保持原流程。

## 历史回放

CX 和 PM 分别指向已完成的 Codex 与 ProofMason 运行目录。所有历史回放产物应放在运行容器挂载范围外。

```bash
python3 -B -m regen.v5.offline_reuse.theory_replay "$PLAN" "$OUT" "$CX" "$PM" \
  --controls 3 --render strict
PYTHONHASHSEED=0 python3 -B -m regen.v5.offline_reuse.theory_owners \
  "$PLAN" "$CX" "$PM" --workers 5 6
python3 -B -m unittest regen.v5.test_theory_plan
```

回放读取通过最终构建的 Theory 头，核对 benchmark 与归档文件哈希。
Library 保持独立，保留 Goal 和 Library 的全部显式依赖。
对每个候选分组优先尝试合并有直接导入的成员。每次都重建文件依赖图，
检查无环，并按原依赖的拓扑顺序排列文件内声明。对每个节点计算新可见的
上游节点集合，计入同文件前缀、外部导入闭包以及对下游消费者的影响。
超预算或成环时放弃该次合并。贪心结果依赖合并顺序，不保证最优。

- strict 要求零新增可见节点。即使导入闭包相同，Isabelle 的上下文、名称解析和属性仍可能改变。
- bounded 每个节点最多多看到 4 个原图节点，包含 Library。该值是敏感性分析参数。
- acyclic 只要求文件依赖图无环。
- serial_path 是每个原图节点耗时假定为 1、每个文件内串行、文件完成后才发布的最长路径。
  它无法预测真实墙钟时间。file_edges 统计去重后的文件边，排除固定父环境。
- control 保持相同的组大小分布和上下文，按固定种子打乱兼容目标。

## Refine ARM 离线结果

输入 SHA-256 为 `0041459ac815ae5a604a79659109c180af18bc62a200326efaf225b8b40184e6`。
两份归档分别为 `codex-refine-shared-v5-a6-c5-8h-20261229-001` 和
`proofmason-refine-cost-a6-auto-8h-20261229-001`。

初始 153 组，含 75 个单目标、40 个双目标、20 个三目标和 18 个四目标组。
两份历史图都不允许直接合并为这 153 个文件。
例如组 A 包含 c0006、c0051、c0113，组 B 包含 c0009、c0092、c0259。
c0051 导入 c0259，而 c0092 导入 c0006，合并后 A 和 B 互相导入。

| 归档 | 约束 | Goal 文件 | 文件内直接边 | 跨文件边 | 最长路径 | 最大新增可见节点 |
|---|---|---:|---:|---:|---:|---:|
| Codex | 单目标 | 287 | 0 | 855 | 30 | 0 |
| Codex | strict | 272 | 15 | 829 | 30 | 0 |
| Codex | bounded | 234 | 34 | 783 | 33 | 4 |
| Codex | acyclic | 167 | 74 | 658 | 61 | 192 |
| ProofMason | 单目标 | 287 | 0 | 745 | 30 | 0 |
| ProofMason | strict | 276 | 11 | 725 | 30 | 0 |
| ProofMason | bounded | 237 | 31 | 665 | 33 | 4 |
| ProofMason | acyclic | 160 | 88 | 533 | 68 | 160 |

另有 30 和 6 个 Library 文件。三个打乱对照在 bounded 下分别仅内化 0、2、0
与 2、2、0 条直接边。历史图来自单目标模式，分组后 Agent 的行为可能改变。
上述数字只说明存在结构上的聚集，无法推出实际速度、Token 收益或因果关系。

两份历史图最后 7 个目标对应相同的两个候选组。严格限制时，
c0080、c0128、c0026 可按这个顺序成组。另一组的 c0036、c0068、c0126、c0183
在严格模式下各自独立。放宽至 4 后 c0068、c0126、c0183 可以同组，c0036 仍独立。

以固定 6 个角色重新分配，原分配拆散 36 个候选组，新分配拆散 0 个。
Codex 的同角色直接 Goal 导入从 258/675 降到 246/675，ProofMason 从 213/714
升到 228/714。两者变化方向相反，仍需保留原分配作为对照。


## 原生检查范围

本次用同一份计划在 3 个容器中分 13 批预检，共检查 153 个 Theory 的 287 条固定声明。
所有批次通过，约 435 秒。此前单批预检因垃圾回收时间上升，在约 344 秒时主动中断。
预检成本单列，不能从生成时间推断端到端净收益。

从 strict 样稿中另外选取两组完整证明，在隔离的 Semantic_Base 中用
Isabelle process 原生加载、保留各自完整作用域，关闭 quick_and_dirty 和并行证明。

| 历史输入 | 合并文件 | 声明顺序 | 结果 |
|---|---|---|---|
| Codex | Bundle_c0029 | c0067 → c0029 | 通过，含两个外部依赖文件 |
| ProofMason | Bundle_c0089 | c0089 → c0224 | 通过，无外部 Goal 依赖 |

只验证了这两组和必要的前置文件。全仓多目标构建、原有消费者重放和新一轮在线生成均未执行。
正式接入文件级发布时，还需绑定组内顺序、每个声明的可见前缀、提供者版本以及分组变更后的失效范围。

## Agent 初始规划与在线修订

已有的 `regen plan` 负责在去证明输入上产生 Agent 规划。将其含有
`bundle/` 和 `plan-summary.json` 的输出目录作为 AGENT_PLAN。在同一次
prepare 中，`--agent-plan` 和可复算的词项分组 `--theory-plan` 只能选一个。
两者都省略时仍走原来的分工。

```bash
python3 -B -m regen.v5 "$INPUT" "$STAGE" --agent-plan "$AGENT_PLAN"
# 在新工作区内由协调者初始化分工
./pm plan main worker
./pm tasks worker
# 用 tasks 中的当前分组和另一个仍有成员的分组替换变量
./pm regroup worker "$TARGET" "$GROUP" --from "$OLD" --reason "$WHY"
./pm handoff worker --target "$TARGET"
```

导入校验计划哈希和逐文件投影，按 source_id 精确核对每项的名称、原声明、
作用域和基础环境导入名。只传递分组名、成员和顺序。历史草稿、自由文本理由、
候选导入和证明均不进入工作区。仅使用可信的去证明规划产物，内容哈希不证明
规划者没有读取答案。Agent 组可跨作用域，每个成员仍在自己的声明上下文中检查。

regroup 由当前负责人或 main 在板锁内操作。角色身份沿用 PM_AGENT 约定。
已采纳、排队、执行中、旧分组不匹配或缺少理由时拒绝。board.json 的 events
保留变更与原因，tasks 和 handoff 读取新分组。冻结计划文件不变。需要移交
所有权时另用 assign。此操作不重写 .thy 文件、不传递事实，也不自动重排其他工作。

离线接入检查使用 v4 的 479bc358 和 demand-8h-20261216 两份计划，均覆盖
287 个目标。六角色临时任务板分别得到 20 组、每人 45–50 项，11 组、每人
40–61 项。两者均验证 c0001 改组并读取交接结果。此检查没有运行模型或 Isabelle。
