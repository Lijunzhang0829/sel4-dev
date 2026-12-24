# ProofMason v5

本入口用于 Refine ARM 和 Isabelle Semantic_Base。旧版 `python3 -m regen` 的参数与恢复协议保持原样。v5 使用独立目录，不能接续 v4 的运行账本。

## 生成实验目录

从 Git 工作树根目录执行，输入为冻结的、已去除目标证明的规划数据或相同结构的 Refine benchmark。请使用全新输出目录。

```bash
python3 -m regen.v5 /path/to/dataset/repository-planning-input.json /path/to/new-stage
python3 -m unittest -v regen.v5.test_workflow
bash regen/v5/smoke.sh /path/to/dataset/checker-assets
bash regen/v5/supervisor-smoke.sh
```

准备命令仅复制工具白名单，保留固定 ID 映射、名称、声明和上下文，生成任务与文件哈希。输入文件必须来自可信的去证明流程。没有附带模型配置凭证、已有实验记录或 Refine 证明。实验入口沿用机器 B 的隔离容器协议。

| 挂载源 | 容器目标 | 模式 |
|---|---|---|
| new-stage/task | /task | 只读 |
| new-stage/tooling | /internal/tooling | 只读 |
| new-stage/work | /work | 独占、可写 |
| new-stage/log | /log | 独占、可写 |
| 独立 Codex HOME | /agent-home | 可写 |
| 现有 Codex 运行时 | /runtime | 只读，包含 codex 和 codex-path |
| 数据集 checker-assets/isabelle | /workspace/verification/isabelle | 只读 |
| 数据集 checker-assets/l4v | /sel4-project/verification/l4v | 只读 |
| 数据集 checker-assets/semantic-base | /semantic-base | 只读 |
| 数据集 checker-assets/heaps | /parent-heaps | 只读 |

在专属的 sel4-public:tuned 容器中以 root 执行 `bash /task/launch.sh`，设置非零且未占用的 HARNESS_UID、HARNESS_GID，唯一 CAMPAIGN_ID 和正整数 CAMPAIGN_SECONDS。为该 UID 单独准备已授权的 /agent-home/.codex。不要挂载项目源码、历史结果、宿主 socket 或个人 HOME。内部 Codex 采用原生多 Agent，执行隔离依赖外层容器，勿在宿主运行启动器。由外层按实验环境限制网络及资源。监督器继承 B 的 Astra medium、可配置的 Agent 上限与 Isabelle 槽位和独占用量采集。主调用连续异常退出最多恢复三次，共用原截止时间。单次调用运行至少 600 秒且有响应回执后，重新计算连续失败次数。低于 15 GiB 或 10000 个可用 inode 停止。宿主机重启后不能自动恢复整个 Campaign。

启动时分别传入正整数 `PM_MAX_AGENTS`（含主 Agent，默认 3）和 `PM_NATIVE_SLOTS`（默认 4）。单 Agent 禁用子 Agent，其余配置把子 Agent 上限设为总数减一。恢复时沿用原上限。检查队列的 Worker 数量按需选择。Probe、Resident、冷检查与构建竞争同一槽池，无固定预留。每个运行中的 Isabelle 服务持有一个槽，停止后释放。实际并发还受内存准入限制。

运行期间 `/log/status.json` 的 `thread_alerts` 列出当前调用中收到中止事件的线程和无在途工具且静默至少 90 秒的线程。协调者结合任务、笔记和会话状态优先续接原线程。告警本身不触发替换。全部活动线程静默 300 秒或单线程持续静默 600 秒时，主管在无在途工具、运行中队列作业或常驻请求时尝试恢复主调用。中断时间和回执缺失保留在实验记录中。

## 协作协议

进入 /work，在一个新的 Campaign 内运行以下命令。具体参数见 `./pm --help` 与 `/task/PROMPT.md`。

