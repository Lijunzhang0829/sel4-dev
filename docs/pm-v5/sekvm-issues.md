# SeKVM / Coq Basic 迁移记录

2026-12-31，机器 B，时间使用 UTC。工作区 /data/zljj/pm-basic-coq，独立于已暂停的 Lowering。参见 [CLI 与复现步骤](../../internal/rq1_basic/coq/README.md)。使用 [Spoq 的 SeKVM Proof](https://github.com/columbia/osdi23-paper114-ae/tree/7547d8c7e573cdc2d4b5be851dc3ebe342b8ce55/verification/SeKVMProof/Proof)。上游包 SHA-256 为 7868d0ff2b6e6526a737b957b6973e938226654d92a8d32e6159b443d5b2bc3b。

## 版本和已发现的问题

| 问题 | 处理与边界 |
|---|---|
| Debian 镜像的 libc6 与仓库中的 libc6-dev 补丁号不一致 | 隔离镜像使用 Debian 签名包，提取所需 Coq 二进制、标准库和 OCaml 运行时。实测 Coq 8.16.1 + OCaml 4.13.1。运行镜像 sha256:492d1fcf94cfaaa837645edc73fcfb1003017f8e7506acb5d7ea90f9f8f6cb53 |
| LayerSem 包含不参与构建的 Asm/Extr.v | 按 _CoqProject 清单打包 20 个模块，另计主工程 316 个基础模块 |
| 证明源有一处 Proof 与 Qed 同行 | 在原库中确定边界，从归档再做独立逐文件对照。两种检查均覆盖 851 个声明 |
| 目标依赖泄漏 | 仅挂载 336 个固定模块的源码和对象。生成时保留标记，未选入目标不被当作假设。声明普查用 Abort，证明验收使用完整 Qed |
| CommonLib.v 第 111 和 204 行使用 Admitted | 上游对照版保留，由 strict.py 在单独副本证明 shiftl_ge0_if'、of_N_shiftr。保留原 prop、land_leN_if、lor_leN_if 等显式接口假设，报告依赖。不能按零公理基准解释 |
| 单次 Probe 多条查询曾被拒 | v2 在目标语句之前预热 coqtop，允许最多八条只读查询。Resident 在内存复用通过验证的完整模块哈希，重启后重验 |
| 同时接受基于旧快照的选集 | 持锁拒绝旧回执，调用方重检。允许并行试验，提交会串行化 |
| 原版参考证明重放较慢 | pm-sekvm-replay 独立运行。完成标志为 logs/replay.exit 等于 0 且 logs/replay 含 REFERENCE_OK。基础构建和声明普查均不能替代此检查 |

## 初版试生成

19:00:09–19:02:20，GPT-6.3 Astra low，单 Agent，四槽，容器 4 CPU、12 GiB。选定的 s0001–s0004 与 s0714 全部重编译并通过 coqchk -norec，包含一条依赖同文件早先生成引理的组合证明。使用上游原版基础库。模型报告输入 359,548，其中缓存 347,413，输出 1,909。运行目录 runs/p1，审计目录 runs/p1/audit.qbkkaech。

## 性能和并发

开发版单次同输入探测为冷 1.449 s、热 0.104 s、关闭缓存 1.631 s。Resident 首次检查 1.074 s、相同文件命中 0.090 s。仅为功能性样本，受宿主负载影响。四服务占满时第五个检查在 2 s 截止后失败，停止后占用归零。回归覆盖缺失依赖拒绝、并发冲突、局部失败、替换、重启检查点和重新构建。四槽是单一实验工作区上限，不限制其他实验或宿主进程。

本地证据目录为 reports/pm-internal/coq-sekvm。生成沙箱不挂载该目录。两次小规模试验均不能计作 RQ1 完整运行。

## 严格版与第二轮试生成

机器 B 的 /data/zljj/pm-basic-coq/strict 使用任务哈希 58b2afb0de4cf01c6539549000d79b0ee83fb6d33c67ed0a80dfb145bc1b46ef。freeze.sha256 绑定 CLI、后端、任务和试验脚本。校验清单仅标识该候选版本，尚未批准为 RQ1 正式基线。

19:11:04–19:12:46，同模型、同配置，独立工作目录。生成 s0005–s0008 和 s0714，独立重放 5/5。输入 249,231，其中缓存 237,689，输出 2,058。运行目录 strict/runs/p2，审计目录 strict/runs/p2/audit.A34PxmUo。新 Probe 支持常驻 coqtop。两轮任务有差异，不根据时间或模型用量推断加速比例。

合并结果仅用于兼容性验证。两组选集仅 s0714 重复，保留第二轮该项，另八项直接合并。在严格版新工作目录下 check-batch、accept、build、export 后比对内容一致，9 条均通过。证据在 strict/logs/union 与 strict/logs/union-assumptions。两个函数来自 Accessors，分别为 get_cur_vcpu_id 和 get_cur_vmid，每个函数都包含代码证明和三条精化引理。抽样偏向较短的访问函数，未体现循环、复杂内存操作或整仓并行协作的难度。

严格版 Print Assumptions 输出中，s0714 对全局假设闭合。六条精化引理依赖 Coqlib.prop。两条代码证明还依赖 InlineAsms_init、vm_signature、vm_pubkey、shared_kvm、shared_vcpu 与三项 _host_dabt_* 接口。未发现对原有两处 Admitted 的依赖。严格版 Resident 的单次首次检查和缓存命中分别为 1.311 s 和 0.156 s。

## 2026-12-31 19:16:24 UTC 验收

严格版源文件独立还原 851/851，声明原位检查 851/851，递归 coqchk 基础模块 336/336，无依赖 type-in-type、未检查递归或跳过正性检查的报告。四槽、集成和 7 项单元测试通过。Probe 首次、同目标前缀复用、关闭复用分别为 1.160、0.105、1.262 秒。完整性清单 freeze.sha256 自身 SHA-256 为 8e12338e54a6ac55c39c83971f20a5bc45c836dc4d2906c42186909dbc3ffe20。

独立上游对照在该时间点完成 58/422 个目标文件，仍在运行，日志未发现编译错误，未据此声明全库参考证明通过。机器 B 上可通过 docker logs --tail 20 pm-sekvm-replay 查看。结束后在 /data/zljj/pm-basic-coq/logs 下核对 replay.exit 与 replay。此任务不调用模型。
