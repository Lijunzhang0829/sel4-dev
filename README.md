# Basic Harness

这里维护一个可单独检出的验证工具包。开发源在 proofmason-v5 的 basic/，独立分支 basic-harness 只包含该目录。使用 git subtree split --prefix=basic -b basic-harness 从开发分支导出。同一修复只在开发源修改，冻结的实验包不随分支更新。

## 能力划分

| 层 | 负责的工作 |
|---|---|
| core/workspace.py、contracts.py | 三个检查器共用的原子打包、清单校验、依赖排序与缺失或循环依赖检查 |
| core/basic_cli.py、partial.py、binding.py | Lean、Coq 共用的 CLI、四槽、回执、选集、服务与部分批次续检。缓存和状态绑定任务及工具源码 |
| backends/isabelle | 原生 Theory、locale、父堆、ML 服务、显式 Probe 和 Resident、检查回执、失效与独立构建。保留原生 pm 协议及静态槽位和内存准入 |
| backends/lean | Lean 4.21 RPC 与 4.37 Lowering 文件重建、内核审计 |
| backends/coq | Coq 8.16.1 的 coqtop 查询、coqc 检查及 coqchk 重放 |
| datasets | 数据集的输入格式、根导入、绑定哈希、特殊声明及测试任务 |

ProofMason 的 Planning、Board、Proof Library、Direct Message、任务分配、主动预热、服务回收和资源优化均由外部方法层负责。Basic 不启动模型、编排 Agent 或运行周期性构建。命令名相同不代表底层语义完全相同。Isabelle 按 Theory 检查并显式指定 --dep，Lean/Coq 有自己的模块或声明顺序。Probe 返回探索结果，只有通过 check 或 check-batch 的回执才能用于 accept。实验计分仍应在全新环境独立重放。

## 构建与运行

以下示例在本目录执行。需要 Python 3.9+、Bash、Docker 及已经准备的只读资产。无需历史 Git 对象、补丁、ZIP、模型凭证或 ProofMason 源码。目标目录必须不存在。run.sh 每次启动新的临时工作区，通过标准输入运行同一批命令，退出后不保留容器内状态。持久实验由外部运行器挂载独立状态。正式评估还需固定镜像、数据、外部依赖和资源配置，清单只验证包内文件。

~~~bash
python3 -B stage.py cisc /tmp/basic-cisc --data "$RQ1_DATA"
python3 -B stage.py verify /tmp/basic-cisc
# 预先导出 IMAGE、ISABELLE、HEAPS、SEMANTIC_BASE、DATASET_HEAPS
bash run.sh /tmp/basic-cisc smoke
bash run.sh /tmp/basic-cisc <<'RUN'
./pm resources
./pm show t0052 --statement
echo 'by (cases x) simp_all' >files/p
./pm check t0052 files/p >files/r
./pm accept "$(cut -d' ' -f1 files/r)"
./pm build
RUN
~~~

- Isabelle 使用 refine、crefine、cisc 或 echronos。RQ1_DATA 下需有 public 或 semantic 输入，验证目标数和源哈希。HEAPS 指向通用堆，SEMANTIC_BASE 指向理论目录。两个 seL4 数据集还需 L4V，CISC 和 eChronos 需要 DATASET_HEAPS。eChronos 默认使用 og-index-v2 修复。Refine 与 CRefine 测试用 --smoke-only 额外加入两个合成目标，常规入口拒绝该包。
- Lean 标准库使用 python3 -B stage.py lean /tmp/basic-lean，再导出 IMAGE 和 LEAN（4.21 安装根目录），执行 bash run.sh /tmp/basic-lean < tests/lean_smoke.sh。TASK 默认为 datasets/std.json。Lowering 使用 lowering、Lean 4.37 和 DATASET，需 task、reference.jsonl 与依赖构建目录 stage/src。
- Coq 使用 python3 -B stage.py coq /tmp/basic-coq，再导出 IMAGE 和 DATASET（含 task 与 base 的 SeKVM 目录），执行 bash run.sh /tmp/basic-coq < tests/coq_smoke.sh。检查器容器需 Python 3.9+。
- 默认 CPU 上限 4、内存 22g，可通过 CPUS 和 RAM 调整。四槽按一次独立运行计。选择所用工具链的 IMAGE，建议指定本地镜像 SHA-256。run.sh 只用于受信任的本地命令。
- python3 -B tests/test_split.py 运行分层与完整性测试。设置 RQ1_DATA 后额外测试四个 Isabelle 配置和方法接口隔离。

## 来源与兼容性

Isabelle 运行时取自 harness-basic-fixed-v5 的 0ec74341，合入 RQ1 数据适配，并移除活动方法扩展入口和实验监督程序。Lean 和 Coq 以 Lean v2-dev 与 SeKVM strict 为起点抽取公共 CLI。新包使用独立的运行时指纹，禁止复用旧选集回执。旧版的输入与输出目录保持原样。此目录为新候选版本，不自动替换任何已冻结实验。
