# ProofMason v4 使用与验收

从 `proofmason-v4` 工作树根目录执行。需要 Python 3.11 以上、Docker、可用的 Isabelle 和已准备的 v2 数据集。下列示例使用本机已有的 Intervaltree 脱敏数据、`sel4-public:tuned` 和 `python:3.11-slim`。数据集、模型配置与实验目录均在 Git 之外。

## 从三个固定目标开始

```bash
src=../semantic-base-repository-planning/intervaltree/build/a-v2-preflight-20261101-001/dataset
bash examples/intervaltree.sh "$src" reports/my-interval-offline
```

输出目录必须是新路径。脚本复制输入，缺少 heap 时重建 Intervaltree_Definitions 和 Intervaltree_Project_Base，只取这两个会话与 HOL、Pure 的 heap 和日志。三个目标分别描述重叠关系对称性、非空区间与自身重叠的等价条件和空区间不与自身重叠。默认使用单 Theory 和固定策略 `by (auto simp: overlaps_def)`，不会调用模型。隔离进程经真实 Socket 写入草稿、提交检查并请求封存。最终验收使用独立目录中的 Isabelle 构建。

如需使用模型完成规划与证明，先确认本机原生 Codex 客户端、相邻的 codex-code-mode-host、登录状态和模型访问权限。以下第二条命令才会调用模型，产生费用。

```bash
python3 examples/pin_codex.py reports/interval-client.json
REGEN_MODEL_CONFIG="$PWD/reports/interval-client.json" \
  bash examples/intervaltree.sh "$src" reports/my-interval-model model
```

本例只允许一次规划和一次生成派发，适合这三个高度相关的目标。若模型拆为多组，生成派发数可能不足，报告会显示阻塞。一般任务按实际规模配置派发和预算。请勿把离线与模型运行写到同一目录。

## 分阶段运行

```bash
dataset=reports/my-interval-offline/dataset
python3 -m regen plan reports/my-plan --dataset "$dataset" --single-theory \
  --spec spec_overlaps_symm --spec spec_overlaps_self_nonempty --spec spec_overlaps_self_empty
python3 -m regen run --help
python3 -m regen resume --help
python3 -m regen recover-close-tail --help
python3 -m regen export reports/my-interval-offline/run reports/verified-source
```

- `plan` 支持 `--single-theory`、`--proposal FILE`、`--model MODEL` 三选一。proposal 使用当前范围的 owner-blind 短 ID。缺省目标范围为完整数据集。`--spec` 接受唯一短名称或唯一 `contract_id`，按范围重新生成输入身份；`--model` 模式下可通过 `--plan-timeout` 与 `--max-continuations` 控制单轮超时与检查点续跑次数。所有路径均须通过声明预检。规划的关键交付物在 `bundle/`，并校验 `transcript/*.meta.json` 确保回执完整性。
- `run RUN --dataset DATASET --bundle PLAN/bundle --limits JSON` 还需指定 `--model` 或 `--worker-command`。模型名精确写作 `gpt-6.2-sol`。复用原有冻结配置和相同参数执行 `resume`。代码、输入、命令或运行环境变化会触发身份校验。模型隔离客户端版本也要保持一致。
- `report.json` 包含状态、覆盖率、模型账本、检索估算、原生消费、证明行数，以及分阶段统计的 `worker_seconds`、`worker_waiting_checker_seconds`（去重叠纯原生等待）、`native_checker_queue_seconds`、`native_checker_execution_seconds`、`background_seal_seconds`、`final_verification_seconds`、`worker_idle_ratio` 与 `campaign_wall_worker_idle_ratio`。退出码 2 表示 partial 或 blocked。仅当收到明确的 `turn.failed` 且结构化状态码/错误码确认为本轮零计费活动前的终端拒绝时，才按零开销闭合（HTTP 429 持久化计数并延迟重调而不阻塞物理 Worker，HTTP 400/401/403 仅标记当前 Theory 阻塞）；重连中断、未知网络错误或已有计费活动的未闭合轮次严格保留待核对操作，须核实后通过 `recover-close-tail` 闭合。
- `export` 校验 `repository-seal.json` 的摘要、构建状态、ROOT 和文件列表。默认要求新版洁净证书（`clean-v2`：封存源码不含 `REGEN_TIMING_*` 标记且内嵌完整 `theory_files` 槽位映射），写出原样 `.thy` 字节与 `export-manifest.json`。对历史证书需显式传入 `--allow-legacy`，系统保留原始封存字节不变（不破坏摘要绑定）并在清单中注明 `export_format: "legacy-v1"` 与具体原因。依赖的基础会话仍须由数据集提供。

