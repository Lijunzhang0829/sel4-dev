# RQ1 的 Basic CLI 数据集适配

以校验过的 Basic v5 归档 0ec74341 为输入。原 bundle、ZIP、源码和历史运行保持不变。[profiles.json](profiles.json) 固定父会话、根导入、L4V 依赖、上下文预加载、目标格式、输入和父堆 SHA-256。[stage.py](stage.py) 在临时目录展开原 ZIP，应用 [basic.patch](basic.patch)，在生成工作区时绑定配置。四组使用同一份适配代码，不含 Board、Proof Library、自动调度或证明搜索。

| 数据集 | 正式目标 | 从父堆加载的根 | 处理方式 |
|---|---:|---|---|
| Refine | 287 | Semantic_Base.Semantic_Root | 启动时预解释 Arch，保留无上下文和嵌套情况 |
| CRefine | 309 | CRefine_Semantic_Base.Semantic_Root | 预加载 kernel_m 和 kernel，按原声明选择 |
| CISC-Kernel | 130 | Semantic_Base 下的原理论 | 恢复 locale，t0051 显式依赖 t0050 |
| eChronos | 212 | Semantic_Base 下的原理论 | 保留 18 个匿名目标及 4 个 schematic_goal |

## 使用

本机正式包在 `reports/pm-internal/rq1-data/basic/{refine,crefine,cisc,echronos}`。如需重建，使用下方命令指定新输出目录。输入准备见 [RQ1 数据说明](../rq1_data/README.md)。新建父堆时若哈希改变，核验来源后再更新配置，不能复用旧运行的工作区、选择或缓存。

```bash
K=internal/rq1_basic
D=reports/pm-internal/rq1-data
python3 -B "$K/stage.py" cisc "$D/new-cisc"
bash "$K/run.sh" cisc "$D/new-cisc" cli <<'CLI'
./pm list | wc -l
./pm show t0052
echo 'by (cases x) simp_all' >files/proof
./pm check t0052 files/proof | tee files/result
./pm accept "$(awk 'NR==1{print $1}' files/result)"
./pm status
./pm build
CLI
```

run.sh 是一次性 Docker 验证入口，依赖 [verify.sh](../rq1_data/verify.sh) 指定的本地资产。CRefine 在机器 B 执行，其余在机器 A。cli 模式只读挂载 task 和 work，state 和 files 是临时可写目录，退出即丢弃。该入口使用两个槽，不会启动 Codex。正式实验使用新 stage，按原 Basic 的 launch.sh 挂载约定持久化工作区和日志。父堆文件必须挂到 /parent-heaps 对应平台下，CISC 和 eChronos 还需要 HOL、Pure。每次启动 Isabelle 前校验父堆。旧的内部会话名 Refine_Proofs 与 state/refine 路径保留以兼容原工具；按 profile.name 和 benchmark_id 区分数据集。

Probe 在独立的理论和上下文状态上探索，按导入和前缀隔离缓存，带 --dep 时重放选中项。最终结果只认 check、accept、build。跨理论复用还受 Isabelle 名称解析和语法冲突约束。t0051 必须先选中 t0050 并加 --dep t0050，才能执行 Inst 解释；--full 遇到未填的 t0051 会明确提示推迟且不引入假设。--full 中未填目标使用 oops，不计入证明数。正式生成期间仍由监督进程负责最终构建。

## 验收

```bash
python3 -B -m unittest internal.rq1_basic.test_adapter
bash "$K/run.sh" echronos "$D/basic/echronos" cli < "$K/contexts.sh"
bash "$K/run.sh" echronos "$D/basic/echronos" smoke
python3 -B "$K/stage.py" refine "$D/test-refine" --smoke-only
bash "$K/run.sh" refine "$D/test-refine" smoke
```

[汇总记录](../../reports/pm-internal/rq1-data/evidence/basic-audit.json) 保存包、测试日志和验证范围。四组均检查 list、show、generate --full、resources、Probe、错误拒绝、Resident、check-batch、依赖、accept、冷检查、status、stop 和最终 build。CISC 使用 t0052、t0053，eChronos 使用 t0072、t0051。Refine 和 CRefine 的通过路径使用各自独立测试包中的 c9990、c9991，不混入正式输入。四组另用正式包抽查共 15 个真实目标进入证明状态。CISC 和 eChronos 还执行了空选择的 build --full。以上结果不计为模型实验成绩。

