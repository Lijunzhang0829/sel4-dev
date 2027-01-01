# 规划策略的离线筛选与恢复验证

Refine Planning 短测与正式实验统一使用 **4 个 Isabelle 槽**。从零启动沿用 pm-cost 的 auto 配置并核验容器解析结果，分叉测试核验检查点。实际槽数不一致时拒绝启动。正式基线完整记录保留在 `reports/proofmason-refine-cost-a6-auto-8h-20261229-001`。历史 5 槽试验不用于估算规划增益。


从仓库根目录运行。只读取可信本地实验数据。输出仅留在内部实验目录。

```bash
python3 -B -m internal.pm_fork.planning_screen \
  reports/codex-refine-shared-v5-a6-c5-8h-20261229-001 \
  reports/proofmason-refine-cost-a6-auto-8h-20261229-001 \
  >reports/pm-internal/planning-screen.json
python3 -B -m internal.pm_fork.bench reports/pm-internal/iter-144 --current \
  --driver internal/pm_fork/planning_driver.py >reports/pm-internal/planning-bench.json
```

首个脚本在第 30 到 240 分钟每半小时回放选集哈希链、显式 need/unneed、
已记录的 Probe 和提交、Job 排队与完成。按全局候选排序，默认每次取 6 个位置。
排除已采纳目标和在途 Job 的目标。未复现任意时刻的会话、资源、候选正文或真实分工。
tasks 使用任务板排序键，ready 把仍缺显式请求的目标后移。fresh 从 tasks 排除已记录
Probe 或提交，breadth 对同一候选池按与其他组共享的词项所覆盖的组数排序，
词项频数限制为 2 到 12。确定性分组中的单目标进入观察池，排序时各自视为独立组。
这项代理实验没有运行 Agent 规划器。没有记录的探索可能已经发生。

最终归档只用于评分。ready 指最终证明直接导入的目标版本已全部可用，含无依赖目标。
multi 指在最终图中被当时至少两个尚未完成的目标直接导入。指标按推荐位置计数，
同一目标可重复，distinct 单列去重数。不能从记录推断更换顺序后的验证结果或耗时。
第二个脚本在同一只读快照上分别调用两版 Board.tasks，排除在途目标，对比每位
角色前四条和过滤未满足显式请求后的前四条。ready 不保证正式验证能通过。

## L1 按时刻检查候选

```bash
base=reports/pm-internal
run=proofmason-refine-knowledge-a6-auto-8h-20261228-001
python3 -B -m internal.pm_fork project "reports/$run" --at 02:10:11 --planning
```

按累计活跃秒读取未完成或已完成的 ProofMason 归档。只需该时刻以前的事务及其原始
manifest、看板事件、计量和时间线。核对历史选集后输出四个全局候选列表和剩余单目标池。
这个入口不会读取最终图进行评分。它不重演 Agent 的思考或操作，也不会生成可启动分支。

## L2 从暂停点建立同版本对照

保持上述变量，使用新的私有目录名。下列命令不启动模型。

```bash
name=plan-ab-01
pair="$base/$name"
python3 -B -m internal.pm_fork pair "$base/snapshots" "$pair" \
  --run "$run" --at 02:10:11 --context recorded --duration 1800 \
  --hot-cache "$base/heaps" --planning
python3 -B -m internal.pm_fork.bench "$pair" --driver internal/pm_fork/planning_driver.py
python3 -B -m internal.pm_fork.launch "$pair/$name-baseline" --preflight
python3 -B -m internal.pm_fork.launch "$pair/$name-candidate" --preflight
```

普通 pair 保持 frozen/current。加 --planning 后双方都使用 current，核对快照、选集、
板、任务和会话摘要、检查器、镜像、资源、缓存与预算。允许的工具差异仅有候选组的
task/CONTINUE.txt、task/replan.json 和 task/replan.py。分支清单绑定三者哈希。
双方附加相同的自动路由说明，候选组另附规划指令。bench 会调用各角色的交接脚本。
修改代码后重新分叉。只读 bench 不代表模型已执行或采纳了建议。

### 渐进规划 v4

用全部固定声明初始化可跨检查点复现的逻辑 Theory，包含已完成成员作为参照。
相同上下文、不同名字且组内任意一对加权相似度至少 0.65，最多四项。
单项进入待定池。组数由证据决定，不按角色数强拆。读取任务时，待定项若与唯一
种子组存在显式需求关系，且上下文、名字和容量允许，可建议归入该组。
两个只有彼此相连的待定项可自成新组。唯一关联已验证且尚未分组的 Provider 时，也可与其暂时配对。忽略已完成消费者的旧需求。
需求撤回后重算，避免通过暂定归属扩散。多个目标争最后一个位置时，先比较依赖就绪、请求数量、已验证依赖数量，最后按 ID 决定。
保留现有文件、所有权、草稿、选集、任务和协作记录，不改 board.theory_of 或实际 imports。

