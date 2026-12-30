# 规划策略的离线筛选与恢复验证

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
保持双方提示词的原始内容，候选组附加恢复指令。bench 会调用各角色的交接脚本。
修改代码后重新分叉。只读 bench 不代表模型已执行或采纳了建议。

候选组在物化时仅对未完成声明运行确定性分组，单目标暂不分组。保留每个目标的
原所有者、在途任务、草稿、选集和既有协作记录。不覆盖 board.theory_of。
每次调用 `python3 -IB /task/replan.py WORKER` 在读锁下更新候选，排除正在运行和排队的
目标，按显式等待关系区分 complete 和 explore。分组是冻结建议，列表各取至多四项。
实际开工前仍需复查任务状态。通知通过续跑提示词由协调者转达，不自动写入旧会话。
仅支持当前 ProofMason，禁用于 Basic、Codex 和冻结引擎。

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
