# 附录素材 · 一条证明在检查时，另一条能否继续写？

## 两条证明和一个 Isabelle 检查槽

设 A、B 是同一 theory 中的两条独立引理。agent 提交 A 后，ProofMason 为这次检查保存草稿快照并返回任务编号。Isabelle 检查快照中的 A，agent 可以查阅已有事实并编辑未被这次检查占用的 B。即使 B 的草稿随后发生变化，A 的回执仍只对应提交时的版本。只有一个原生检查槽时，写 B 可以与检查 A 重叠，检查 B 则要等槽释放。[异步文档接口](../../regen/proofmason/parallel_file_planner.py) · [并行编辑的回归用例](../../regen/tests/current/test_async_document_checks.py)

**当前实现。** 假设 agent 正在写 B 的第三行，这时 A 检查完成。执行器把 A 的结果写入任务目录，并唤醒已经在等待这个任务的调用。如果 agent 正在写 B，完成事件不会作为新消息插入正在生成的文本。agent 可以写完 B，再用 `get_check_result` 读取 A 的回执。如果下一步已经依赖 A，可以调用 `wait_checks`；A 已经结束时，该调用立即返回。会话结束前需收取待处理结果。任务结束既可能得到通过，也可能得到具体的证明错误或未判定结果。[执行器](../../regen/checker/check_executor.py) · [结果读取入口](../../regen/checker/theory_controller.py)

## BilbyFS 003 中的一条查询等了多久

机器 B 的实验 `ours-bilbyfs-astra-low48h-timeout0-machine-b-20261202-003` 使用 BilbyFS 005 输入、一个原生检查槽和新进程检查协议，单次检查受整轮实验预算约束。2026 年 12 月 2 日，`Byte_Range_Algebra` 会话发出一次长等待。随后的一条静态查询在 03:40:06 UTC 到达通信层，直到 05:47:40 才开始执行，执行本身约用 1.7 秒。查询无需占用 Isabelle 槽，但它排在等待回调之后。原生检查在后台异步运行，仍可能在工具派发层发生阻塞。

这批的第四个候选约两小时后收到 Poly/ML 的 `Run out of store`，逐项回执将其标为 RED。这类结果只能说明该次检查未能判定候选。另一条引理的离线重放还说明了耗时标记的局限：启用并行证明时，脚本可以先打印结束标记，Isabelle 随后仍须等待后台证明完成，才能审计定理。计时应区分脚本返回、后台证明完成和审计完成。

机器 B 的原始证据根目录为 `/data/zljj/regen-runs/ours-bilbyfs-astra-low48h-timeout0-machine-b-20261202-003/`。工具到达和实际执行时间见 `proof/parallel-sessions/441e281d1b404b159a03d65dcd3e9902/Byte_Range_Algebra/session-transcript.jsonl` 的第 119、412、416、417 行。原生错误见 `proof/theories/Byte_Range_Algebra/batch-requests/000001/independent-entries/000004/isabelle/Batch_Check_d29962cf64c50c53.log`。离线重放的源码和计时需在正式引用前一并归档。

## 更新后的交付方式与验收条件

BilbyFS 003 使用的是旧部署。更新后的本地 harness 让等待中的会话处理队首可独立执行的请求，包括静态事实查询和读取检查回执。原等待保留自己的调用编号。若 agent 正在编辑 B，而 A 在此时完成，文档控制器会在 B 的保存回执中附上一次 `completed_checks`。该提示包含任务编号、theory、任务状态和已有的证明判定，详细诊断保留在 A 的原始回执里。agent 可以自行决定先修 A 还是继续 B。[通信层回归用例](../../regen/tests/current/test_workspace_event_pump.py) · [通知交付用例](../../regen/tests/current/test_async_document_checks.py)

验收可以用两条引理完成。让 A 的检查在 B 编辑过程中结束，核对 B 的编辑完整保存，A 的回执绑定原快照，同一次完成只提示一次。再让 agent 先等待 A、后发出一条静态查询，核对查询在 A 完成前返回。另行验证单个候选预算到期或资源耗尽时，监督程序能释放槽、保留已验收证明，并向 agent 返回“未判定”及原因。若改变正式实验的单次时限，应在启动前固定比较协议。
