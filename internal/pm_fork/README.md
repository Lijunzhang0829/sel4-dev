# ProofMason 内部快照与分支测试

此目录只服务于开发迭代。正式的 `regen/v5` 不导入本包。正式工作区按原有白名单生成，`git archive` 通过根目录的 `.gitattributes` 排除本目录和本机实验副本。直接复制整个工作树或推送整个内部开发分支不会应用 `export-ignore`。对外提交应使用导出物或独立的发布分支。

## L1 时间线与 L2 快照

[规划实验指南](PLANNING.md) 介绍 `project --planning`、`pair --planning` 和断网测试。
L1 可以按累计活跃秒查询历史证据。L2 需要真实快照并创建独立可执行分支。
模型调用另由 `launch --live` 控制。所有规划试验代码只在本目录内维护。

## 从磁盘恢复 Resident 和 Probe

机器 A 已为活动时间 `02:10:11` 的暂停点准备两份独立的 Isabelle 子堆包，分别匹配冻结版和当前检查器。下面的命令从已保存的快照创建一个新分支，用实际 Isabelle 检验热恢复，全程不调用模型。每次演练使用新的分支名。启动前的分支也可以留给后续实验。

```bash
base=reports/pm-internal
v=$base/snapshots
cache=$base/heaps
run=proofmason-refine-knowledge-a6-auto-8h-20261228-001
name=pm-reuse-01
stage=$base/$name
python3 -B -m internal.pm_fork list "$v" --hot-cache "$cache"
python3 -B -m internal.pm_fork fork "$v" "$stage" --run "$run" --at 02:10:11 \
    --engine current --context recorded --hot-cache "$cache"
python3 -B -m internal.pm_fork.launch "$stage" --prewarm
docker wait "$name"
python3 -B -m internal.pm_fork check "$v" "$stage"
```

- `--hot-cache DIR` 对 `fork` 和 `pair` 启用自动匹配。匹配时返回 `hot_cache=hit`。缺少兼容包时在临时工作树上断网构建一次，成功后才发布包，返回 `built`。首次构建可能耗时数分钟。单独的构建时间由开发者承担，实际分支的恢复时间仍按 v5 预算计费。仅改动调度和策略代码时通常可复用。修改检查器、父堆、快照或恢复范围会重新匹配。两个版本的 ML 不同时，各自使用匹配的包。
- 希望**只使用指定包，缺失或不匹配时直接失败**，改用 `--hot "$cache/<包摘要>"`。可用 `pair --hot PATH_A --candidate-hot PATH_B` 分别指定。两种方式都拒绝损坏的数据，不会在哈希失败后静默重放。需要旧的冷恢复方式时，另建分支并省略这两个参数。
- `list --hot-cache` 核验磁盘索引和所有文件，列出每个快照的 `hot_packs`。普通 `heaps` 和 `warnings` 描述原始归档，原本没有堆的快照仍显示 0。各包存放在独立的 0700 私有目录，须保留到启动及回执复核完成。禁止使用外部提供的堆。SHA-256 可检测修改，无法确认提供者的身份。
- `capture` 也接受 `--hot-cache`，先将快照提交至快照库，再从一次性分支准备堆。该选项默认使用 `frozen` 和 `recorded`。普通 `fork` 仍默认使用 `full`，因此请在恢复时显式选择相同范围。提前建堆要求暂停点仍有续跑预算。若预算用尽，可先普通捕获，再使用 `fork --duration` 和 `--hot-cache`。周期控制器照常保存快照，不会自动为每段支付建堆开销。

```bash
# 在捕获时准备冻结版子堆
python3 -B -m internal.pm_fork capture "$v" "reports/$run" \
    --context recorded --engine frozen --hot-cache "$cache"

# 或者从已有的、未启动且未装载热缓存的分支显式构建新包
python3 -B -m internal.pm_fork.hot build "$base/iter-144/iter-144-candidate" "$cache"

# 自动准备或复用两份包，创建独立 A/B 分支
python3 -B -m internal.pm_fork pair "$v" "$base/trial-hot-01" \
    --run "$run" --at 02:10:11 --context recorded --hot-cache "$cache"
```