- `./pm plan main domain_a domain_b` 从冻结的声明和名称中提取词项，基于逆频率重叠与负载进行初始分组。名称由主 Agent 自选。角色约定用于协作，文件系统没有强制禁止另一 Agent 尝试同一目标。
- `./pm tasks domain_b` 优先列出其他任务请求的提供者和依赖已就绪的目标。请求关系是提示，正式 imports 另行检查。`./pm assign domain_b c0001 --from main` 原子比较并修改未完成任务的责任人。
- `./pm share main c0001 helpers.isar` 公布可重复读取的当前草稿。通过 `./pm find WORD --target c0002` 获取提供者、归属和版本。检索是声明词项匹配，不能判定定理可用性。`./pm draft c0001 VERSION > local.aux` 对过期版本报错。可用 `./pm need domain_b c0002 c0001 "reason"` 登记需求，配合原生消息协调。通过 `./pm note main TEXT` 与 `./pm events --since 0` 恢复上下文。
- 单独启动 `./pm probe-server`。用 `./pm probe c0002 proof --prefix local.aux` 或管道传入自由片段。探针按上下文和完整前缀缓存最多 128 个状态。临时重放与正式 imports 有差别，探针结果不能发布。停止前创建 state/probe/stop。
- 单独启动两个 `./pm worker`，各执行进程从共享队列异步取任务。在进程异常退出后重新启动即可重新领取未完成作业，可能重新执行原生检查。作业锁在进程退出时释放。每次 submit 都产生不同 ID。
- `./pm submit batch.json` 保存候选字节。文件为 ID 到对象的映射，对象包含 proof、aux 字符串与 imports 数组。数组只能指向已选择或同批提交的目标。`./pm poll JOB1 JOB2 --wait 5` 等待任一作业终结。作业历史不能取代最新选择记录。
- 直接路径为 `./pm check ID PROOF --aux FILE --dep PROVIDER` 或 `./pm check-batch batch.json`，随后 `./pm accept RUN`。可选常驻服务 `./pm serve` 供 --resident 使用。所有正式候选均按依赖闭包渲染，拒绝循环、缺少依赖、提交字节变化以及冲突覆盖。
- `./pm accept RUN --replace` 显式替换已选择证明，撤销未一起重新验证的传递消费者，将待修复输入存入 state/refine/invalidated/RUN.json。替换后必须重新检查，不能将旧结果直接恢复为通过。冻结规约本身改变必须另起实验。
- `./pm report` 汇总 Probe、检查与构建耗时、队列、辅助引理声明数和跨责任组导入。声明按源码匹配统计，导入边不能解释为 Isabelle 实际使用的事实。阶段总时间包含并行区间，不等于墙钟时间。
- `./pm build` 在全新进程检查当前选择并发布一致快照。先检查目标数量，再验证 /log/cutoff 中的文件。结束状态 full_submission_ready_for_audit 表示提交就绪。工作区中的结果和 CLI 由同一用户写入，仍需独立可信评估器在干净环境中对照固定规约冷重放。缺文件、失效快照和哈希错误均不能认定为通过。

## 部分验收和前缀复用

[配对实验、计时口径和适用范围](../../docs/pm-v5/PARTIAL-CHECKS-20261222.md)

