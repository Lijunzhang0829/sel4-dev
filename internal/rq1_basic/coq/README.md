# Coq Basic · SeKVM

内部实验适配器。沿用 Lean Basic v2-dev 的 CLI、contracts 和 partial 逻辑，独立目录保存 Coq 版，未改动已冻结的 Lean 或 Isabelle 入口。支持 Coq 8.16.1 / OCaml 4.13.1。当前数据集适配依赖本文列出的精确仓库结构，不能直接解析任意 Coq 工程。

## 数据范围

取自 [Spoq OSDI 2023 artifact](https://github.com/columbia/osdi23-paper114-ae/tree/7547d8c7e573cdc2d4b5be851dc3ebe342b8ce55/verification/SeKVMProof/Proof) 发布的完成版 Proof，含自动生成和手工修订部分。未重跑 LLVM 到 AutoV 的转换，亦未验证转换对应性。不能将结果外推到 2021 版 SeKVM 或全内核验证。

| 范围 | 数量 |
|---|---:|
| Proof 下 .v 文件及原始物理行 | 738 / 78,184 |
| 随附 SeKVM.c 的物理行 | 4,418 |
| 目标函数目录 / 证明文件 | 211 / 422 |
| CodeProof / RefProof 引理 | 212 / 639 |
| 证明文件物理行 / Proof 到 Qed 区段行 | 32,299 / 10,038 |
| 固定的 Proof 依赖模块 / LayerSem 模块 | 316 / 20 |

851 是移除的引理数，含中间引理。保留原有的规格、上下文、Hint、5 个局部 Ltac 定义，以及三个 RefineRel 文件内的 57 个关系层引理。禁止跨文件任意注入事实。各目标文件无对其他目标文件的导入。所有方法共享相同证明环境。Spoq 自带的自动化可能直接处理部分目标，应在报告里说明。

prepare.py 按固定版本抽取 Lemma 至 Qed，保留原位置标记，未选入的目标在组合检查时完全移除。verify_targets.py 从原压缩包按行号独立比对。census.py 对每个文件原位恢复声明并 Abort，仅验证可陈述性。生成容器只读挂载 task、base、basic，不挂载上游证明、其编译缓存或模型历史。上游原版回放与模型生成分开。strict.py 用标准库证明替换 CommonLib 的两处 Admitted，未改动目标。原工程已有的公理、模块签名、外部接口和参数仍是可信边界。audit_base.sh 递归检查 336 个依赖，assumptions.py 记录每条生成定理的 Print Assumptions 输出。不得宣称无公理。

## 使用

机器 B 工作目录为 /data/zljj/pm-basic-coq/strict。使用新的工作目录。原始镜像、数据和已接受的选集不能跨版本混用。

~~~bash
cd /data/zljj/pm-basic-coq/strict
sha256sum -c --quiet freeze.sha256
export PM_WORK=$(mktemp -d "$PWD/work.XXXXXXXX")
bash run.sh <<'RUN'
./pm resources
./pm list >files/list
./pm show s0003
./pm probe-server >files/probe 2>&1 &
until grep -qs READY files/probe; do sleep 1; done
echo 'Check nat. Print refrel.' | ./pm probe s0003 --raw
./pm stop probe
RUN
~~~

| 接口 | 说明 |
|---|---|
| list, show, status, inspect, resources | 合同、选集状态、回执和四槽占用 |
| probe-server, probe --raw, --warm-prefix, --no-step-cache | 每 lane 一个 coqtop，限单标识符的 Check、Print、About、Search，每次最多八句。按同文件目标前缀复用 |
| serve, check --resident, check-batch --resident | 复用同一进程中源文本未变的成功模块，改变后重新 coqc。代码修改后的增量粒度为文件 |
| check ID files/proof, check-batch files/batch | 输入纯 tactic 脚本，含句号，隐藏 Proof 和 Qed。批量文件为 ID 到脚本字符串的 JSON 对象 |
| --dep, --aux | 可声明同文件更早的依赖，可附带一条自行证明的 Lemma pm_name。限制部分命令、注释、字符串及不安全 tactic |
| check-batch --partial --group-size N --resume KEY | 首次省略 resume。失败拆批，进度回执绑定输入和检查器。仅未结束批次可续检 |
| accept KEY, --replace, --partial | 选入前持锁核对快照，冲突须重检。替换重新检查完整组合 |
| checkpoint ID --expected-reuse N, serve --checkpoint KEY, stop | 持久化已选输入，恢复后重验，未序列化 Coq 进程 |
| generate, build, export | 输出模块文本、重编译并 coqchk -norec、导出选集。build --full 要求全部 851 条 |

Pilot 使用 4 个共享检查槽、4 CPU 上限、12 GiB 内存、512 CPU shares。槽按单个工作目录计数，持有服务也占槽。无定时构建、调度或资源管理。容器内的工作目录由 Agent 写入，回执用于操作流程，最终计分依赖独立重放。禁止将本地回执作为防恶意篡改的信任根。只在隔离环境运行。

## 复现和验证

- 在源码目录运行 python3 -m unittest -v test_coq。使用 bash bootstrap.sh /absolute/fresh-dir 在有 Docker 和外网的主机准备严格版，下载包哈希固定。Debian 包源可能变动，已构建镜像以 image.id 为准。重新构建需重新冻结和核对。
- 在新目录单独运行 bash audit_base.sh。bash validate.sh 会检查全部声明并跑负例和四槽测试。独立的 replay.sh 仅供原版原始源码的私有副本使用，需要将含 LayerSem 和 SeKVMProof/Proof 的目录挂到 /ref。
- 机器 B 上 bash pilot.sh NEW_ID 复用已有的 pinned Codex 和受限代理脚本，需本机已有登录。脚本使用 GPT-6.3 Astra low，单 Agent，提示预算 12 分钟，进程硬截止 15 分钟。bash audit.sh NEW_ID 在新容器中独立重放，不挂载原生成工作目录和模型凭据。两个脚本依赖机器 B 上的既有路径。其他机器可直接使用 run.sh。
- integration.sh 的输入是首轮 Pilot 导出的五项生成选集，覆盖并发选入、依赖、缓存、批次、重启和构建。该测试只在验证环境中运行，不能把输出或输入提供给其他生成实验。