### 持久化范围和校验

1. 旧归档中的选集、Resident 版本依赖和 Probe 输入前缀决定可重建的状态。离线构建器复制私有工作树，挂载只读父环境，使用原资源限制和 Isabelle 槽。它没有模型凭据，不执行旧候选正文。Resident 通过现有 `pm checkpoint` 生成 `PM_Warm`。每条 Probe 通道完成一次前缀预热和逆序命中核验后，保存包含 `base`、`arch` 和有序 `Toplevel.state` 前缀缓存的 `PM_Probe`。
2. 目录名是 `index.json` 的 SHA-256。索引绑定快照、镜像、父环境、基准、选集、检查器、平台和每个文件的摘要。导入及启动前复核。Resident 使用独立文件副本，并在服务内校验实际父堆、源码和每个固定理论。Probe 子堆以只读方式挂载并再次校验。旧进程和锁不复用。
3. 只有 Resident 全部命中、没有重检，且每条 Probe 在新代次中首轮逐项命中、顺序和摘要一致时才交接。核验阶段的 Probe 请求只带空正文，前缀缺失会在执行前失败。之后的正常请求可以添加新前缀。后续服务重启仍按原协议执行。回执中的 `pinned`、`rechecked`、`heap_sha256`、`priming_requests` 和 `passes` 可用于独立检查。
4. 固定的 Resident 理论比原记录的可修改理论限制更强。改写固定目标或其依赖时，自动路由会转至冷检查。旧归档的 Probe 临时命令缓存、在途请求和没有记录的状态无法还原。建堆保留已有分支的所有堆文件，受原 `max_count` 和 `max_gib` 配额限制。磁盘上的私有缓存目录独立计量，不自动清理。

## 最短开发循环

在仓库根目录执行。机器 A 的本地测试对已经准备好。编辑当前工作树中的路由逻辑后，重复以下命令即可。

```bash
python3 -B -m internal.pm_fork.bench reports/pm-internal/iter-144 --current
```

每次只准备一次当前版本的白名单工具，不重新创建会话或加载 Isabelle。两个只读、断网、非特权的 Docker 实例分别执行相同的 Python 测试脚本。二者挂载相同的基准分支 `/work/state`、`/task` 和 `/semantic.json`，不挂载登录信息和会话。默认脚本在真实待处理任务上分别假设服务超时 30 秒仍忙、提前 30 秒空闲，比较 `routing.prediction` 的决策。输出中的等待时间是假设条件下的预测值之和，不能用于声称实际加速。去掉 `--current` 可重复测试创建分支时固定的候选代码。

用 `--driver FILE.py` 更换测试逻辑。驱动用 `sys.path.insert(0, '/work')` 后导入被测模块，向 stdout 写入一个 JSON 值，诊断写入 stderr。使用明确的时间输入和同一批请求。只依赖共享输入，避免读取某一版本独有的笔记目录。每侧限制 1 CPU、1 GiB 和 120 秒。这个快速路径测试 work 下的 Python 逻辑。涉及模型响应变化、ML、主管或并发执行的修改需要独立分支。

## 数据边界

| 入口 | 可以得到的状态 | 约束 |
|---|---|---|
| `project` 和 `compare` | 已提交选集、事务、部分检查、观测用量和活动指标 | 有完整时间线和对应 manifest 的任意累计秒。不能恢复 Agent 和进程 |
| `capture` | 暂停或结束时的独立工作树、工具、任务、会话、看板、Job、草稿、验证日志、语义索引和可用 Heap | 需要已退出的 v5 源容器、专属 Agent Home、完整归档和只读挂载。不会暂停现有实验 |
| `fork` 和 `pair` | 分支目录和下一次调用的恢复账本 | 只接受真实检查点，默认继承累计预算和既有会话身份。已全部完成的归档只供历史分析 |
| `launch --prewarm` | 断网重建回执 | 消耗一个一次性分支，无 Codex 模型、无外部凭据。完成后容器退出，服务不再存活 |
| `launch --live` | 带模型的独立续跑 | 显式授权后启动，有真实费用。预热也计入累计预算 |