- 保留默认的整批验收。对可独立交付的目标使用 `./pm submit batch.json --partial --auto`。Worker 返回 `partial` 时，`poll` 的 `verified` 已入选，`unverified` 包含失败、受阻和未运行的目标。先查诊断和当前选择，只修复仍未完成的部分。旧作业不会自动开启此选项。
- 直接调用 `./pm check-batch batch.json --partial` 时，退出码 0 表示全部通过，3 表示部分通过，1 表示失败，2 表示超时、冲突或其他错误。部分通过需显式 `./pm accept RUN --partial`，不能同时替换已入选证明。整批失败、进程中断和超时不提供部分验收凭证。
- Isabelle 在加载前清除本批根节点，异常后只对已加载的目标再次调用理论加载器并查询结果。仅当复核顺利结束才写入本次运行专属的文件。Harness 核对加载记录、导入闭包和源码哈希，接受时在锁内重新渲染子集，沿用选择事务。恢复审计只认可事件与凭证共同确认的子集。大批次在一组报错后可能尚有未执行的目标。正式交付仍需独立冷构建和审计。
- Probe 从上下文与分段字节完全匹配的最长缓存前缀恢复。只把已验证的前缀发布为路由提示，最终片段失败也保留已完成前缀。最后的试探性片段始终重新执行，不能发布。查询借用其他上下文时用 `./pm probe --raw --target c0002 --purpose query`，用途可选 `proof`、`query`、`helper`、`diagnostic`。
- `context_target` 记录位置参数，`logical_target` 表示实际目标，原始片段未明确目标时留空。终态事件记录 `prefix_segments`、`resumed_segments`、`stored_segments`。`body_started` 表示 ML 已进入最终片段，`prefix_seconds` 记录进入时的前缀准备耗时，未进入时留空。`pm report` 按发生阶段汇总 ML 超时。命中一个快照可能恢复多段，跨版本比较时按恢复段数和实际耗时统计。`pm report` 的 verified 和 unverified 是检查次数，当前成功数以 selected 为准。

## 实现来源与验证范围

原生候选检查器、常驻服务、Probe ML、四槽门控和监督器沿用机器 B 运行 codex-refine-astra63-medium-w3-c4-24h-20261215-001 的通用工具部分。使用本项目 VERO 的 telemetry 与 response_usage 采集器。未复制任何候选证明、分配表、Agent 笔记或已学习的目标脚本。新旧版运行结果不能直接混合，公平对照应共享冻结的 Harness，并单独计量工具开发成本。

单元测试使用替身检查外部进程边界。smoke.sh 运行真实 Semantic_Base 合成依赖链，supervisor-smoke.sh 使用离线 Codex 替身验证退出与恢复。二者不发起付费模型请求。

## 两小时试验后的协议调整

- `state/refine/built` 保留通过冷构建的最大兼容快照。新目标入选不会撤销已有快照。替换快照内任一证明或使其依赖失效会撤销链接。旧构建晚完成时不得覆盖更大快照。截止时 `cutoff/selected.json` 保存最新选择，`cutoff/built-selection.json` 对应构建文件。分别读取 selected_targets 和 built_targets。完整交付仍要求二者精确一致。
- 仅在准备可复用前缀时超时，可用 `./pm probe ID FILE --dep PROVIDER --warm-prefix` 重试。普通通道的该次请求总软限时 40 秒，单段前缀仍限 32 秒，最终片段最多 10 秒，总限时也可能先到。需要至少一个前缀段，与 `--long` 互斥。命中后恢复普通模式，避免长请求占用其他 Worker 的通道。
- 探针默认单次 ML 软限时 10 秒。可用 `./pm probe-server --long` 启动独立长请求服务，`./pm probe --long` 优先使用该服务，未启动时回退主服务。长请求保留 140 秒总软限时和每段 32 秒限制。第二服务占用一个槽位，构建前可用 `touch state/probe-long/stop` 释放。避免同时常驻两个探针和一个正式服务再并行启动多个冷检查。
- 队列提交预检整个依赖闭包。重复加载同一上游时可启用 serve 与 --resident，保留未改变的文件，每次强制重新加载本次目标。最终 build 始终冷启动。
- checks.jsonl 的 theory_seconds 记录 Isabelle 实际打印的逐 Theory 耗时，target_seconds 与 dependency_seconds 按本次提交根节点分组。无对应诊断的时间不分摊。retrieval.jsonl 记录 find 内部耗时、结果字节和命中 ID。probes.jsonl 记录 lane、wait_seconds、seconds 和 prefix_bytes。各项均不能直接转换为 Token。
- 正式 check、build、serve 和两种 Probe 均采用 Isabelle `threads=2`、`parallel_proofs=0`，与同规划 Codex 的原生命令对齐。槽位数由 PM_NATIVE_SLOTS 指定。历史 v5 的 `threads=1` 耗时不能直接归因于方法差异。
- `./pm probe ID PROOF --aux FILE` 对无嵌套的固定目标按依赖、显式前缀、本地辅助声明、目标正文的顺序执行。辅助声明整块作为一个缓存段，避免用正则拆开注释、局部块或未完成声明。修改上游或该段会改变缓存键；仅修改目标正文可复用。嵌套上下文、自由输入和 `--raw` 保持原解析边界。已知稳定的独立辅助块可以按顺序多次传入 `--prefix`。两条通道使用各自独立的内存缓存。
- 探针终态事件的 `aux_segment` 表示是否拆段，`aux_hit` 为 true、false 或 null，依次表示命中、未命中、未观察到查找。上游失败时可能没有辅助段查找。探针中的条件假设只用于探索，正式检查仍验证原始目标。

