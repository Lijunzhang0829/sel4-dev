# ProofMason v5

[跨证明器 Basic 适配入口](portable/README.md)将 V5 协作命令挂载到 Coq、Lean 4 和 Isabelle 的独立验证包。

以下原有入口用于 Refine ARM 和 Isabelle Semantic_Base。旧版 `python3 -m regen` 的参数与恢复协议保持原样。v5 使用独立目录，不能接续 v4 的运行账本。

[P0 证明探索与复用](../../docs/pm-v5/P0-REUSE-20261227.md)介绍查询词优先排序、`find --statement` 和 `--examples`、`assist` 协作、Probe 超时定位及原生回归测试。

[统一 Proof Library](../../docs/pm-v5/query-lifecycle/UNIFIED-LIBRARY.md) 介绍基础知识索引、生成提供方与局部证明状态。新工作区在计时前自动准备索引。可选用 `python3 -m regen.v5.work.prepare_facts` 提前构建，将可信种子目录只读挂载至 `/foundation-cache` 并提供匹配的 `PM_IMAGE_DIGEST`。在容器中使用 `./pm find --help` 查看查询选项。

[阶段性知识迁出研究](../../docs/pm-v5/retirement/README.md) 给出两轮回放和小规模 Isabelle 对照。默认 `PM_RETIREMENT=K0` 保留全量检索。K1 至 K4 只用于隔离试验，影响未指定依赖的关键词检索中的生成辅助引理。

## 两种实验环境

| 组别 | 准备入口 | 启动环境 |
|---|---|---|
| Codex Native | `python3 -m regen.v5.base INPUT STAGE` | `PM_ARM=codex` |
| ProofMason | `python3 -m regen.v5 INPUT STAGE --harness proofmason` | `PM_ARM=proofmason` |
| 历史工具共享对照 | 使用完整版并单独提供中性实验指令 | `PM_ARM=codex PM_ALLOW_METHOD_TOOLS=1` |

[基础版](basic/README.md) 有独立无历史分支 `harness-basic-v5`。在当前分支使用
`--harness basic` 与 `regen.v5.base` 入口等价。省略参数的旧入口仍生成完整版。
公共组件由 base.py 的白名单构造。两版相同输入下的 checker、资源管理、监督器、
日志和逐目标规约文件应逐字节一致。使用独立空目录和全新 HOME，不挂载工作树或历史实验。
若要向外部提供基础代码，使用 `git archive harness-basic-v5` 导出单一树。
只切换本地分支仍然可访问同一对象库。对照两个版本时保留各自的 manifest，
原有相同工具的严格 pair 检查不适用于跨版本对照。

基础版保留原生线程、消息、普通文件、直接检查、原始 Isabelle 查询和已采纳结果。
show 只显示固定声明，允许 Agent 自行编写知识和协作工具。基础版不预装任务板、
Provider 交接、Library、索引、联合证明工具、决策建议或预制 Theory 计划。
基础实验只按冻结版本恢复，使用 `restore --exact --arm codex` 或 pm_fork 的 frozen 引擎。
Agent 自己的文件随工作区保存。恢复时按选集和会话审计，不要求生成任务板。

## 证明知识检索与交接

新实验使用显式查询。Probe 返回错误、未完成子目标或超时后，Agent 自行判断是否需要查库。查询生成引理时，关键词匹配优先于目标词项，仍可按声明相似度、可见范围、依赖和用例核对结果。保留基础事实索引、局部 Isabelle 查询和检索回执。

```sh
./pm find initContext --target c0121 --origin generated
./pm find --fact initContext_def --target c0121 --receipt
./pm find --local --context fragment.thy --target c0121
```

- 已知名称先用 `--fact`。限定名查找失败时，索引可按名称末段或定理族提供最多六个备选绑定，并标出歧义。仍须核对实际作用域。
- 带 `--receipt` 的查库返回 `retrieval_id` 和 `result`。将 `--retrieval RETRIEVAL_ID --hit HIT_ID --name NAME` 传给 `decision`。跨尝试引用要求实验、线程、目标和版本一致。
- 任务板通过 `need` 请求提供方，通过 `share` 和 `draft` 交接目标的当前草稿。独立子任务可用 `assist`，其正文仍依赖共享文件。直接消息和文件分别用 `exchange` 和 `artifact` 记录交接。详见[多 Agent 协作复核](../../docs/pm-v5/short-20261228/channels.md)。

### 复核日志

`probe_finished` 保留原始请求摘要、诊断位置和命令进度。有实际诊断时还记录 `diagnostic_hash` 和 `arch`。`retrieved` 保存实际返回顺序、版本、候选 ID、查询方式、limit、耗时与输出字节数。`helper_decision` 关联候选决策，提交和决策应使用相同的 `PM_ATTEMPT`。整稿通过不代表内核使用了其中的每条候选。

```sh
python3 -B regen/v5/knowledge.py RUN/log/timeline.jsonl --selected RUN/log/cutoff/selected.json --details
python3 -B regen/v5/collaboration.py RUN --details
```

KDP 和仓库同分重排已从新实验及普通升级恢复中移除。旧环境变量不会重新启用它们。旧实验的 `--exact` 恢复仍使用归档工具和策略。仅历史日志含 `knowledge_demand` 和 `knowledge_ranked`，审计工具保留对这两类事件的解析。[历史预测与重排研究](../../docs/pm-v5/prediction/README.md)和[短测回放](../../docs/pm-v5/short-20261228/ceilings.md)用于复算。

## 生成实验目录

可选的 [Repository-level Theory Planning](../../docs/pm-v5/THEORY-PLANNING.md) 提供初始 Theory 分组、原生声明预检、任务板分配和归档回放。默认保持原分工与逐目标检查。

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

