# 同 Harness 对照实验前的日志审查

2026-12-19。范围为 proofmason-v5 工作树 e72c6043 加未提交优化，以及 12 月 17 日机器 A 的两次历史实验。本文为设计与准入审查，未修改实验执行路径。两组历史工具有差别，不能用来估计共享 Harness 后的方法效应。

## 可复查证据

[只读审计脚本](audit-logs.py) 与 [结果](log-audit.json)。在本工作树根目录运行以下命令。如需核对会话，在末尾追加 --sessions 和按报告顺序排列的两个专用 sessions 目录。没有会话时 session_diff 为 null。脚本只输出聚合值，不导出对话、凭据或证明文本。

```sh
python3 -B docs/pm-v5/audit-logs.py reports/codex-open*2h*001 reports/refine-v5*2h*001
```

|历史观测|Codex 同规划|v5|
|---|---:|---:|
|不同 response_id|1963|1397|
|逐响应已知总 Token|239944055|172928822|
|逐次汇总中可见总 Token|239944055|169397149，另一次为未知|
|与专用会话 ID 集合及四项计量不符|0|0|
|按启动时间窗口与所记 invocation 不符|0|26 条，共 3531673 Token|
|可能有未上报尾账|是|是|
|原生操作启动含 thread_id，含 generate 和 build|0/210|0/58|
|完成 Probe 中有排队字段|0/699|1274/1274|
|CLI error 行，不能视为独立网络事故次数|0|78|
|通过、入选、历史最大兼容构建|174、174、142|160、155、155|
|主管成功冻结构建|否|是|

四项为输入、缓存输入、输出、总计。核对使用可读的 metrics/events.jsonl 投影和专用会话的 token_usage_record。metrics/manifest.json 和不可变事件由 root 持有，当前宿主用户无权读取，因此未核对投影与不可变文件是否完全一致。两组会话均留在临时专用目录，报告本身不足以独立完成三方对账。最大兼容构建按成功记录和 manifest.inputs 与截止选集逐项比较，仅为日志审计，不能代替独立冷审计。

## P0 缺口与验收

|工作|现有证据和风险|下一轮前应通过的验收|
|---|---|---|
|Campaign Token|[采集器](../../regen/v5/tooling/vero/isabelle/response_usage.py) 已修 resume 绑定。[主管](../../regen/v5/task/agent_harness_campaign.py) 仍无整场汇总。将两组启动事件分别写入临时 EventLog 调用 reconcile_usage，均复现 KeyError 'source'。该函数还假定 agent_events.jsonl 和 terminal.status，主管实际使用 events-NNNN.jsonl 和 returncode|持久化每次真实 CLI 日志相对路径、开始结束、返回码、中断原因、绑定代次。主管退出前从权威事件按 campaign 和 response_id 去重，重读专用会话校验，冲突报错，未知字段保留 null。恢复重放两次结果一致。独立记录 cutoff 前后出现的计量与未知尾账|
|统一身份|worker 名、计划 owner、线程、job、native run、probe run 分散。恢复可换调用 ID，转交可换 owner|每次提交显式传递 actor、target_ids、attempt、job、run，跨进程传播。记录实际执行者和提交者。未归属单列，禁止按当前 owner 倒推或把批次总 Token 重复计给每个目标|
|Probe|[客户端](../../regen/v5/work/probe) 已有 lane、wait_seconds、aux_hit 等，但获得锁后才写 running。排队中退出会完全消失。历史 Codex 私有服务漏计过 30 条|统一入口记录 queued、acquired、started、terminal，分开客户端锁与原生执行。记录请求与上下文哈希、目标可空、通道、状态、诊断引用、实际命中。未结束请求单列。finished 不计为证明通过|
|Gate 与 Checker|[native-gate](../../regen/v5/task/bin/native-gate) 只有 flock 和 exec。[native.py](../../regen/v5/work/native.py) 的 memory_budget、resident client.lock 和原生进程等待没有独立时间线|分别记录作业等待、内存准入、服务锁、槽位、冷启动、加载、执行与释放。常驻服务持槽区间和每个请求忙碌区间分开。exec 后用父监视器或进程生命周期证据识别退出，保留信号转发与锁释放。离线扫区间验证并发不超过四|
|Job|[board.py](../../regen/v5/work/board.py) 反复覆盖同一 JSON，重领后旧 started 和 run 可能丢失|每次认领有唯一执行 ID，追加 submitted、claimed、started、finished、accepted/conflict、abandoned/reclaimed。直接 check 允许空 job_id。崩溃重试可回放且不重复入选|
|Selection 与 Build|有 checks、清单、失效归档及截止双选集，缺少每次 accept、replace 和发布的可回放时间。通过并不等价于入选|锁内生成 selection_seq、前后清单哈希和增删改集合。用可恢复提交记录或事务避免日志与状态双写分叉。build 绑定开始版本、完成、兼容性、发布/未发布原因和失效。重放最终选集必须等于 cutoff，历史最佳、当前兼容、实际冻结分别报告|
|实验环境|已有 staging 哈希、toolchain 和部分命令，但 Git HEAD 无法标识脏工作树；历史两组 threads 不同|启动时比较实际挂载的共享代码、镜像、Isabelle 版本、堆、组件、threads、parallel_proofs、内存、CPU、槽数、模型、CLI、计划及预算。只允许方法差异白名单，记录工具启动与结束哈希。版本不符标为不可配对|
|网络及恢复|原始 CLI 和 stderr 有信息，网络、限流、进程退出、预算终止未统一关联|事件记录症状、首次/末次、重试、恢复证据、影响线程、主管动作及原因。多条重连合并为事故，成功请求才关闭。区分模型列表刷新与实际推理中断，未知原因不得推断为断网|
|完整性与导出|11 个现有工作流测试通过，未覆盖上述整场审计|主管在容器内以可读权限校验不可变账与投影，导出脱敏计量、清单及哈希到研究用户可读的受限目录。删除临时 HOME 后仍能复核。禁导出 auth、环境密钥与私有推理。非完整运行保留缺口和可用指标范围|