## 同一 Harness 的日志与配对检查

两组从同一版 v5 各生成一个新 stage。旧报告不会自动获得新字段。两组保持相同的工具、标识约定、角色名与初始分工。将方法差异写在 PROMPT.md 和 CONTINUE.txt 中。启动容器时通过 PM_IMAGE_DIGEST 和 PM_REVISION 提供实际镜像摘要与源版本。主管另行计算挂载文件哈希，启动和结束各一次。第二组可将第一组的 log/environment-manifest.json 只读挂载到 /reference/environment-manifest.json 并设置 PM_REQUIRE_PAIR=1。缺少此文件或共享配置不同会在首次模型调用前退出。运行后从项目根目录执行

```bash
python3 -m regen.v5.tooling.vero.isabelle.campaign_log /path/to/A/log
python3 -m regen.v5.tooling.vero.isabelle.campaign_log /path/to/A/log /path/to/B/log
```

单目录检查 archive.json 列出的文件摘要，双目录另查环境、实际初始分配的哈希及两组 log_integrity。非零退出需检查差异。初始分配由 ./pm plan 产生，包含角色名，运行前不能仅根据提示词确认一致。指纹只覆盖已列文件，镜像与提交来自启动者声明。启动和结束的采样无法发现中途修改再还原。日志由工作区进程写入，仍需独立冷审计。

| log 下的证据 | 分析口径 |
|---|---|
| campaign-usage.json、session-usage.json、reconciliation.json | 按 response_id 去重，按原始时间分截止前后与线程。缺失计量保留 null。known_usage 表示已观察总量，unreported_usage_possible 为真时精确成本未知。缓存输入属于输入。 |
| usage-live.json | 主管轮询时约每 30 秒及调用结束覆盖写一次。已观测的全程、分调用、分线程累计，含续跑前的用量。provisional 永远为真。 |
| usage-audit.json | 最终对账。分调用给出起止、停止请求、退出码、问题列表及各线程用量，observed_agents 给出时间线上的名字。线程名不唯一时保留全部。 |
| accounting.jsonl | 主管调用、恢复、资源采样和协作元数据。重连通知按连续片段合并，结束为观察到 turn.completed 或 unknown。观察间隔不能代表网络中断时长。 |
| timeline.jsonl | 工作区 state/timeline.jsonl 的截止副本。用 campaign_id、invocation_id、thread_id、agent_id、attempt_id、job_id、execution_id、native_run_id、probe_id 串联。使用 monotonic_ns 计算同机间隔，utc_ns 对齐时间。缺少身份单列。 |
| integrity.json、cutoff/ | 核对选集事务与最终内容，区分历史最大通过构建、截止仍兼容的最大构建及实际冻结产物。检查未配对操作、槽位冲突、截断、重复和跨启动窗口归属。result.json 的 review 表示需逐项审阅，failed 表示采集或核验异常。 |