启动时可传入正整数 `PM_MAX_AGENTS`（含主 Agent，默认 3）和 `PM_NATIVE_SLOTS`（默认 auto，也可指定正整数）。单 Agent 禁用子 Agent，其余配置把子 Agent 上限设为总数减一。恢复时沿用原上限。检查队列的 Worker 数量按需选择。Probe、Resident、冷检查与构建竞争同一槽池，无固定预留。每个运行中的 Isabelle 服务持有一个槽，停止后释放。实际并发还受内存准入限制。

运行期间 `/log/status.json` 的 `thread_alerts` 列出当前调用中收到中止事件的线程和无在途工具且静默至少 90 秒的线程。协调者结合任务、笔记和会话状态优先续接原线程。告警本身不触发替换。全部活动线程静默 300 秒或单线程持续静默 600 秒时，主管在无在途工具、运行中队列作业或常驻请求时尝试恢复主调用。中断时间和回执缺失保留在实验记录中。

## 协作协议

进入 /work，在一个新的 Campaign 内运行以下命令。具体参数见 `./pm --help` 与 `/task/PROMPT.md`。

- `./pm plan main domain_a domain_b` 从冻结的声明和名称中提取词项，基于逆频率重叠与负载进行初始分组。名称由主 Agent 自选。角色约定用于协作，文件系统没有强制禁止另一 Agent 尝试同一目标。
- `./pm tasks domain_b` 优先列出其他任务请求的提供者和依赖已就绪的目标。请求关系是提示，正式 imports 另行检查。`./pm assign domain_b c0001 --from main` 原子比较并修改未完成任务的责任人。
- `./pm share main c0001 helpers.isar` 公布可重复读取的当前草稿。通过 `./pm find WORD --target c0002` 获取提供者、归属和版本。检索是声明词项匹配，不能判定定理可用性。`./pm draft c0001 VERSION > local.aux` 对过期版本报错。可用 `./pm need domain_b c0002 c0001 "reason"` 登记需求，配合原生消息协调。通过 `./pm note main TEXT` 与 `./pm events --since 0` 恢复上下文。
- choice 模式直接使用 `./pm probe c0002 proof --prefix local.aux` 或管道传入自由片段。主管按需启动 Probe，Agent 不直接操作服务和停止标记。探针按上下文和完整前缀缓存最多 128 个状态。临时重放与正式 imports 有差别，探针结果不能发布。
- 单独启动两个 `./pm worker`，各执行进程从共享队列异步取任务。在进程异常退出后重新启动即可重新领取未完成作业，可能重新执行原生检查。作业锁在进程退出时释放。每次 submit 都产生不同 ID。
- `./pm submit batch.json` 保存候选字节。文件为 ID 到对象的映射，对象包含 proof、aux 字符串与 imports 数组。数组只能指向已选择或同批提交的目标。`./pm poll JOB1 JOB2 --wait 5` 等待任一作业终结。作业历史不能取代最新选择记录。
- 直接路径为 `./pm check ID PROOF --aux FILE --dep PROVIDER` 或 `./pm check-batch batch.json`，随后 `./pm accept RUN`。可选常驻服务 `./pm serve` 供 --resident 使用。所有正式候选均按依赖闭包渲染，拒绝循环、缺少依赖、提交字节变化以及冲突覆盖。
- `./pm accept RUN --replace` 显式替换已选择证明，撤销未一起重新验证的传递消费者，将待修复输入存入 state/refine/invalidated/RUN.json。替换后必须重新检查，不能将旧结果直接恢复为通过。冻结规约本身改变必须另起实验。
- `./pm report` 汇总 Probe、检查与构建耗时、队列、辅助引理声明数和跨责任组导入。声明按源码匹配统计，导入边不能解释为 Isabelle 实际使用的事实。阶段总时间包含并行区间，不等于墙钟时间。
- 主管在生成预算内观察到完整选集且队列检查收尾后，记录选集 SHA-256，停止模型与服务。随后主管以普通检查用户从 Semantic_Base 启动一次完整冷构建。只有新回执、构建清单、源码和冻结选集逐项一致时，才报告 `full_submission_ready_for_audit`。该状态仍需独立可信评估器在干净环境中对照固定规约冷重放。工作区内手工运行 `./pm build` 仍可发布当前选集的兼容快照。

### 生成与最终验证分开计时

| 设置 | 新实验默认值 | 行为 |
|---|---|---|
| `PM_PERIODIC_BUILD` | `0` | 生成期关闭中间整库构建。设为 `1` 允许协调者申请部分周期构建，成本计入生成预算。 |
| `PM_RECOVERY_HEAP` | `1` | 只在已有的 Refine 部分构建中附带保存镜像，不会为了备份单独发起构建。 |
| `PM_FINAL_VALIDATION_SECONDS` | `7200` | 完整选集的冷构建单独限时，必须为正整数。验证阶段无模型请求。 |
| `PM_NEGATIVE_FACT_CACHE` | `1` | 共享固定 Arch 上下文中已确认不存在的简单事实名。设为 `0` 可做对照。 |
| `PM_PROBE_POLICY` | `D` | 按预计等待、缺少的前缀加载和正文执行时间选通道，可显式指定 A、B、C。 |

