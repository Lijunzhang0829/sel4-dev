# Basic 在机器 B 上的 X86/Lowering 接入

根目录为 `/data/zljj/pm-basic-lean421`。所有命令在根目录执行。上游版本和去证明流程见[数据说明](../rq1_lowering/README.md)。原始 Basic 归档保持冻结。运行时保留 Lean 4.21.0 独立声明和 Lean 4.37.0 原文件两条路径。

## 实现边界

| 职责 | 入口 | 复用范围 |
|---|---|---|
| 目标 ID、proof / aux / imports 提交结构、显式依赖校验、拓扑排序 | contracts.py | Isabelle 和 Lean 的离线入口共用 |
| 离线加载、全量目标数检查、分派 | replay.py | 两种 checker 共用。加载任务路径与启动命令按后端决定 |
| list、show、status、inspect、export、文件锁、回执、选入、资源读取、lane 和服务通信 | basic_cli.py | 用途与 checker 无关，当前实现由两个 Lean 后端共用。冻结 Isabelle CLI 仍有独立实现 |
| 模块路径、私有名称、原位替换、辅助引理位置、隐式依赖与缓存失效 | lean_inplace.py | Lean 原文件后端。目录、命名空间、工具链、预构建依赖及指纹绑定 X86/Lowering |
| 声明核验、传递公理、独立重编译、内核重放 | Census.lean、leanchecker、lowering_verify.sh | Lean 4.37 原文件后端 |
| 单声明、独立 Goal 模块、环境前缀、重放 | lean_backend.py、Worker.lean、Audit.lean | Lean 4.21 独立目标后端 |
| 理论、locale、父堆、Isabelle 服务和 build | isabelle.py、stage.py、run.sh、basic.patch | Isabelle 适配，调用固定 Basic |

## 运行

```bash
K=internal/rq1_basic
D=reports/pm-internal/x86-lowering
bash "$K/lowering.sh" <<'SH' >selection.json
./pm show x0237 --statement >&2
echo rfl | ./pm check x0237 >files/check
./pm accept "$(cut -d' ' -f1 files/check)"
./pm build >&2
./pm export
SH
python3 -B "$K/replay.py" lean "$D/task/benchmark.json" selection.json
bash "$K/lowering.sh" < "$K/lowering_smoke.sh"
bash "$K/lowering.sh" < "$K/lowering_partial.sh"
```

`lowering.sh` 用固定镜像启动禁网容器，最多 6 CPU、24 GiB。任务、无答案依赖、核验元数据与运行时代码只读。工具链只挂载 bin 和 lib。不挂载原始 Lowering 源码、原始编译产物或答案。会话内通过 `./pm` 操作。退出容器前用 export 保存选集。多 Agent 需要连接同一会话才能共享服务与选集。

`check`、`check-batch` 在已有选集上验证联合结果。支持普通项和以 `:=`、`|`、`where` 开头的完整声明体。辅助声明插在目标声明前，受 Lean 原始位置及可见性限制。显式 `--dep` 校验提供方，不能绕过模块导入或提前引用后面的声明。原始文件依赖还由 Lean 编译处理。部分选入需在检查与选入时均指定 `--partial`。相同作用域下的候选可能互相影响，选集发生变化后要重新检查旧回执。

`probe`、`serve` 保留模块产物和上次成功结果。内容或上游变化会触发相关模块重编译。Checkpoint 记录当前已选批次，启动时通过重新检查恢复。这里的常驻服务是 Python 进程，Lean 编译按需启动。没有逐 tactic 的交互状态恢复。原位 raw 查询需要目标 ID，仅接受单行 #check、#print、#reduce。

## 验收

部分检查允许未选目标保持占位。选中目标按定义模块匹配私有/公开名称、类型哈希和传递公理，拒绝 sorryAx。全量验收需要 654 条证明。以下命令接收完整导出的 JSON，在新的隔离环境中重建 13 个模块并执行 leanchecker。

```bash
bash internal/rq1_basic/lowering_verify.sh selection.json
```

生成期可使用 `./pm build --full`。只给受控的验证环境提供可信任务、基线元数据和候选批次。不得用容器内回执直接计分。Lean 的类型哈希用于检测漂移，无法单独证明语义等价。当前版本面向受控提交，尚未针对敌对元编程完成安全审计。参考重放是基础设施验证，不是模型成绩。
