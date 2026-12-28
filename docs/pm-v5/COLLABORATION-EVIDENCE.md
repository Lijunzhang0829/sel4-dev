# ProofMason 四种协作机制的观测设计

本阶段保持任务板、Proof Library、共享文件、原生直接通信全部可用。先观察同一目标上几种机制怎样配合。报告描述关联与证据覆盖，无法据此计算移除某个机制会损失多少通过目标。

## 分析单位与证据边界

| 机制 | 日志与关联键 | 可以核对 | 仍然未知 |
|---|---|---|---|
| Shared Task Board | board_need、assign、share、view、draft_read，按 seq、目标、版本和线程关联 | 需求与最终 imports 交集、转交链、事件页返回、草稿版本 | 阅读后如何改变策略 |
| Proof Library | retrieved、library_read、selection_committed，按消费者、Provider 或 Library 哈希关联 | 检索命中、描述符读取、首次发布与已发布版本引用 | 内核是否使用特定引理 |
| Shared Proof Files | proof_file，按目标、文件 SHA-256、候选版本关联 | 不同角色提供和读取相同字节、完整候选或片段进入最终版本 | 任意 shell 读取、改写、最初作者 |
| Direct Communication | 原生 send_message、收件线程 agent_message、peer_exchange | 去重发送调用、接收记录、双方声明的目标交接 | 正文语义、消息引起的证明变化 |

日志继续使用 timeline.jsonl 的 event_id、utc_ns、thread_id、agent_id、attempt_id、job_id 与 native_run_id。只导出元数据。角色是逻辑名，重用角色时可检查原始事件的 thread_id。事件按追加顺序处理，重复 event_id 只算一次。选择发生替换或失效时更新当前版本。分析会重算最终 selected.json 中每个候选的指纹，遇到不一致即停止。

按以下层次分别解读数据：

1. 暴露。返回过任务板事件、匹配的版本或完成过一次 Probe。查询命中本身不给复用记分。
2. 声明。一次 decision 记录实际发现路径、理由、动作和可选引用。多个来源形成组合。对同一候选、目标、Provider 与引理保留最后一次提交前的决策。
3. 交接。文件按字节匹配，消息按目标、角色方向和一次性引用匹配。消息双方确认属于自报，无法直接与加密原生消息逐条配对。
4. 验证。以任务提交者和 PM_ATTEMPT 关联执行，异步 worker 不继承作者身份。部分成功逐目标处理。当前导入边要求通过验证、正式选择、版本一致。拒绝某引理的候选通过，仅说明候选通过。
5. 因果贡献。必须由后续干预实验估计。

## 记录协议

保持 CODEX_THREAD_ID，每次命令设置 PM_AGENT。候选检索、决策及提交使用同一个唯一 PM_ATTEMPT，修订候选后更换。以下是操作示例，双方分别运行，文件和目标按实际任务替换。

```bash
# 提供方 monad
PM_AGENT=monad ./pm artifact offer c0036 monad/event36.json --candidate
PM_AGENT=monad ./pm exchange send c0036 main
# 把上一步返回的 ID 随原生消息发给 main，接收方以 REF 表示该 ID

# 接收方 main
export PM_AGENT=main PM_ATTEMPT=main-event36-v1
./pm exchange receive c0036 monad --ref "$REF"
./pm artifact read c0036 monad/event36.json --candidate
./pm artifact read c0036 lattice/evlib --batch monad/event36.json
./pm decision c0036 c0126 import --source direct_message --source shared_file --ref "$REF"
```

artifact read 只产生读取回执，继续使用原文件。片段提供方也应先 offer 对应文件。--batch 检查去除首尾空白后的完整片段是否出现在指定目标 proof、aux 或 Library aux 内。--candidate 使用目标键下整个 JSON 项的指纹。相同文件可能有多个提供者，不指定唯一作者。

任务板信息用 --source board_exchange，引用已通过 brief 或 events 返回的事件时用 --ref SEQ。草稿读取用 pm draft PROVIDER VERSION --target TARGET。pm find 返回草稿与已验证内容时按实际采用的内容声明来源。单次决策支持多个 --source 和一个 --ref。额外证据可以按事件 ID 和尝试 ID 回查。只有在传递具体证明知识时记录交接，常规进度消息无需额外命令。

## 报告与复现

```bash
run=reports/proofmason-refine-adaptive-a6-auto-8h-20261225-warm-002
python3 -B regen/v5/collaboration.py "$run" --target c0036 \
  --codex-home "$(cat "$run/home-location")/.codex" \
  --match-file monad/event36.json --match-file lattice/evlib
```

--codex-home 可省略，仅使用该轮专属的本地会话目录。读取 sessions 与 archived_sessions，父线程优先，发送按 call_id 去重，接收仅取收件线程的 MESSAGE 并按消息 ID 去重。只对已知子角色归一化相对路径。发送和接收总量的差不能推导丢包。--details 显示所有目标，--target 只筛选明细，全局分母保持一致。--match-file 仅核对存档文件内容，按参数顺序返回，不计入运行时读取。

[历史复核结果](collaboration-warm-002.json) 覆盖 287 个最终目标。143 次需求形成 142 对不同目标关系，127 对进入最终导入。86 个目标具有提交前需求与导入重合，22 个目标含 Library，二者重合 10 个。剩余 189 个目标未观察到这两种信号，可能仍使用其他渠道。历史文件和双方消息回执缺失时相关指标为 null。原生会话有 857 次发送调用与 843 条收件记录。c0036 由 lattice 转给 monad 再转给 main，四个需求均进入最终导入。归档 monad/event36.json 的目标项完全匹配，lattice/evlib 片段也完整出现。

target_signal_combinations 对最终目标做互斥组合计数。前三类交接信号只取提交前的需求、文件读取和双边消息回执，Library 信号取最终描述符。组合只表达这些信号在同一目标上出现。decision_funnel_by_declared_sources 按决策次数统计，直接导入报告按不同消费者和 Provider 统计，不能混用分母。

## 下一阶段对照设计

先在全功能基线报告日志覆盖、无法关联比例、记录命令开销与输入 Token。检查有无集中漏报，抽样核对多个跨角色目标。先不关闭任何路径。

之后保留任务板与 Proof Library，按共享证明文件自由访问和直接消息两个因素做 2×2 对照。四组都提供相同的正式提交与验证接口。固定题集、预算、模型、Agent 上限、Isabelle 资源和恢复计时，进行重复运行。记录通过数、截止时已发布目标、首次通过时间、依赖等待、重试和 Token。检查 note、draft、工具输出能否替代被关闭渠道。预先规定哪些交付能力允许保留，并分别报告两因素的边际作用和交互作用。