- `CAMPAIGN_SECONDS` 限制累计生成时间，含计费的重建和模型额度耗尽后的有界排空。主管从运行中切换到 `validating` 时冻结剩余生成预算。外部运行时限需另留终验与收尾时间。未完成全部目标时仍保存截止选集、任务、回执和恢复索引，未启动终验时 `validation_status=not_started`。
- `log/result.json` 的 `generation_seconds`、`validation_seconds` 和 `end_to_end_seconds` 分别报告累计生成、最后一次终验、含停止服务和冻结快照在内的累计运行秒数。端到端统计截至冻结完成，排除停机、容器准备和后续独立审计。`consumed_total_seconds` 为续跑使用的整秒生成预算消耗。`log/validation.json` 记录终验时限、选集摘要和成功时的构建 ID。失败、超时、取消、选集变化或旧构建都不能获得新的通过凭据。
- `campaign_profile.py` 的半小时统计只覆盖生成阶段。`final_built_targets` 单列归档的构建覆盖率，旧报告没有独立终验时沿用旧预算口径。严格对照应固定同一版主管和同一组策略，旧代码的 `baseline` 与当前同名配置行为不同。

### 按需读取知识

- `./pm show ID --statement` 仅返回固定上下文和目标陈述。`./pm show PROVIDER --target ID --declaration NAME` 读取已采纳证明的一个辅助声明。`--aux-lines FIRST:LAST` 按 aux 的行号截取，从 1 开始且包含两端。未指定范围时保留完整 Theory。声明边界采用词法分析，重名时可用行号。归因日志只记录完整展示的声明块，陈述读取不记为 Provider 正文读取。
- `./pm find --fact NAME` 先核对当前 Provider 和基础索引。固定环境中同一简单名字只有收到原始无前缀请求的完整 `Undefined fact` 错误才会共享。带依赖、局部上下文、Library 或前缀的查询仍走实时检查。超时、服务错误和索引未命中不会写入。`retrieved.observations` 中 `negative_cache` 区分 `stored`、`hit`、`write_failed`，命中带 `source_probe_id`，不产生新 Probe 或证明通过记录。

## 部分验收和前缀复用

[配对实验、计时口径和适用范围](../../docs/pm-v5/PARTIAL-CHECKS-20261222.md)

- `PM_COMMAND_TIMEOUT` 是正式候选的单条证明命令预算，单位为秒，默认 90。正整数启用，0 恢复原生整批加载。运行清单和精确续跑检查记录该值。此预算覆盖 `check`、`check-batch` 和 Worker 提交的新候选及新共享库。已验依赖加载、重建、Heap 和完整 Build 沿用原生加载器。原有 `--timeout` 限制整个作业，包含上下文加载。短作业可能先碰到外层截止。
- 有界检查按导入关系分层，用 Isabelle 的命令解析和 Toplevel 执行证明，在完成理论、合并证明任务、检查源文件后才注册结果。遇到命令超时，`result.json` 和 `native_finished` 的 `command_timeouts` 记录目标或库、命令、行号和耗时。外层截止会覆盖 `timeout_stage`，保留此前观察到的命令超时。共享库超时或失败会阻止其消费者。
- 保留默认的整批验收。对可独立交付的目标使用 `./pm submit batch.json --partial --auto`。Worker 返回 `partial` 时，`poll` 的 `verified` 已入选，`unverified` 包含失败、受阻和未运行的目标。先查诊断和当前选择，只修复仍未完成的部分。旧作业不会自动开启此选项。
- 直接调用 `./pm check-batch batch.json --partial` 时，退出码 0 表示全部通过，3 表示部分通过，1 表示失败，2 表示超时、冲突或其他错误。部分通过需显式 `./pm accept RUN --partial`，不能同时替换已入选证明。单条命令超时可以保留已复核的独立子集。整批失败、进程中断和作业整体超时不提供部分验收凭证。
- Isabelle 在加载前清除本批根节点，异常后只对已加载的目标再次调用理论加载器并查询结果。仅当复核顺利结束才写入本次运行专属的文件。Harness 核对加载记录、导入闭包和源码哈希，接受时在锁内重新渲染子集，沿用选择事务。恢复审计只认可事件与凭证共同确认的子集。大批次在一组报错后可能尚有未执行的目标。正式交付仍需独立冷构建和审计。
- Resident 作业触发外层超时后，客户端在释放租约前标记本代服务停止。独立的 `serve` 进程先等待 2 秒，再向 Gate 请求终止，必要时在 2 秒后强制回收。Linux 子进程收管依赖 `prctl` 和 `/proc/thread-self/children`，会回收脱离原进程组的后代。下一批有需要时主管重建服务。可查阅 `resident_timeout`、服务目录内的 `exit.json` 和后续 `resident_ready`。
- 受管 `--auto` 以包含目标在内的传递闭包规模判断冷回退。少于 30 项时可按预测成本分流，等待 90 秒后可尝试独立冷检查。至少 30 项时优先保留兼容 Resident，即使它正忙也不同时启动大冷检查。无兼容服务且已等待 300 秒时才允许大任务冷回退，两者均须满足空闲槽和内存准入。构建关闭后重新计算回退等待，显式 `--resident` 和 `fixed-cold` 仍可指定检查路径。
- 用 `bash regen/v5/command-smoke.sh CHECKER_ASSETS` 在断网容器验证命令超时、部分验收、受阻依赖、共享库失败、同代重试、超时回收和单槽冷构建。用 `bash regen/v5/probe-manager-smoke.sh CHECKER_ASSETS` 检查受管 Probe。
- Probe 从上下文与分段字节完全匹配的最长缓存前缀恢复。只把已验证的前缀发布为路由提示，最终片段失败也保留已完成前缀。正文可复用下述证明中间状态，最后一条命令始终重新执行，Probe 结果不能发布。查询借用其他上下文时用 `./pm probe --raw --target c0002 --purpose query`，用途可选 `proof`、`query`、`helper`、`diagnostic`。
- `context_target` 记录位置参数，`logical_target` 表示实际目标，原始片段未明确目标时留空。终态事件记录 `prefix_segments`、`resumed_segments`、`stored_segments`。`body_started` 表示 ML 已进入最终片段，`prefix_seconds` 记录进入时的前缀准备耗时，未进入时留空。`pm report` 按发生阶段汇总 ML 超时。命中一个快照可能恢复多段，跨版本比较时按恢复段数和实际耗时统计。`pm report` 的 verified 和 unverified 是检查次数，当前成功数以 selected 为准。