## 分段运行与日志验收

见[实验采集、存储管理与 A01–A15 验收](module-plans/05-experiments.md)。分段窗口使用 `segment_wall_seconds`，原有 `wall_seconds` 仍限制整个 Campaign。使用 `status` 查看活跃任务，`audit-cutoff` 冷构建截止快照，`analyze` 在静止边界导出 CSV。

## 计价与限制

- 派发先预留预算，调用 `Popen` 前持久化 `launching`。恢复只自动退还尚未进入启动阶段的预留。明确启动失败可当场退还。已经进入启动阶段却缺少 PID 或最终回执时，保留待核对记录，即使没有 PID 也不能据此推定零费用。
- HTTP 429 的用量、重试次数、下次可派发时间或耗尽决定在同一 SQLite 事务结算。恢复按操作 ID 补放缺失的调度事件，沿用原冷却截止时间。
- 规划用量只有在每份事件流都有匹配摘要、明确未超时、正常退出且轮次完整时才标为完整。其余情况只报告已观测用量。
- `worker_waiting_checker_seconds` 统计 Worker 同步占用或等待原生槽位的区间，以及等待异步检查的实际阻塞区间，合并重叠时间。普通检索和槽位外的准备时间单独排除。

按 [OpenAI API 价格表](https://developers.openai.com/api/docs/pricing/) 2026-12-12 标准短上下文价估算，GPT-6.2 Sol 的每百万 token 输入、缓存命中和输出单价分别为 2、0.10 和 10 美元。

```text
USD = ((input_tokens - cached_input_tokens) * 2
       + cached_input_tokens * 0.10 + output_tokens * 10) / 1_000_000
```

分别查看 `plan/plan-summary.json` 的 planning.price 和 `run/report.json` 的 metrics.model_price_estimate。若规划与生成分开运行，必须合计两个阶段及重试。估算不覆盖长上下文、额外缓存写入、加速档、订阅折算或未回执调用。以实际服务账单为准。模型的 `turn.completed` 可能迟于工具调用。token 上限按回执执行，无法在服务端执行美元硬截断。需严格保证额度时使用服务端已限额的账户。

## 回归入口

```bash
python3 -m unittest -v regen.tests.management.test_pipeline regen.tests.management.test_recovery_boundaries regen.tests.management.test_management_deterministic
```

完整的多模块与原生测试矩阵见 [Management 验收](module-plans/04-generation-management.md)。小案例覆盖执行链路，无法推断大型仓库的证明成功率、并行收益或检索节省。

## 2026-12-12 本机验收记录

在本机 `reports/v4-interval/` 下分别保留了以下独立运行。报告和大体积 heap 不进入 Git。各次测试使用相同三个固定目标，不能把独立运行合并报告为一次全模型成功。

| 运行 | 规划 | 构造 | 结果 |
| --- | --- | --- | --- |
| `run` | 单组 | 固定脚本 | 3/3，整仓通过 |
| `sol2` | 单组 | GPT-6.2 Sol | 3/3，整仓通过，源码见 `sol2-src/` |
| `handoff` | GPT-6.2 Sol | 固定脚本 | 3/3，整仓通过，源码见 `handoff-src/` |
| `e2e` | 复用上述模型规划 | GPT-6.2 Sol | HTTP 429，240 秒后停止，未收到用量回执 |
| `sol` | 单组 | 旧版 Codex 客户端 | HTTP 400，模型目录不可用，无回执 |

客户端 0.177.3 的成功规划回执为 138713 输入、124544 缓存、873 输出，估算 0.0495224 美元。该次在规划报告增加计价字段前运行，另存 `planning-receipts.json`。成功证明回执为 140189 输入、116736 缓存、630 输出，估算 0.0648796 美元。两次有回执调用共 0.114402 美元。两次无回执操作需要独立核对。离线一键脚本另在 `reports/intervaltree-smoke/` 从缺失 heap 的数据副本跑通，源码和汇总分别在 `repository/` 与 `summary.json`。联合回归 71 项通过。