每个线程传 PM_AGENT，保留运行时提供的 CODEX_THREAD_ID。同一候选跨 Probe、检索、提交时显式复用 PM_ATTEMPT，改动候选时更换。缺省自动 ID 仅关联单次请求。异步检查使用提交者和执行者两套身份。不要将一个批次的总 Token 分别计给每个目标。

Probe 以 probe_queued 到 probe_acquired 表示客户端锁等待，另报服务代次、各前缀段命中与淘汰、诊断路径和执行状态。finished 仅表示探索闭合。分开统计 job、memory、resident 和 gate 的等待，常驻进程持槽时间含空闲，多个区间可能重叠。只对已完成等待计算分位数，同时报告未结束数量。

用 `./pm decision c0002 c0001 import --name lemma_name --version HASH --reason available` 登记重要决策。声明名来自源码匹配，版本对应整个 aux，决策由 Agent 自报。imports、实际加载、检索与内核事实依赖各有不同含义。研究复放应另行保留受控的 work/state/refine/runs、drafts、各 Probe 请求与诊断。archive.json 未覆盖整个工作区。仅在授权范围内保存原始会话和 CLI 日志，勿分发 HOME、凭据或原始对话。

## 在已结束的实验上续跑

主管支持在独立副本上续接已退出的容器。原实验的选集、截止快照和报告应保持只读。续跑保留 CAMPAIGN_ID 和原会话身份，容器另取名称。CAMPAIGN_SECONDS 表示累计可用秒数。以前各段的实际预算消耗记入 consumed_seconds，停机等待不计入。start.json 中 started_at 是本段起点，original_started_at 是第一段起点。分析吞吐量时按段累计活跃时间。

续跑副本需要原工作区、专用 Codex 会话、历史 metrics、events-NNNN.jsonl 和独立的新日志目录。启动前核对旧容器已退出、选集与正式回执匹配，归档失效的 service.json、探针代次和旧请求。时间线以 container_restarted 分隔容器，旧槽位锁不会跨容器持有，缺失的释放记录保留为未闭合。新容器必须重新启动 Isabelle 服务。切勿将个人 HOME 挂载到容器。

由可信启动器在新日志目录写入 resume.json，包括 run_id、consumed_seconds、original_started_at、invocations、thread_id、selected_sha256、board_sha256、benchmark_sha256。三项摘要按文件原始字节计算。主管复核身份、版本和上次结束记录，续接下一编号，读取 CONTINUE.txt。保持旧响应事件，以 response_id 去重。运行中的 status.json 用量对应当前调用，最终 campaign-usage.json 汇总各段。旧尾账未知时继续保留未知标记。

运行 bash regen/v5/supervisor-smoke.sh 可离线测试拒绝损坏的选集、恢复原线程、调用编号递增和预算扣减。本入口仍需准备副本，不会在宿主机重启后自行拉起容器。

### Recovery and controlled comparison

Use `python3 -m regen.v5.restore SOURCE NEW_DIRECTORY --arm proofmason --budget 43200 --policy choice`
to stage a stopped, archived campaign in a new directory. The budget is cumulative.
The source container must still exist and be exited. Staging never starts the model.
Set `PM_ARM` to `proofmason` or `codex` and `PM_CHECKER_POLICY` to `choice` or
`fixed-cold` consistently with the staged checkpoint. Use the same checker policy
for both arms. Send SIGUSR1 to the running campaign supervisor for a checkpointed
pause. Docker freeze alone cannot finalize the ledger.

Use `python3 -m regen.v5.preflight NEW_DIRECTORY` for an offline ledger check and
`bash regen/v5/restore-smoke.sh NEW_DIRECTORY` to exercise resume and pause on a
disposable copy with a simulated CLI. See the [recovery assessment](../../docs/pm-v5/recovery-20261220/README.md)
for measured costs, limitations and the boundaries of automatic recovery.

### 可变槽位与上下文复用