### 单个证明的命令级缓存

常规 `./pm probe ID FILE` 默认复用正文中的证明状态。一个请求分两步恢复。首先恢复完整的依赖、显式前缀和辅助声明段，其次只在同一服务、同一个前缀状态中寻找正文的最长可用命令前缀。基础上下文与 Arch 上下文相互隔离。重启、恢复归档或前缀被淘汰后重新执行都会产生新的状态标识。

- 使用 Isabelle 自身的命令边界比较完整源码，保留注释与空白。至少三条命令、正文不超过 128 KiB 且源码可精确还原时才保存状态。只保存执行成功且仍处于证明中的状态，不保存错误、验收凭证或已结束的证明。未列入允许清单的命令会阻止本次请求在该处及之后保存或恢复。每条通道最多保存 16 个最近状态和 16 个按每 32 条命令分段选取的状态。
- `--raw`、未指定目标的片段以及显式指定非 proof 用途的请求默认重跑正文。对确定性的原始证明片段，可显式使用 `--step-cache`。使用 `--no-step-cache` 重跑整个正文，仍可复用依赖与辅助声明前缀。实验默认值可用 `PM_STEP_CACHE=0` 关闭，单次选项优先。遇到内嵌 tactic、外部 SMT 等已知高风险方法时停止保存。正文执行期间检测到 Isabelle 警告、writeln、跟踪或错误输出后，该命令及后续命令不再存入缓存。自定义方法仍可能产生无法观察的外部副作用，调试或使用有状态方法时应关闭。普通、预热和长请求的时间预算不变。
- 日志中的 `step_cache` 表示是否请求命令缓存。进入正文且解析完成后，`commands_total` 和 `commands_resumed` 分别表示正文有效命令总数和跳过的命令数，包含目标声明。没有进入正文或超时中断时字段可缺失。`commands_stored` 统计保存动作，`commands_barrier` 标明遇到的首条不支持命令的位置。只统计可执行部分，忽略空白命令。正式 check、accept、build 均不读取命令缓存。
- 正文缓存通过 `commands_entries` 记录保留的检查点条目数，通过 `commands_output` 标记执行期输出。淘汰前缀时一并丢弃关联检查点。使用 `python3 -B regen/v5/step_benchmark.py CHECKER_ASSETS WARM_RUN /tmp/paired.json --limit 100` 可在两个独立的 3 CPU、12 GiB 容器中并行回放首代普通通道的连续 proof 请求，比较完整诊断摘要、耗时和容器峰值内存。
- 用 `bash regen/v5/step-cache-smoke.sh CHECKER_ASSETS` 验证分支、隔离与诊断。可追加 warm-002 目录回放三对修复和一对警告回归输入。用 `python3 regen/v5/step_overlap.py CHECKER_ASSETS WARM_RUN` 对相邻编辑做静态统计。两项均使用本地 Docker 和只读证明环境，不调用模型。

## 实现来源与验证范围

原生候选检查器、常驻服务、Probe ML、四槽门控和监督器沿用机器 B 运行 codex-refine-astra63-medium-w3-c4-24h-20261215-001 的通用工具部分。使用本项目 VERO 的 telemetry 与 response_usage 采集器。未复制任何候选证明、分配表、Agent 笔记或已学习的目标脚本。新旧版运行结果不能直接混合，公平对照应共享冻结的 Harness，并单独计量工具开发成本。

单元测试使用替身检查外部进程边界。smoke.sh 运行真实 Semantic_Base 合成依赖链，supervisor-smoke.sh 使用离线 Codex 替身验证退出与恢复。二者不发起付费模型请求。

## 两小时试验后的协议调整

- `state/refine/built` 保留通过冷构建的最大兼容快照。新目标入选不会撤销已有快照。替换快照内任一证明或使其依赖失效会撤销链接。旧构建晚完成时不得覆盖更大快照。截止时 `cutoff/selected.json` 保存最新选择，`cutoff/built-selection.json` 对应构建文件。分别读取 selected_targets 和 built_targets。完整交付仍要求二者精确一致。
- 仅在准备可复用前缀时超时，可用 `./pm probe ID FILE --dep PROVIDER --warm-prefix` 重试。普通通道的该次请求总软限时 40 秒，单段前缀仍限 32 秒，最终片段最多 10 秒，总限时也可能先到。需要至少一个前缀段，与 `--long` 互斥。命中后恢复普通模式，避免长请求占用其他 Worker 的通道。
- 探针默认单次 ML 软限时 10 秒。`./pm probe --long` 优先使用长通道，也可在普通通道执行。长请求保留 140 秒总软限时和每段 32 秒限制。choice 模式下普通通道忙且有长请求排队时，主管在容量和恢复预算允许的情况下尝试加开长通道。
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

### 精确续跑与计时恢复

对已有冻结清单的 v5 实验，`python3 -B -m regen.v5.restore SOURCE NEW_DIRECTORY --arm proofmason --policy choice --exact` 复制原始脚本与提示，沿用原累计预算。该入口也能处理最后一次调用明确报告额度耗尽的 `agent_error`。原容器、原会话目录与归档均须保留。启动前另行核对镜像、外部挂载、Agent 上限与资源配置。