每个角色运行 `python3 -IB /task/replan.py WORKER --record`，协调者通过续跑消息转达。
读锁内取得一致快照。排除其他角色、已完成及排队和执行中的目标。实际操作前仍需复查。
省略 --record 可用于断网只读 bench。记录写入 work/state/refine/planning.jsonl。
每条记录包含角色、时间、选集大小、队列压力和两份建议，代表脚本产生输出。
不能据此断言模型已经阅读。没有调用就不会自动推进建议。

* complete 从没有已知缺失依赖的目标中最多选择四个，按停滞信号、被请求次数、就绪依赖数、
  已验证同组数量、ID 排序。队列压力只记录，不再缩短列表。
* explore 在其余目标中优先选未停滞、未尝试、被请求多、缺失依赖少的项。
  同分时按选集规模分段轮换，每个组最多一项，共至多四项。
* 三次连续 Probe 错误或超时、已探索但仍有显式阻塞、主动报告延后，均会暂时降权。
  错误次数只是停滞的代理指标。显式缺失项变化或 Provider 提交会重置相关信号。
  下次刷新可以附加 `--skip TARGET --reason blocked|stalled|alternative` 报告延后。
* 领取新任务、交接、依赖变化或停滞时按需运行。首次读取历史时间线，后续按偏移增量读取。
  排序输入相同时复用角色缓存。传入 `--since VERSION` 可抑制相同输出。
  刷新由 Agent 触发，记录完整建议、cache_hit、skip、reason 和角色 Probe 统计。

`pair --planning` 在两个新分支启用 `internal_route=auto-v4`。在监督器启动后，每个配置的原生槽对应一个队列 Worker。Worker 空闲时不占 Isabelle 槽。
每次模型调用期间监督器检查子进程存活，退出后补齐，按编号的文件锁防止重复领取。
中断前残留的 running 任务仍需通过原有任务锁重新领取。Agent 无需启动或停止 Worker。
日志中的 queue_worker_ready 表示该编号已拿到租约，job_claimed 才表示已领取任务。
旧分支没有 internal_queue_workers 时沿用原启动方式。新 submit 请求记录
requested_route 和实际 auto，统一交给自动路由。原检查点积压任务不改写。
受管 Resident 等待达到 90 秒且闭包小于 30 时，如果常规准入未通过，路由可向
native-gate 请求回收已确认空闲的受管 Probe。原生准入和代次锁仍然检查实际资源。
当多槽且 Resident 已持有服务锁时，小型排队 Cold Check 使用独立的空闲回收请求，
不冻结 Probe 分发。路由和 Manager 都要求 loaded 匹配当前代次，加载后至少 30 秒且
距离最近请求至少 10 秒，仍有需求时保留能处理请求的通道。单槽独占交接允许新就绪通道
在前两秒分发首个请求。路由改进同样适用于普通受管运行。两组共用路由，因而只能测量额外规划建议的增量作用。

#### 历史决策回放

```bash
python3 -B -m internal.pm_fork.advice_replay "$old_candidate" "$pair/$name-candidate"
```

输入为有规划日志的历史分支和同一检查点的新候选分支。逐次核对选集哈希链、
成功检查、规划时选集大小和未完成任务数。比较同一角色下次刷新前首个带目标的
Probe 或正式提交。前五项按 complete 后接 explore 截取，批量动作任一目标匹配即记一次。
旧动作由旧策略产生，不能据此推断新策略在线采纳率和新增通过数。

仅支持当前 ProofMason，禁用于 Basic、Codex 和冻结引擎。
历史 v2 使用 0.25，独立生成初始计划时可用 `--min-similarity 0.25` 复现旧分组。

### 图约束与提前发布

每个 Spec 仍独立生成 Goal 文件，验证并接受后立即进入选集与 Proof Library。
逻辑组内成员完成度不参与查库、正式导入、验证、提交或构建准入。
草稿不能作为已验证证明导入。逻辑分组不产生物理 imports。