在容器启动前设置正整数 `PM_NATIVE_SLOTS`，默认 4。两组须采用相同预算和检查策略。启动脚本在 /run/native-gate/capacity 固定上限，Gate 在每次启动 Isabelle 前核对该值。环境清单、状态文件、恢复检查点和审计沿用同一预算。旧档案缺省为四槽。预算上限和实际占用需分别报告。

在 /work 内运行 `./pm pool` 查看占用、服务及当前内存许可。Gate 对所有服务统一进行槽位与 cgroup 准入，移除了原先仅对正式检查生效的八份额锁。保留量仍为 Probe 和小冷检查各 7 GiB、中大型冷检查和 Resident 各 18 GiB，加 2 GiB 安全余量。在 34 GiB 下两个 Resident 无法并存。不要为了占满槽位降低预留。单槽时先停止 Probe 再运行冷检查，冷检查结束后按需重开 Probe。

- `./pm probe-server --lane 2` 和 `./pm serve --lane 2` 各开一个独立实例。lane 是逻辑标识，实际物理槽由 Gate 选择。默认实例为 1。`./pm probe-server --long` 保持慢通道语义。普通 Probe 优先选择空闲通道，再比较同一代次的前缀命中提示。提示不具有证明效力。
- `./pm submit batch.json --resident` 在可用 Resident 间路由。`--auto` 也考虑冷启动。`check` 和 `check-batch` 支持相同选项。无选项保留冷检查。fixed-cold 禁用 Resident。Management 提建议，协调 Agent 决定何时启动和释放服务。系统不会擅自增加实例。
- `checker_route` 记录估计等待、缺失版本和路由。`context_cost` 记录实际出现加载标记的上游目标。节点版本覆盖输入和全部祖先。加载预测采用历史 Theory 时间，未知项初值 10 秒，冷启动初值 12 秒。内部并行、排队和 GC 均会造成误差。估算不能充当回执。正式检查总是重新加载目标，最终 build 仍从 Semantic_Base 冷构建。
- 启动 `./pm serve --checkpoint RUN` 前先对稳定的已选节点运行 `./pm checkpoint c0001 c0002 --expected-reuse 3`。这会在独立进程中按闭包复验，保存 Poly/ML 子 Heap。装载时验证基准、父 Heap、源文件和子 Heap 哈希。与固定版本冲突的请求须换其他实例或冷检。保存本身有成本，建议先评估复用次数。仅使用本地可信工作区生成的 Heap。恢复副本保留 runs 目录，服务必须显式重新启动。
- `./pm library helper.txt --arch --dep c0001 >lib.json` 打包独立引理。若无需 Arch 或上游，可省略对应参数。用 `./pm check c0002 proof --library lib.json --dep c0001` 验证。批量提案的可选 libraries 数组内嵌描述对象，库所需依赖须列入消费者 imports。相同内容在同一仓库中仅生成一个 Library_*.thy。选入后可通过 `./pm find TERMS` 搜索并用 `./pm get-library NAME` 取出。草稿和 Probe 均无正式信用。库名按描述内容计算，上游变更由依赖图和源码校验处理。
- `./pm minimize c0002 --limit 3` 优先尝试能最大幅度缩小依赖闭包的删除，每次正式检查，只返回建议和最后一个通过的 run。默认不更新选集。显式 `./pm accept RUN --replace` 才会替换，可能撤销下游。它是有界贪心试验，不保证最小依赖集。

### 离线实验

在仓库根目录运行以下命令。真实检查使用独立禁网容器和小型固定命题，不读取模型凭据。

```bash
python3 -B -m unittest regen.v5.test_workflow regen.v5.test_reliability regen.v5.test_context
PM_NATIVE_SLOTS=6 bash regen/v5/supervisor-smoke.sh
bash regen/v5/smoke.sh "$ASSETS"
bash regen/v5/heap-smoke.sh "$ASSETS"
python3 -B -m regen.v5.replay_context reports/pm-v5-recovery-20261220-001 --checkers 1 2 --warm-selection reports/paired-v5-20261220-001/proofmason/log/cutoff/selected.json
```