新准备的 choice 工作区有已采纳目标时，`bash /task/launch.sh` 默认先运行随工作区冻结的恢复程序。旧版 `--exact` 仍使用原始启动器。需要计时重建时将新版 `regen/v5/prewarm` 只读挂载至 `/pre`，执行 `bash /pre/launch.sh` 并记录包装器版本。旧归档没有受信镜像索引时走完整重验。新旧计时口径须分组报告。固定冷检查和空选集不启动 Resident。仅在无模型的账本测试中使用 `PM_RECONSTRUCT=0` 跳过恢复。

- **计时**。进入 `rebuilding` 就开始扣减累计预算，Resident 与 Probe 并行时只计算一次墙钟。每 5 秒更新剩余预算。重建结束时向上取整到秒，更新隔离副本的 `log/resume.json`，原归档保持不变。可捕获的失败同样扣时。模型在 `reconstruction_verified` 后启动，预算用尽或校验失败时不启动。宿主停机、准备副本、启动容器及工具链初始化另报。进程遭强杀后需用保留的副本和时间记录核对未落账尾段。
- **保存**。新 Refine 部分冷构建默认在同一 Isabelle 进程内保存可恢复 Heap，`PM_RECOVERY_HEAP=0` 关闭自动保存。也可显式执行 `./pm build --save-recovery`。不允许同时使用包含空位的 `--full`。镜像受现有数量、容量和写入锁约束，保存成本计入构建。主管把回执、版本清单和前缀索引摘要写入 `log/recovery-index.json` 并纳入归档。选择普通热点 Heap 的策略仍由 `PM_HEAP_STRATEGY` 控制。
- **本地复用**。保存后将 `PM_Warm` 设为只读。续跑准备程序按已归档的 SHA-256 将同一实验的镜像硬链接到 `log/heap-objects/<sha256>`，工作树只保留相对符号链接。重复续跑与同一摘要的多个引用共享物理文件，无需新增容器挂载。跨文件系统、硬链接受限或来源仍可写时复制到独立只读文件。保留 `work`、`log` 的同级目录关系。仅在原实验链内复用，不搜索其他实验的答案。硬链接共享文件内容，不要原地修改文件或权限。
- **核验**。`log/resume.json` 的 `heap_transfers` 记录硬链接、去重、复制或缺失。启动 Resident 前仍要读取镜像重新计算 SHA-256，并匹配父环境和源码。成功时记录 `heap_verified` 以及 `log/reconstruction.json` 中的 `receipt.heap_sha256`。哈希不一致时拒绝加载并尝试下一张镜像或完整复验。
- **恢复**。按版本兼容覆盖数从大到小尝试有归档绑定的镜像。校验基准、源码闭包、父 Heap、镜像摘要，启动时在 ML 中逐一查询所有固定 Theory 和 Library。只重验剩余目标，再比对整个选集的传递版本、看板和各服务代次。镜像缺失或身份不符时回退，增量检查失败时停止。恢复不发放新通过凭据，不替代最终冷构建。
- **Probe**。各通道并行重放归档前缀，先加载最长分支，再逐项确认所有前缀命中且顺序一致。末段为空，不执行旧候选正文。资源不足以同时容纳原通道与一个 Resident 时明确报错。新归档支持有编号的额外 Probe，旧归档恢复普通和长通道。
- **审计**。`log/reconstruction.json` 记录 `charged_seconds`、`remaining_seconds`、镜像 ID、`pinned`、`rechecked`、服务 ID、Library 数、各通道前缀摘要及耗时。`campaign_profile` 分列重建和生成事件。用 `bash regen/v5/recovery-smoke.sh ASSETS` 测试镜像加载和损坏回退，用 `bash regen/v5/probe-recovery-smoke.sh ASSETS CHECKPOINT` 在断网副本验证原始两通道。ASSETS 布局同 heap-smoke.sh，CHECKPOINT 是暂停时的工作区根目录。

### 可变槽位与上下文复用

默认 `PM_NATIVE_SLOTS=auto`。取 CPU 亲和性与 cgroup 配额中较小者，每两核一槽。取物理内存与 cgroup 上限中较小者，扣除 2 GiB 后每 7 GiB 一槽。两者向下取整取较小值，至少一槽，内存不足时仍会拒绝准入。可传入正整数覆盖槽位上限。恢复时省略该参数沿用原值。两组须采用相同预算和检查策略。启动脚本在 /run/native-gate/capacity 固定上限，Gate 在每次启动 Isabelle 前核对该值。环境清单、状态文件、恢复检查点和审计沿用同一预算。旧档案缺省为四槽。预算上限和实际占用需分别报告。

在 /work 内运行 `./pm pool` 查看占用、服务及当前内存许可。Gate 对所有服务统一进行槽位与 cgroup 准入，移除了原先仅对正式检查生效的八份额锁。保留量仍为 Probe 和小冷检查各 7 GiB、中大型冷检查和 Resident 各 18 GiB，加 2 GiB 安全余量。在 34 GiB 下两个 Resident 无法并存。不要为了占满槽位降低预留。