`regen/v5/work/theory_graph.py` 把已验证的 imports、Library 及其前置依赖、
未完成消费者的 need 合并成一张图。忽略已验证消费者的过期请求。
已归组的 Spec 收缩为组节点，未分配目标和 Library 保留独立节点。
拓扑检查覆盖任意长度的环。显式 regroup 在锁内校验，失败时原分配不变。
新增边使旧组失效时，任务板读取时返回拆分后的视图，下一次写入时保存。
恢复分支的建议只改内存中的映射。replan.json 中 groups 是种子，initial_placement
是分叉时已校验的建议，后续每次查询按当前输入重算。
原始请求自己成环时，保留完整需求，隔离发现的环上目标及其关联边并记录 spec_cycle。
隔离仅作用于规划视图，不能解除真实的依赖阻塞。

### v3 快速验证

```bash
python3 -B -m internal.pm_fork.graph_screen \
  reports/codex-refine-shared-v5-a6-c5-8h-20261229-001 \
  reports/proofmason-refine-cost-a6-auto-8h-20261229-001 \
  reports/proofmason-refine-collab-a6-auto-8h-20261228-001 \
  reports/proofmason-refine-reuse-a6-auto-8h-20261226-001
python3 -B -m unittest discover -s internal/pm_fork -t .
python3 -B -m unittest discover -s regen/v5 -t .
```

|归档|状态变化|原始需求环时点|拆分时点|拒绝归组尝试|引用未完成组中成员的边|
|---|---:|---:|---:|---:|---:|
|Codex shared|400|0|315|96|13|
|PM cost|288|5|0|0|4|
|PM collab|293|0|0|8|8|
|PM reuse|281|0|0|7|6|

逐笔核对 selection_committed、need 和 unneed。重复时点会重复计数。
Codex 的 315 个拆分时点来自持续存在的 c0226 → Library → c0201 路径，
不能按 315 个独立冲突解读。四轮均得到原始截止选集，每轮 287 项。
提前引用按历史提交当时的逻辑分组重建，包含同批可见的依赖。
这些数据只验证调度约束，不能证明吞吐量提高。
v3 的 progressive_screen 同步使用当时已验证的导入图和共享库。
32 个时点上，0.65 和 0.25 的完成队列分别有 74/191 和 76/191 个位置满足
历史最终直接依赖条件。0.65 的目标是提高初始归组置信度，未观察到排序就绪率优势。
下文 v2 数字来自修改前的脚本。
断网检查点 pm-prog-v3-library-1230 的候选组恢复 44.955 秒，
保留 144 项选集、48 份草稿。6 个角色通过只读建议检查。
同一角色重查并带上版本时，样例 JSON 由 603 字节减至 58 字节。

### 重现离线筛选和配对分析

```bash
python3 -B -m internal.pm_fork.progressive_screen \
  reports/codex-refine-shared-v5-a6-c5-8h-20261229-001 \
  reports/proofmason-refine-cost-a6-auto-8h-20261229-001 \
  reports/proofmason-refine-collab-a6-auto-8h-20261228-001 \
  reports/proofmason-refine-reuse-a6-auto-8h-20261226-001
# 两组在线实验结束后
python3 -B -m internal.pm_fork.planning_outcome "$pair"
```

L0 输出每个相似度阈值对应的多成员组数、覆盖数、关联对数和总对数。
直接引用或共享直接依赖均算关联。L1 各行依次是策略、实际位置数、最终直接依赖版本
就绪数、至少两个未完成消费者的目标位置数、去重目标数和历史困难交集覆盖数。
按全局宽度六筛选，不模拟角色和槽压力。最终图和困难标签仅用于事后评分。

配对分析用时间线重建分叉时的在途目标集合，全程单列该集合，即使其后重新提交。
outside 为名单外新增，tried 只计带逻辑目标的 Probe 或正式提交。Probe 优先读取 logical_target，仅旧格式缺字段时回退 target_ids。按角色和时间顺序匹配
建议之后的动作，同一目标可以先后出现在两类建议中。不能将两类结果相加或推断因果。
计量仅统计窗口内有回执的响应，保留原始不完整标记的含义。

## 独立验证恢复

```bash
stage="$base/plan-check-01"
python3 -B -m internal.pm_fork fork "$base/snapshots" "$stage" \
  --run "$run" --at 02:10:11 --context recorded --duration 1800 \
  --hot-cache "$base/heaps" --planning
python3 -B -m internal.pm_fork.launch "$stage" --prewarm
docker wait plan-check-01
python3 -B -m internal.pm_fork.continuity "$base/snapshots" "reports/$run" "$stage"
```

预热消耗一次性分支。recorded 只恢复原来常驻的依赖闭包和记录的前缀，完整选集仍在磁盘。
全量加载使用 --context full，缓存范围不同。预算包含重建时间。真实续跑需要未启动分支、
单独的模型授权与凭据，详见 [快照工具](README.md)。中期快照只能验证中途调整。
新初始规划和 Basic 需从干净环境开始。快照、缓存、分支和真实实验输出均不得提交。