仓库仅适配受信任的本地 v5 归档。当前代码覆盖使用 Refine 的正式准备器，无法直接把旧版 Codex CRefine、不同父会话或任意版本的实验迁移成 v5。没有快照的历史时刻无法事后恢复其完整上下文。

快照库为 0700 目录内的 SQLite，按 1 MiB 分块压缩、摘要去重，事务提交。每次仍扫描源文件。分支恢复独立物化，没有可写硬链接。保留原始数字时间、权限和版本摘要，退休旧服务端点及请求。本地运行原件只读。必须保留源容器及其外部环境才能启动，物化和历史投影可以离线完成。程序只复制专属会话历史及选定的 SQLite 状态和 WAL，不复制登录文件、任意用户配置和 shell 快照。**记录中仍可能含敏感内容和实验答案**，只保存在私有磁盘上，不要上传、提交或挂入其他实验。只允许可信工作树和私有快照，不运行不受信任的脚本或 Heap。

## 从暂停点创建实验

```bash
run=proofmason-refine-knowledge-a6-auto-8h-20261228-001
base=reports/pm-internal
v=$base/snapshots
python3 -B -m internal.pm_fork capture "$v" "reports/$run"
python3 -B -m internal.pm_fork list "$v"
python3 -B -m internal.pm_fork project "reports/$run" --at 02:00:00
python3 -B -m internal.pm_fork pair "$v" "$base/trial-01" \
    --run "$run" --at 02:10:11 --context recorded --duration 00:30:00
python3 -B -m internal.pm_fork.bench "$base/trial-01" --current
```

- `--at` 对分支支持累计活动秒、HH:MM:SS，或带时区的检查点完成时间（如 `2026-12-28T10:26:19.194187Z`）。默认拒绝无精确匹配。显式 `--previous` 选择最近且不晚于请求时间的快照，查看返回的实际时间。多分支时用 `--tip ID` 限定祖先链，或用 `--snapshot ID` 替代运行名和时间。
- `--duration` 指从检查点起新增的活动预算，包括预热。省略时继承原截止预算。原预算耗尽后只能显式增加内部测试预算。不会抹去已消费时间。两侧使用相同时间上限。
- `pair` 生成独立 baseline 和 candidate。前者使用冻结引擎，后者从当前工作树按 v5 允许列表复制。保留目标、原 Prompt、初始计划、Agent 上限及 Checker 策略。实际差异写入 `pair.json` 和每个 `log/resume.json`。改变状态格式或 Isabelle 语义需要额外迁移与重验。
- `project --include-selection` 可输出历史证明。避免放入模型目录。窗口是左开右闭，恢复停机时间不计入，重建计入。历史用量按响应记录去重，中断尾账可能未知。两个已运行的分支可用 `python3 -B -m internal.pm_fork compare LEFT RIGHT --start 02:10:11 --end 02:40:11`，须指定两个分支均覆盖的活动时间。

## 语义重建

```bash
stage=$base/try-warm-01
python3 -B -m internal.pm_fork fork "$v" "$stage" --run "$run" --at 02:10:11 \
    --engine current --context recorded
python3 -B -m internal.pm_fork.launch "$stage" --preflight
python3 -B -m internal.pm_fork.launch "$stage" --prewarm
docker wait try-warm-01
python3 -B -m internal.pm_fork check "$v" "$stage"
```

预检检查原镜像、已记录的只读资产、工具、账本、会话和队列。不要在启动前直接编辑分支。两种预热模式均复用 v5 检查器和可用的受信任子 Heap。仅适用于具备预热入口的 choice 工作区。