- choice 运行由主管注入 `PM_MANAGED_PROBE=1`。排队客户端持有需求锁，退出时自动释放。等待上限为 240 秒和剩余运行预算中的较小值，未获准入返回 `unavailable`。客户端确认本代 ML 就绪才发送输入。服务退出后，尚未发送的请求继续排队，已发出且没有完成标记的正文报告 `service_lost`，不会自动重放。
- 主管接管已重建的 Probe 通道。用 `./pm probe --rotate` 请求在队列清空后释放普通主通道当前代次，附加 `--long` 请求轮换长通道。无需求且空闲超过 120 秒时自动释放。正式检查等待准入时，即使单槽也会优先让出空闲通道，排队客户端保留需求。释放前核对当前代次、客户端锁和在途请求。受管通道忽略空的或属于其他代次的 `stop` 文件。下一次请求按需重建。可在时间线查阅 `probe_rotation_requested`、`managed_probe_generation`、`managed_probe_stop` 和 `managed_probe_exit`。
- 独立测试和 fixed-cold 仍可手工启动 `./pm probe-server`、`./pm probe-server --lane 2` 或 `./pm probe-server --long`，在对应目录创建 `stop` 手工释放。lane 是逻辑标识，实际物理槽由 Gate 选择。默认实例为 1。路由使用同一代次的前缀命中提示，提示不具有证明效力。
- `./pm submit batch.json --resident` 在可用 Resident 间路由。`--auto` 也考虑冷启动。`check` 和 `check-batch` 支持相同选项。无选项保留冷检查。fixed-cold 禁用 Resident。多槽 choice 模式下主管自动管理一个按需启动的正式 Resident。协调 Agent 继续管理队列 Worker。
- `checker_route` 记录估计等待、缺失版本和路由。`context_cost` 记录实际出现加载标记的上游目标。节点版本覆盖输入和全部祖先。加载预测采用历史 Theory 时间，未知项初值 10 秒，冷启动初值 12 秒。内部并行、排队和 GC 均会造成误差。估算不能充当回执。正式检查总是重新加载目标，最终 build 仍从 Semantic_Base 冷构建。
- 启动 `./pm serve --checkpoint RUN` 前先对稳定的已选节点运行 `./pm checkpoint c0001 c0002 --expected-reuse 3`。这会在独立进程中按闭包复验，保存 Poly/ML 子 Heap。装载时验证基准、父 Heap、源文件和子 Heap 哈希。与固定版本冲突的请求须换其他实例或冷检。保存本身有成本，建议先评估复用次数。仅使用本地可信工作区生成的 Heap。恢复副本保留 runs 目录。新主管会在收到自动路由需求时重建服务。
- `./pm library helper.txt --arch --dep c0001 >lib.json` 打包独立引理。若无需 Arch 或上游，可省略对应参数。用 `./pm check c0002 proof --library lib.json --dep c0001` 验证。批量提案的可选 libraries 数组内嵌描述对象，库所需依赖须列入消费者 imports。相同内容在同一仓库中仅生成一个 Library_*.thy。选入后可通过 `./pm find TERMS` 搜索并用 `./pm get-library NAME` 取出。草稿和 Probe 均无正式信用。库名按描述内容计算，上游变更由依赖图和源码校验处理。
- `./pm minimize c0002 --limit 3` 优先尝试能最大幅度缩小依赖闭包的删除，每次正式检查，只返回建议和最后一个通过的 run。默认不更新选集。显式 `./pm accept RUN --replace` 才会替换，可能撤销下游。它是有界贪心试验，不保证最小依赖集。

### 离线实验

在仓库根目录运行以下命令。真实检查使用独立禁网容器和小型固定命题，不读取模型凭据。