replay_context 按历史完成次序比较依赖加载次数。它没有重跑原始 7 批证明，也没有预测并发实验的真实完工时间。仅输入先前已验证的稳定选集来计算理想热缓存下界。该下界不含 Heap 的生成和装载成本。多 Checker 模拟不执行内存准入。

### Heap 配额和恢复

创建镜像时通过 `--expected-reuse N` 填写预计会复用该上下文的检查次数。该值由调用方估计。默认准入下限为 3，运行环境可用 `PM_HEAP_MIN_REUSE` 设置。每个工作区的每个 scope 默认最多保留 3 份镜像，合计 8 GiB，可通过 `PM_HEAP_MAX_COUNT` 和 `PM_HEAP_MAX_GIB` 调整。两个实验组应使用相同设置。恢复时按原环境清单冻结这三项配置，启动时拒绝不一致的值。没有记录配额的旧检查点只允许默认配置。

构建串行化。保留配额按 PM_Warm 文件大小计算，构建期间还需要容纳一份新镜像。新镜像和成功回执持久化后按最近命中时间淘汰旧镜像，未命中过的使用写入时间。Resident 自验证前至退出持有共享锁。空间不足且旧镜像正在使用时，拒绝新镜像。淘汰仅删除镜像，保留源文件、回执和统计。旧 RUN 的检查成功记录不保证镜像仍可加载。

- `heap_build` 的 `queue_s` 记录获取构建锁前的等待，`execution_s` 记录获得锁后至发布回执前的执行和校验，`total_s` 与 `build_s` 均包含两段时间。`--timeout` 覆盖排队和原生执行，收尾持久化另计。事件还记录镜像字节、配额、预计复用次数和结果。`heap_evicted` 记录回收。
- `heap_hit` 和对应 RUN 下的 `heap-stats.json` 统计实际成功检查中跳过重载的固定依赖。每次请求至多记一次命中。估算节省秒数按构建时的 Theory 耗时计算，同一 Resident 实例对同一依赖仅计一次。未测到耗时的依赖列入 `untimed`，不贡献秒数。该估计未扣除镜像加载时间，不能代替对照实验的净加速。
- 恢复副本按实际目录归档 Probe 的旧请求、代际、提示和服务日志，以及所有编号的 Resident 端点。保留历史诊断与证明，按新槽位预算重新启动服务。

### Token 对账

每条响应以 response_id 去重，CLI turn 汇总只做诊断。按响应计算 uncached_input_tokens = input_tokens − cached_input_tokens。reasoning_output_tokens 已包含在 output_tokens 内。known_usage 每列只累加有回执的数值，整列未知为 null。核价前同时检查 usage_complete、cache_split_complete、missing_fields、invalid_subsets 和适用费率。缺少缓存字段时不要用总输入减去部分缓存合计。不要把已知用量当成账单或把未知尾部估为零。

invocations 的时间为主管墙钟秒，elapsed_seconds 不填补未观测到的结束。线程 first_response_at 和 last_response_at 只界定响应观察范围，无法推算活跃推理时间。每段统计 各自保留 issues，正常续跑不清除旧段风险。session_diff 对比已有回执，不涵盖中断时服务端可能已处理但客户端未收到的请求。停止流程在发送信号前记录 invocation_stop_requested，原截止与终止策略不变。

历史日志可只读执行 `python3 -B -m regen.v5.tooling.vero.isabelle.usage_audit RUN/log`。如只有暂停归档可追加 `--snapshot SNAPSHOT.tar`，仅逐行读取 sessions 和 archived_sessions 里的回执，不解包。无单事件读取权限时退回 metrics/events.jsonl，标记 projection_unchecked。详见 [两次历史 Refine 核查](../../docs/pm-v5/usage-audit/README.md)。新字段由新准备的环境生成，旧实验副本不会自动升级。