- 默认 `full` 预热全部已选理论，缺少可用 Heap 时成本可能很高。固定冷检查策略沿用原协议。
- `recorded` 在私有分支的两个预热脚本中插入内部适配逻辑。只加载单个主 Resident 最后记录的、版本一致且依赖闭合的目标，保留全部已验证选集。多 Resident、缺少版本、过期依赖或不兼容的加载器将拒绝执行。需要改用 full 时重建分支。两组对比应使用同一模式。
- 未指定磁盘包时，Probe 从归档的输入前缀重建。验证顺序、数量、代次变化和摘要，不重跑旧候选正文。没有记录的前缀、ML 单步缓存、进程内存、锁、外部 API 请求和模型内部状态无法凭日志复原。
- `check` 验证实际恢复范围和回执。记录模式的 `receipt.targets` 是本次预热数量，`receipt.selected_total` 才是选集总数。恢复不给新目标记分，不能替代最终联合构建。

## 周期检查点与在线边界

```bash
python3 -B -m internal.pm_fork.periodic "$base/trial-01/trial-01-candidate" "$v" \
    --interval 600 --count 2
```

此命令默认仅输出计划。在线启动需显式添加 `--live --auth-file PATH`。单次启动同样使用 `launch STAGE --live --auth-file PATH`。外部凭据只读挂载，需适合整个运行窗口。每次启动使用新分支和容器名。不要同时让分支复用同一外部可写状态。

控制器只向自己刚启动的容器中核验过的主管发送 SIGUSR1。到达间隔后等待主管归档并退出，再捕获和创建下一分支。最后一段保留暂停点。间隔从预热后开始，轮询和收尾有延迟。重启和预热都有开销，不适合高频快照。控制器被中断时容器可能继续运行至主管预算到期，先检查旁边的 `.periodic.jsonl` 和容器状态。不得把它当作透明的在线内存快照。

保留了本地可持久化的线程历史。远端续接、每个子代理是否继续原线程、模型后续选择均无法由离线校验保证。在途 Job 保留供 v5 回收，旧进程不会继续执行。原调度器用墙钟计算队龄及重试日期，停机可影响决策。做确定性代码测试时使用固定时间输入。若无新的模型授权，只使用离线命令。

## 验证

```bash
python3 -B -m unittest discover -s internal/pm_fork -t .
```

机器 A 的实测记录见 [内部验证记录](VALIDATION.md)。

## 协作日志的快速验证

`current` 分支沿用原有任务和计划。对于早期快照，物化时移出本版已停用的 KDP 与仓库重排工具，去掉相应的调度键、环境开关和失效命令提示。保留原归档与 `frozen` 分支。旧的 `current` 分支若仍带废弃调度键，需要重新物化。断网预热会替换主管入口，单靠预热成功无法验证所有在线配置。

以下命令使用本机已有的 `iter-144` 对照、暂停点和一次性分支。换快照时传入相应路径。分支在私有父目录下使用工具的默认文件权限。若额外设置 `umask 077`，建堆容器的非 root 运行用户可能读不到恢复账本。保持私有根目录 0700。

```bash
base=reports/pm-internal
run=proofmason-refine-knowledge-a6-auto-8h-20261228-001
groups=docs/pm-v5/reuse-audit/historical_groups.json
python3 -B -m internal.pm_fork.bench "$base/iter-144" --current --driver internal/pm_fork/collaboration_driver.py
python3 -B -m internal.pm_fork.windows "reports/$run" 1750 4910 7200 --groups "$groups"
python3 -B -m internal.pm_fork.continuity "$base/snapshots" "reports/$run" "$base/pm-collab-144-02" --groups "$groups"
```

- `collaboration_driver.py` 在只读容器中替换写锁和日志接收端，直接调用两版 CLI，比较显示内容、引用和声明摘要。每次传 `--current` 都会测试最新工作树。
- `windows` 从历史原生检查清单重放给定时间的选集，比较当时已交付、整合和保留的证据，统计跨时间点的链接。它只读已归档数据，检查重叠重放的幂等性。旧文件按先前已记录的摘要找回，无法复原当时的文件可见性。
- `continuity` 只接受已完成断网预热的分支。它重跑 `check` 并核对源归档、恢复账本、会话、作业、任务板、选集、草稿和历史时间线前缀，再从还原的工作目录独立计算各明细。只允许预期的预热事件。任何新增证明工作均终止这项比较。此检查针对历史证据一致性，无法说明在线模型恢复后的下一步决策是否相同。