```bash
python3 -B -m unittest regen.v5.test_workflow regen.v5.test_reliability regen.v5.test_context regen.v5.test_probe_management
PM_NATIVE_SLOTS=6 bash regen/v5/supervisor-smoke.sh
bash regen/v5/smoke.sh "$ASSETS"
bash regen/v5/probe-manager-smoke.sh "$ASSETS"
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

### 资源等待与历史任务重放

- 新准备的 choice 实验在多槽下使用 `./pm submit FILE --auto`。管理器在非特权用户下独立运行，模型重试时保留该进程树。服务在 Isabelle 输出 RESIDENT_READY 后发布。单槽 choice 只管理 Probe，正式检查走冷检查。固定冷检查模式不启动管理器。原实验目录中的脚本保持冻结，直接恢复旧副本不会自动使用新版实现。
- 正式队列 Job 的冷准入每 30 秒让出 Worker，资源不足保留原 Job 并写 job_deferred，poll 的 waiting_for 指示等待原因。退避上限 30 秒。claims 是领取次数，attempts 排除资源退回。等待本身不占用原生证明执行时限，整个 Campaign 的截止仍有效。独立 Build 和手动服务的 Gate 等待上限仍为 180 秒。若 Probe 数量本身阻止大任务准入，优先释放具有空闲客户端锁且没有请求文件的额外通道。
- 管理器按需求检查已有 Warm Heap，新建前取最近 12 次至少加载了 30 个依赖的批检查记录。依赖版本至少出现 3 次且满足 PM_HEAP_MIN_REUSE，候选保留依赖闭合部分。至少 30 个稳定节点、剩余时间至少 1800 秒且每节点至少预留 40 秒时才尝试自动构建。每个版本集合自动尝试一次。这是保守启发式，正式验证依旧使用原生检查。
- `./pm build --periodic` 默认对未完成选集返回 `periodic_disabled`。生成阶段手工构建和完整选集请求返回 `supervisor_validation`，两者都不产生新凭据。打开周期构建后基线保留最近 90 分钟兼容快照保护，自适应模式还考虑重建、排队和预算。离线历史回放显式开启周期构建。
- 复现方法及结果见 [Refine 资源回放](../../docs/pm-v5/CAPACITY-REPLAY-20261225.md)。离线步骤只恢复归档的证明输入及其依赖，不产生新的 Campaign 证明进度。


### 动态分工和复盘

主线程可用 `./pm plan main` 起步，按需启动原生子线程，用 `./pm join peer` 登记，再用 `./pm assign peer c0001 --from main` 转移任务。回收前先完成在途检查，执行 `./pm retire peer --to main` 并关闭对应线程。看板命令只管理分工。已采纳目标保留历史归属，若失效则由接手者负责。

用 `./pm brief [NAME]` 查看少量建议和最近事件，`--since SEQ` 逐页追踪，`./pm unneed NAME ID PROVIDER` 撤销需求。`caller_last_input` 显示调用线程本轮最近一次输入回执（含缓存），约 30 秒刷新，允许缺失。建议按已声明需求计算，不能替代形式依赖或检查。恢复时按需读取完整目标和诊断。

在仓库根目录执行 `python3 -B -m regen.v5.campaign_profile reports/RUN`，可传多个目录。每 1800 秒汇总净采纳量、检查、资源及响应指标。输入含缓存，响应线程数按窗口去重。最后一段可不足半小时。旧记录缺失释放事件时占槽估算可能偏高。

### 2026-12-26 调度实验

策略均通过环境变量传给容器。A、B、C 分别设置 `PM_MAX_AGENTS=3/4/6`，固定 `PM_NATIVE_SLOTS=4`，使用 `PM_SCHEDULER=baseline`、`PM_HEAP_STRATEGY=baseline`。D 与 C 相同，改用 `PM_SCHEDULER=adaptive`。E 在 D 上再设置 `PM_HEAP_STRATEGY=net`。日常运行仍可设置 `PM_NATIVE_SLOTS=auto`。精确续跑要保持原配置，启动时会核对记录的调度选项。

- 两种调度模式都只用 `build.lock` 做互斥。构建者持有有效代次租约、确实需要释放容量并拿到客户端锁后才能请求释放对应服务。队列按阻塞原因预检，状态变化时记录 `job_preflight_wait`，实际领取后因路由延后则记录 `job_deferred`。路由前不生成候选 Theory 文件或 manifest。资源释放时发布可合并的唤醒通知，Resident 等待保留 15 秒兜底重试，Build 等待为 30 秒。`native_finished.sources_prepared` 区分是否已经生成源码。
- 依赖加载记录识别直接加载和带 `(required by ...)` 的间接加载。`reload_sample` 排除批次根目标，`context_cost` 按服务代次和递归依赖版本统计。间接加载标记不替代显式目标加载或部分验收凭据。
- `PM_PROBE_POLICY=A/B/C/D` 依次代表单普通通道、空闲借用、前缀优先和预计完成时间优先。两种调度模式默认都用 D。每个服务代次保留至多 64 个按上下文、完整前缀和恢复位置区分的加载耗时样本。借用长通道时可参考主通道的相同加载样本，缓存命中只认各自的当前代次。普通请求始终保留原 ML 超时标记。预测只读取当前代次提示。可独立启用 `PM_ELASTIC_PROBE=1`，每 10 秒观察一次，连续两次有至少两项等待且最久超过 8 秒、无正式任务积压并有可用资源时，尝试增加一个普通通道。空闲 120 秒后请求回收。该开关不用于 A–E。
- `net` 按最近 64 次发生依赖重载的记录，取成功样本、传递版本和独立服务代次。首次需求按同一服务代次计算，历史重复需求按一半权重估计。构建代价下限为每项 10 秒，每次切换估计 30 秒。只在净收益为正且剩余预算足够时新建。这些系数是待校准的启发式估计。旧镜像仍须通过版本和原生验证。
- `PM_ORDER_BY_CONTEXT=1` 开启就绪任务排序，等待满 300 秒或临近截止时按提交时间优先。`PM_PROVIDER_UPDATES=1` 让 `pm brief NAME` 按角色返回最多 6 项尚未读过的草稿或采纳版本，通用事件仍使用 `--since`。`PM_REUSE_ADVICE=1` 让 `pm advise` 显示相同上下文的重复声明和高成本候选。这三项分别消融，默认关闭。建议不自动改写证明或分工。
- 明确的模型额度错误会停止重试并冻结新领取。`PM_QUOTA_DRAIN_SECONDS` 默认 120，实际排空不能超过剩余预算，记录在 `log/quota-drain.json`。额度停止仍需通过归档、会话和选集校验才能续跑。缺失用量不会补零。

在仓库根目录执行以下断网测试。阶段回放需要原容器、原始检查点和对应只读 Isabelle 挂载。回放目录包含历史答案，仅供离线检查，勿挂入模型运行目录。

```bash
python3 -B -m unittest discover -s regen/v5 -t .
bash regen/v5/gate-smoke.sh
bash regen/v5/supervisor-smoke.sh
PM_SCHEDULER=adaptive PM_SMOKE_QUOTA=1 bash regen/v5/supervisor-smoke.sh
bash regen/v5/validation-smoke.sh CHECKER_ASSETS FOUNDATION_CACHE
run=reports/proofmason-refine-adaptive-a6-auto-8h-20261225-warm-002
python3 -B -m regen.v5.campaign_profile "$run"
python3 -B -m regen.v5.replay_probe "$run"
python3 -B -m regen.v5.replay_segment "$run" reports/check-inputs --prepare-only
python3 -B -m regen.v5.replay_segment "$run" reports/segment-a --scheduler baseline --mode historical
python3 -B -m regen.v5.replay_segment "$run" reports/segment-b --scheduler adaptive --mode asap
```

`replay_probe` 固定历史占用和已观测的缓存变化，只统计各策略的分流决策，无法预测新排队时间。`replay_segment` 按归档的正式检查顺序串行验证，历史模式按原提交时间释放请求，尽快模式跳过到达间隔。两者都使用原构建决策时刻，独立墙钟上限 `--budget` 默认 18,000 秒，`--slots` 默认 4，可用 `--stop-after c0059` 截断。回放覆盖原生验证与发布，未模拟模型思考及全部 Worker 竞争。比较耗时应在相同模式、版本、资源和输入下进行。

### Native peer context

New ProofMason prompts request `fork_turns="none"` for every fresh spawn.
An existing thread resumes with its own history. Exact restores preserve frozen
prompts. Updated ProofMason restores add the spawn instructions for new peers.
This policy depends on the coordinator's actual tool arguments.

Workers read the shared rules from /task/PROMPT.md, then run
`PM_AGENT=lookup ./pm handoff lookup` in /work. Register the role first.
The read-only packet lists up to 64 open IDs, pending checks, four focus goals,
six selected providers (explicit needs first) and four shared lemma hints.
Use `--target ID` to refresh a single owned goal after a transfer. Check
`./pm tasks NAME` for overflow and poll jobs before submitting. Search hits are
lexical suggestions. Check full library imports and current versions before use.
Each worker_handoff event records the role, calling thread, focus IDs, board
sequence, packet digest and byte count. These bytes exclude the static rules.

Run the offline comparison with a local Linux campaign image containing Python
and the campaign Codex executables. The fixture uses a dummy credential, a
loopback Responses server and a one-contract synthetic board.

```sh
bin=$(dirname "$(command -v codex)")
docker run --rm --network none --memory 1g \
  -v "$bin/codex:/runtime/codex:ro" \
  -v "$bin/codex-code-mode-host:/runtime/codex-code-mode-host:ro" \
  -v "$PWD/regen/v5:/src:ro" "$IMAGE" python3 -B /src/spawn_smoke.py