## Refine 配对试验记录，2026-12-30

历史分支和临时日志已清理，见[保留结果](../../docs/pm-v5/head-planning/retained-results.json)。
离线及在线输入均来自上文所列归档。不要将已使用的分支用于第二次启动。

### 筛选

L0 在 287 项上，阈值 0.25 得到 78 组 212 项，75 项待定。提高到 0.45 后
52 组 123 项。四份历史证明中，组内有直接或共享依赖的配对从 500/832
提高到 285/384。四份归档共用同一批目标，配对有重复。

L1 共 32 个时点。下表按有推荐的位置计数，未就绪或在途目标可能导致列表不足六项。

|全局顺序|最终直接依赖已就绪|尚有至少两名消费者|
|---|---:|---:|
|原任务顺序|62/192|128/192|
|先排无显式阻塞|74/192|116/192|
|完成队列 0.25|75/191|121/191|
|完成队列 0.45|75/191|121/191|

后两种阈值就绪数相同，因此选择覆盖更广的 0.25。
收益大部分可由显式阻塞过滤解释。四份归档的完成队列分别覆盖 7、4、5、3 个
历史困难目标，探索队列分别覆盖 6、7、2、2 个，未观察到稳定优势。
未提交优先的变体在这批窗口没有改变探索队列的上述覆盖数。
这些观测不代表会得到相同证明或相同执行时间。

### 真实续跑

同一快照 `5cc06ee3f41608374c906f56ce4d369bf22d5c5485f7dc4ef8f5af7c604c81c2`，
活跃秒 7811 至 9611，按基线、候选顺序执行。每组 6 个 Agent 上限、4 槽、34 GiB，
gpt-6.3-astra medium。断网重建 43 秒。恢复选集 144 项，其中常驻 15 项，恢复 88 条
Probe 前缀。143 项未完成中有 103 项分布在 45 个种子组，40 项待定。
原有 14 个在途 Job 涉及 25 项。工作目录工具差异为空。

|指标|原策略|渐进建议|
|---|---:|---:|
|恢复计费秒数|45|49|
|截止选集|186|215|
|新增，其中原在途目标|42 中 19|71 中 25|
|原在途名单外尝试 / 通过|73 / 23|73 / 46|
|名单外产生新增的事务数 / 最大单批|15 / 3|26 / 9|
|历史困难交集尝试 / 通过|2 / 0|2 / 0|
|历史高 Probe 名单外尝试 / 通过|9 / 2|9 / 2|
|历史尾部尝试 / 通过|3 / 0|2 / 0|
|Resident / cold 路由事件|21 / 6|38 / 3|
|Probe 启动 / 不可用|199 / 45|343 / 11|
|Probe 累计等待秒|689|2741|
|Resident 排队延后事件|569|944|
|记录输入 / 缓存输入|213319329 / 211766084|209884668 / 209006063|
|记录输出|236620|234023|

两组新增重合 38 项，名单外重合 19 项。两组高 Probe 通过均为 c0047 和 c0085。
候选多通过 29 项，其中 6 项来自在途名单，23 项来自名单外。最大批次分别剔除后
名单外仍为 20 对 37。两组同 ID 且检查通过的 11 个 Job 累计执行 879.043 和
701.199 秒。相同 Job 也可能因执行时上下文、队列和机器状态而耗时不同。
这些秒数有重叠，不能直接从预算扣除。单次顺序运行无法分离这些因素。

233 次记录全部处在压力模式，118 次与同角色上次建议完全相同。
如仅返回 unchanged，估算可少返回 76077 / 152109 字节，未计命令和日志开销。
候选组 46 项名单外新增中，20 项有同角色建议后尝试记录，其中 19 项的建议早于
本窗口可见的首次尝试。无法确认采纳动机。仅 c0013、c0094、c0163 出现在
动态归组建议中。例如 c0094 被建议归入包含 c0065 的组，最终确实导入 c0065。
不能据此把整体差异归于动态分组。

两组均按时停止，选集事务哈希链与截止文件完全匹配。均有计量不完整告警，
log_integrity 为 review。基线结束时 Pure 普通读取和原清单不符，磁盘直读与清单
一致，缓存相差 4 字节。仅释放该文件的缓存页后重新读取通过，候选组启动前完整
预检通过，结束清单无差异。缓存异常原因和发生时点未知。未独立冷构建。
该试验仅支持继续保留可选建议模式。下一轮应隔离共享 Heap、固定检查服务起点，
比较仅过滤阻塞与渐进规划，并按每个角色的建议变化刷新。困难目标须另设更晚的分叉。