## 统一协议与公平性

同一只读 Harness 提供 Probe、直接检查、批检、常驻、构建、资源门控和计量。两组均允许调用相同底层能力。规划、推荐、协作或管理策略以配置区分，写明本轮研究变量。不能让一组在工作区另起不受记录的服务，再把缺失等待解释成零。开放工具开发另列实验组。两组都在启动前记录能力清单、允许更改的目录和最终工具差异。

建议事件公共字段为 schema_version、campaign_id、event_id、event_type、producer、producer_seq、wall_utc、monotonic_ns、clock_domain。invocation_id、thread_id、logical_agent、owner_at_submit、target_ids、attempt_id、job_id、execution_id、native_run_id、checker_id、generation、parent_event_id 按事件适用性携带。当前 metrics.run_id 是 Campaign，checks.run 是原生作业，迁移时禁止同名混用。一个候选版本的多次基础设施重试共享 attempt_id，每次重领产生新 execution_id，改变候选或依赖版本产生新 attempt。请求和响应多对多时保留关联表。Token 只在响应账累加一次，报告可直接归属、共享、未归属三项。

等待区间按同一时钟域的单调时钟计算。跨域只用 UTC 做关联。并发总耗时、墙钟并集、持槽率和执行忙碌率分开。超时或排队中被终止的请求保留截尾信息，分位数附有效样本数与排除数。建议每 5 秒保存 CPU、RSS、cgroup memory.events、磁盘与 inode，并在服务进出和异常时追加样本。离线可视化无法补回未采集的利用率。

## P1 与 P2 的边界

|下一轮先采集的最小证据|可后置的分析|
|---|---|
|草稿与已选源码按内容寻址保留，声明位置、上下文与父版本；当前 share 只保留最新文本和历史版本号|Helper 稳定身份、重命名、重复和版本谱系|
|检索返回的版本与排序、选择或放弃、引用或模板来源、消费者、原因枚举或 unknown，禁止采集内部思考|构建与复用决策效果。仅凭最终 imports 无法还原被拒绝的候选|
|每次请求闭包指纹、增删边、前缀段命中/淘汰、Checker 代次、预计与实际加载集合、重启原因|上下文增量、冷热重放和缓存收益；历史未记录的实际命中不能事后推定|
|需求、应答、交接、消息类型和收发方 ID、关联 artifact/version，无需消息正文|跨 Agent 协作网络、从供给到消费的延迟|
|固定工具与父堆版本、源码快照、目标名、导入边、回执、执行与等待事件|依赖图、关键路径、资源时间线和受控重放。实际证明依赖需先验证同版本冷重放能否导出所需证明信息，否则在正式运行采集或降低结论强度|

## 实施顺序和预算

按原表逐项加总，P0 为 3.5–4.25 人日，P1 为 3–4.5 人日。前者可作为顺利路径的开发估计。建议额外预留 0.5–1 人日用于共享 Harness 差异清单、采集权限与归档，0.5–1 人日覆盖崩溃断点、重放与配对演练。合计约 4.5–6.25 人日，属于规划估计，未计入新建隔离执行服务或完整 P1 的成本。

1. 先固定事件身份与时间口径，修复 Campaign 对账、原始证据落盘与导出。
2. 在唯一的公共入口接通队列、Gate、Probe、Job 和选集演进，同时保留上述会随进程退出丢失的最小证据。
3. 用离线 CLI 替身和真实 Isabelle 合成依赖链跑双组冒烟。覆盖重复响应、异常断流、跨线程 resume、排队中终止、重领、Provider 替换、构建中新增目标、投影截断、服务重启与低磁盘退出。测试日志本身的额外延迟与字节量。
4. 准入要求为两组固定项一致、无无法解释的会计差额、无丢失的选择变更、正式回执与清单一致、未知尾账显式、排队缺口可定位、无超槽，且离线可重建最终状态。未知尾账不阻止展示已验证覆盖，但应限制精确成本结论。P1 缺少实际命中或选择信息时不发布相应因果结论。