python3 -B regen/v5/audit_spawn.py "$CODEX_HOME"
```

Use a dedicated closed campaign home for the audit. It requires a child, a
matching number of explicit none calls, known parents and zero shared tool
output call IDs across parent and child. It counts both function and custom
tool results. It will flag failed attempts or imported pre-policy sessions for
review. No conversation text is emitted. For end-to-end comparisons also
measure first response input, uncached input, first compaction, handoff reads
and accepted goals under identical budgets. The mock reports serialized JSON
size only and cannot establish token savings or proof throughput.

### Knowledge provenance

Keep one PM_ATTEMPT per candidate through evaluation and submission, and
preserve CODEX_THREAD_ID. Example for a helper discovered via a message
and then retrieved through the catalog (replace the example identifiers).

```sh
export PM_AGENT=lookup PM_ATTEMPT=lookup-c0059-v3
./pm find helper --target c0059 --receipt
# Save the returned retrieval_id and the chosen hit_id as RETRIEVAL_ID and HIT_ID.
export PM_ATTEMPT=lookup-c0059-v4
./pm decision c0059 c0001 import --name helper --source direct_message --source library_retrieval \
  --retrieval "$RETRIEVAL_ID" --hit "$HIT_ID"
./pm submit candidate.json --auto
```

For an individual shared descriptor use its full Library_HASH as provider and
`./pm get-library Library_HASH --target ID`. For independent derivation use
`./pm decision ID - local --source local_context --name NAME`. Other routes
include shared_file and isabelle_query. A route describes discovery, while
import/template/local/reject/draft describes the decision. Use a new attempt
after revision. Legacy decisions remain valid with unknown sources.

Run `python3 -B regen/v5/knowledge.py RUN/log/timeline.jsonl` on a complete
single campaign timeline, adding `--details` for individual decisions and
receipts. The join uses thread (agent fallback), attempt and target, then
job and native run including retries. Late, missing or ambiguous links stay
unattributed. The most recent pre-submission choice for a provider and lemma
wins within the attempt. Replacements and invalidations remove prior credit.

* Sources are agent declarations. Matching earlier catalog hits, handoff hints,
  descriptor reads and completed probes are recorded separately by event ID.
  A probe is target-level evidence only. Messages, file use and local reasoning
  are self-reported. An optional hashed reference is a correlation hint.
* Decision counts include rejected options on surviving candidates. Outcome
  fields describe the candidate, even when a particular helper was rejected.
* Edge counts use unique current consumer/provider pairs. Attribution requires
  a verified and selected import with matching version. Combined source sets
  are disjoint buckets. Unexplained edges stay unknown. A newly published
  library in an atomic batch is separate from a previously selected one.
  Historical commits without edge telemetry are reported as missing coverage.
* Direct dependencies establish declared inputs. Neither a declaration nor a
  successful check establishes kernel use of a particular lemma. Estimating
  causal benefit requires controlled changes to retrieval availability.

### Collaboration evidence

All four channels remain enabled. See the [logging protocol and historical
check](../../docs/pm-v5/COLLABORATION-EVIDENCE.md). Use
`python3 -B regen/v5/collaboration.py RUN --details` on a completed campaign.
The optional dedicated Codex home adds native envelope counts. Explicit
artifact and exchange receipts are separate from those counts. Ordinary
shell reads are outside receipt coverage.

For a target-level L1–L4 report, run
`python3 -B -m regen.v5.analysis RUN --output NEW_PRIVATE_DIRECTORY`.
See the [evidence rules, historical groups and results](../../docs/pm-v5/collaboration-analysis/README.md).
Direct reads via `pm show ID --target CONSUMER` are separate from library hits.
Decisions can repeat `--ref` to retain multiple handoffs.

### Tracking knowledge across targets

A selected generated fact retrieved for another target can be explicitly linked
from the same campaign, role and thread. Keep the original retrieval and hit IDs.
For example, after finding a helper in c0001 while working on c0002, record
its later use in c0003 with the following command.

```sh
export PM_ATTEMPT=lookup-c0003-v1
./pm decision c0003 c0001 import --name helper --source library_retrieval \
  --from-target c0002 --retrieval "$RETRIEVAL_ID" --hit "$HIT_ID"
```

This requires a current, matching published version. Re-query contextual facts,
drafts and legacy receipts lacking state. Without `--from-target` the original
target binding remains mandatory. Access history never imports a provider or
automatically injects text into prompts. The [analysis report](../../docs/pm-v5/collaboration-analysis/README.md)
describes the two extra private outputs, `accesses.jsonl` and
`knowledge_paths.jsonl`, including the limits of first-observed search evidence.