## 内部离线重放

冻结运行保持原输入。新版 eChronos 使用显式索引集合，避免新版 Isabelle 把旧语法中的 op 解析为自由变量。仅 t0210 的 statement 变化。诊断时查阅过原理论，隔离重放的 t0210 来自人工调整的 Agent 草稿，其余 211 项来自暂停时的选集。重放只用于验证迁移，不计入自动生成成绩。

```bash
K=internal/rq1_basic
D=reports/pm-internal/rq1-data
python3 -B "$K/stage.py" echronos "$D/basic/fresh-v2" --correct-og
python3 -B "$K/replay.py" isabelle "$D/basic/fresh-v2" "$D/evidence/port/full.json"
python3 -B -m unittest internal.rq1_basic.test_replay
```

## Lean 4.21.0

机器 B 的独立根目录为 `/data/zljj/pm-basic-lean421`。原始 Basic 归档、Isabelle 适配和新 Lean 适配分开存放。两种 checker 共享 contracts.py 的提交格式、依赖闭包校验和拓扑排序以及 replay.py 的离线入口。isabelle.py 继续调用原来的 Basic CLI。Lean 的 basic_cli.py 处理命令、回执和选集，lean_backend.py 负责进程和模块，Worker.lean 保存当前依赖前缀的环境，Audit.lean 在新进程中重放编译产物。

从根目录运行以下验收。镜像使用本机预置的固定 Python 3.11 镜像，容器禁网、4 CPU、6 GiB。仅挂载运行时代码、工具链 bin/lib 和任务配置，挂载均为只读。没有自动调度、自动轮换、周期性构建、Board 或 Proof Library。

```bash
K=internal/rq1_basic
bash "$K/lean.sh" "$K/std.json" <"$K/lean_smoke.sh"
bash "$K/lean.sh" "$K/std.json" <"$K/lean_negative.sh"
bash "$K/lean.sh" "$K/std.json" <<'SH' >selected.json
echo Std.DHashMap.isEmpty_empty | ./pm check map >r
./pm accept "$(cut -d' ' -f1 r)"
echo Std.HashMap.isEmpty_empty | ./pm check set --dep map >r
./pm accept "$(cut -d' ' -f1 r)"
./pm export
SH
python3 -B "$K/replay.py" lean "$K/std.json" selected.json --full
```

| 模块 | 命令及边界 |
|---|---|
| 任务和回执 | list、show、status、inspect、resources 只读。状态位于单次容器的 /work，退出前用 export 保存选集。 |
| Probe | probe-server、probe、stop。支持编号与 long、按依赖预热、前缀文件及缓存开关。缓存单位为完整声明。raw 支持 #check、#print、#reduce。 |
| Resident | serve、checkpoint、stop。检查点保存已核验的提供方，恢复时重建前缀。进程内复用 Lean Environment。 |
| 提交 | check、check-batch、accept。支持冷检查、显式 resident、依赖、辅助声明、部分选入和替换。部分替换需要整批重新检查。 |
| 离线 | generate 输出模块源码。build 分文件编译后逐个向内核重放，核对原始类型和传递公理。--full 要求全部目标。未实现 Isabelle 专用的堆恢复选项。 |

任务以 std.json 为示例。声明须可在固定 imports 下独立 elaboration，使用完整名称和显式绑定。批次为 ID 到 proof、aux、imports 的映射。可用 LEAN_DEPS 指定已核验的只读 .olean 模块根。禁止挂入参考证明、含目标的预编译模块或 private 目录。允许的传递公理为 propext、Classical.choice、Quot.sound。禁用部分元编程和命令。正式计分须在生成环境外用可信任务和导出选集进行干净重放，不能信任生成容器中的回执。此工具面向受控证明提交，未作敌对代码安全认证。

std.json 取自 Lean 4.21.0 的 Std/Data/HashMap/Lemmas.lean 和 Std/Data/HashSet/Lemmas.lean。将变量和命名空间展开为完整声明，隔离导入，第二条显式依赖第一条。验收仅覆盖这两个标准库目标及负例。外部 Lake 项目仍需独立准备固定依赖、声明上下文和无答案输入。

## Lean 4.37 原文件数据集

X86/Lowering 的运行、验收和 checker 边界见 [LOWERING.md](LOWERING.md)。
