# 2026-12-30 · Isabelle 复现验证记录

本次只验证实现能否运行。未运行完整 RQ1，不据此比较成功率、成本或扩展性。以下报告路径相对工作树根目录，仅在本机归档。控制命令见 [README](README.md)。

## 真实模型、真实 Refine 规约

在冻结 Refine 语义基座上按原顺序取前 8 项，无额外证明输入，二者 benchmark.json SHA-256 均为 `e15af3e6f36b53b763321272e9893ac02bde45a2e74c7942e314409ce7bd4885`。取前 8 项只是管线测试，可能缺少仓库其他目标提供的依赖。两组顺序运行，每组 180 秒，gpt-6.3-astra medium，主会话及 7 名子 Agent，共享 4 个 Isabelle 槽。

| 观察 | AlphaProof Code-inspired | Agent Hunt-style |
| --- | --- | --- |
| 协作行为 | 3 次组队，2 名 Lead 分配 8 个目标给 3 名 Worker | 8 名猎手各锁定一个目标 |
| 截止选集 | w1 提交 c0001，Integrator 选入 | h2 完成并领取 c0001 悬赏 |
| 断网冷重放 | 1/8，c0001 | 1/8，c0001 |
| 正式检查次数 / Probe 完成次数 | 4 / 20 | 4 / 112 |
| 检查槽观测峰值 | 3 | 2 |
| 归档检查 | 哈希一致，尾部用量未知 | 哈希一致，尾部用量未知，槽 2 缺少一次释放记录 |

两份 c0001（checkValidIPCBuffer_corres）由不同会话生成，重建的理论文件哈希不同。两组都曾尝试 c0008，检查器报告 lookupSlotForThread_corres 未定义。未根据报错为任何一组补充证明或提示。短测没有出现自主发布子悬赏的事件，不能据此推断跨人协作效果。

证据目录为 `reports/pm-internal/rq1-refine-pilot-c3wdasgo/`。其中 input.json 为输入，alpha/ 与 hunt/ 各自包含 task、work、log。截止时未完成全仓，Basic 原始 validation_status 为 not_started。保存的 alpha-recheck.json 和 hunt-recheck.json 分别是对原截止选集执行全新 check-batch、accept、build 的外部回执，不修改原始日志。两组 independent_audit 字段仍为 pending。log_integrity 均为 review，禁止用于等成本结论。

## 其他验证

- 微型真实模型试跑归档为 `reports/pm-internal/rq1-pilot-qh7_1khx/`。Alpha 使用 5 个会话，Hunt 使用 4 个。两组 2/2，监督器冷构建通过。这一轮早于协调工具增加线程绑定，不能用于验证线程约束。
- 最终版断网脚本归档为 `reports/pm-internal/rq1-isabelle-smoke-IP8yirL9/`。两组均通过 2/2 冷构建和账本审计。Hunt 的 h1 证明首题，锁持有人 h3 领取 1000 积分，辅助引理提供者 h2 领取 50 积分，第二题导入第一题。该情形由脚本显式构造，不计入模型成绩。
- 287 目标 Refine 待运行目录为 `reports/pm-internal/rq1-refine-staged-Xfv4mHvp/{alpha,hunt}`。只完成准备。两组 manifest 仅在 task 下的 PROMPT.md、CONTINUE.txt、METHOD.md、method.json 有差异。正式启动需另行记录定价、运行次序、资源配额和审计方案。
