# SeKVM 统一终验和 Agent Hunt-style v2

在机器 C 的 ~/pm-lab 下复用冻结的 Basic 和 Codex 0.177.3。stage.py 仅取原 Single/Multi 的启动配置、提示、网络代理脚本与只读运行时。新建空工作区及模型会话，禁止带入原证明。四组的生成和冷验收独立计时。

在本目录执行以下命令。新目录名必须唯一。将 hunt 换为 alpha、single 或 multi 可准备其他组。preflight 仅用于 alpha 和 hunt，测试隔离于生成目录。

```bash
python3 -B stage.py hunt sekvm-hunt-v2-example
bash preflight ~/pm-lab/runs/sekvm-hunt-v2-example
cd ~/pm-lab/runs/sekvm-hunt-v2-example
bash run
```

run 正常结束后自动调用 full-build，输出位于 log/full。旧实验单独重做时，在本目录运行下列命令。第二参数使用新的绝对路径。

```bash
bash full-build "$HOME/pm-lab/runs/sekvm-alpha-s6-c4-12h-20270101-001" "$HOME/pm-lab/timings/alpha-example"
```

终验验证输入绑定和已有协调账本，只在隔离的空状态中载入选集。要求目标集合精确覆盖 851 项。只计一次 pm build --full 的耗时，超时 21600 秒。Coq 逐模块执行 coqc 和 coqchk。核对回执、导出和选集一致后写 FULL_BUILD_OK，exit 为 0。任何部分选集均不得宣称完整通过。生成阶段已完成数另报。

v2 沿用七个同模型角色，定价按公开命题词法复杂度的相对等级分 11 档，每档相差 100。该启发式和按节省时间比例均分的 10% 奖池是本地设计。锁、子悬赏和报价自主选择。辅助引理须随指定父目标被 Basic 接受且 aux 全文匹配才结算，无法证明实际引用。奖励在独立终验前为暂记。未引入跨文件导入、独立辅助引理检查或新模型。共享用户下线程身份属于协议约束。运行配置与代码使用 log/binding 归档。

验证方法为 python3 -B -m unittest test_market。旧运行使用旧版协议，比较时使用同一版 full-build 重建，不修改原记录。
