# Refine 原生检查资源回放

2026-12-25，基于 proofmason-v5 的 571e46cb 及本工作树调度修改。[原始步骤标识、源码摘要、计时与 cgroup 记录](capacity-replay-20261225.json)

## 验证对象

原实验 proofmason-refine-v5-w3-c4-8h-20261224-001，目标 c0034（finaliseCap_corres）。从各自 manifest.inputs 恢复相同的 106 个固定提供方，从 submission.json 恢复两版目标，保留原 allow_partial。重建后逐次核对 source_sha256 与目标检查状态。使用原镜像和只读基础环境，4 槽、34 GiB、memory-swap 34g、无网络、无模型凭据。未续写原实验。

|运行|ff179c72 秒|43b8aa78 秒|每次加载 Goal 数|容器峰值 GiB|
|---|---:|---:|---:|---:|
|原实验冷检查|1278.699|1250.862|107|原整场 28.20|
|构建 Heap 后显式指定 Resident|26.219|31.886|1|22.40|
|新容器自动管理、2 Probe|25.196|30.428|1|20.24|
|新容器自动管理、3 Probe 起步|25.982|30.137|1|20.20|

三组重放均保持两版原始源码哈希及 failed 状态，未给目标新增通过记录。逐次加载列表只有 c0034。检查耗时来自原生回执，不含管理器启动、重排队、镜像复制和 Probe 预热。第一组在开发阶段使用原 Resident 入口构建 Heap，后两组在新容器中加载这份可信 Heap，经过修改后的实际提交、Worker、自动路由及 Resident 管理入口。两组第一个任务均因启动等待退回 3 次，正式尝试各 1 次，第二个任务均未退回。未验证完整 8 小时吞吐改善。

首次 Heap 保存耗时 1114.504 秒，文件 87,411,122 字节。这里为对比而显式创建，不能据此认为自动策略必然在这两次请求前建好 Heap。自动创建的版本筛选由回归测试覆盖。复用既有 Heap 的选择、内容校验与加载经过真实 Isabelle 验证。

## 内存与故障判断

三组 cgroup 的 memory.events 中 max、oom、oom_kill 和 oom_group_kill 均为 0。原容器也没有 OOM 记录。第一组在构建期间额外运行两个真实 Probe 和一次大任务准入探针。18+7+7 GiB 预留后，额外申请 18 GiB 的探针在 30.19 秒后返回 75，未启动子进程。第一组附加 Probe 的 docker exec 在主容器正常退出后报告 137，两个 Probe 先前均已成功，容器收尾采样无 OOM。第三组从 3 个 Probe 服务开始，验证 probe_release_requested 后才认可回放成功。

结论仅覆盖记录的输入、两条小型探索请求和受控并发。没有还原原先其他 Agent 的进程堆、复杂 Probe 脚本、网络状态、调度时序和模型上下文。内存预留继续保持原值。后续整场运行应同时报告 job_deferred、等待时间、实际加载列表、内存峰值、OOM 计数和有效通过数。

## 复跑

在 v5 工作树根目录执行。需要保留原实验容器的 inspect 元数据、实验输入及原父环境。目标目录必须不存在。此命令重建一次 Heap 并经管理器重放，不调用模型。

```bash
run=reports/proofmason-refine-v5-w3-c4-8h-20261224-001
python3 -B -m regen.v5.replay_step "$run" "$(mktemp -d)/inputs" ff179c 43b8aa --managed --probes 3
python3 -B -m unittest discover -s regen/v5 -t .
bash regen/v5/supervisor-smoke.sh
```

已有同一基准、镜像和版本的可信本地检查点时可传入 --saved DIR，目录中应有 result.json 和 heap/。禁止加载来自不可信来源的 ML Heap。若要复核显式 Resident 路径，省略 --managed。首组在 Heap 构建途中才启动 Probe，复跑命令从开始即启动，时间不应逐秒相同。
