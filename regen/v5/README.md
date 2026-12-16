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

在专属的 sel4-public:tuned 容器中以 root 执行 `bash /task/launch.sh`，设置非零且未占用的 HARNESS_UID、HARNESS_GID，唯一 CAMPAIGN_ID 和正整数 CAMPAIGN_SECONDS。为该 UID 单独准备已授权的 /agent-home/.codex。不要挂载项目源码、历史结果、宿主 socket 或个人 HOME。内部 Codex 采用原生多 Agent，执行隔离依赖外层容器，勿在宿主运行启动器。由外层按实验环境限制网络及资源。监督器继承 B 的 Astra medium、一个父 Agent 加两个子 Agent、四个 Isabelle 槽位和独占用量采集。已有线程异常退出最多恢复三次，共用原截止时间。低于 15 GiB 或 10000 个可用 inode 停止。宿主机重启后不能自动恢复整个 Campaign。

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

## 实现来源与验证范围

原生候选检查器、常驻服务、Probe ML、四槽门控和监督器沿用机器 B 运行 codex-refine-astra63-medium-w3-c4-24h-20261215-001 的通用工具部分。使用本项目 VERO 的 telemetry 与 response_usage 采集器。未复制任何候选证明、分配表、Agent 笔记或已学习的目标脚本。新旧版运行结果不能直接混合，公平对照应共享冻结的 Harness，并单独计量工具开发成本。

单元测试使用替身检查外部进程边界。smoke.sh 运行真实 Semantic_Base 合成依赖链，supervisor-smoke.sh 使用离线 Codex 替身验证退出与恢复。二者不发起付费模型请求。
