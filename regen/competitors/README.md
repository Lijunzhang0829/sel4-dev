# Basic Fixed 上的两种仓库证明协作方法

用于 [RQ1](../../docs/pm-v5/experiment.md)。两组共用 Basic Fixed v5（0ec74341）的 Isabelle 工具、资源闸门、Codex 启动器及冷构建。代码实现的是论文机制的迁移版本。原项目的模型、数据、人工规约阶段及实现细节没有一并复现。

机器 C 的 Coq 适配、Agent Hunt-style v2 规则和统一的终验命令见 [SeKVM 说明](sekvm/README.md)。下文为 Isabelle 版本。

## 固定与可变部分

- [AlphaProof Code 技术报告](https://google-deepmind.github.io/code-verification/)描述分层规划、单文件单写者和唯一集成人。[alpha.md](alpha.md) 将一个 Basic 目标映射到一份生成理论。默认 8 人为 Orchestrator、Architect、Integrator 各 1 人，2 名 Lead，3 名 Worker。Codex 深度限制为 1，主会话统一派生，Lead 实际管理分配与释放。仅编排层的 Integrator 能通过 commit 选择已交接回执。退回一批时退回该批全部目标。最终裁决沿用 Basic 监督器，未实现 Lean comparator 或人工规约修订。
- [Agent Hunt 第 3 节](https://arxiv.org/pdf/2603.06737)描述分散竞领和付费锁。[hunt.md](hunt.md) 中主会话也参加竞争。10% 锁费向上取整，最多 10 把锁，每把 24 小时。锁只保留收益，允许别人完成。子悬赏从发布者余额托管。论文中原始奖励按投入估计，原实验有四名异构 Agent。本适配默认同模型，每人 1000 初始积分、每题 1000，支持用 `--prices FILE` 指定预先冻结的 ID 到正整数奖励的完整映射。未模拟提前完工奖金。正式运行前记录定价方案，积分与模型 Token 分开。
- Basic 不提供独立 helper 的正式验收。子需求当前限具名、单行带引号命题与单行证明。完整行出现在成功选择的 aux 时结算，重复相同文本优先首个提交者。这里衡量文本交付，无法排除注释中的同文，也不证明最终证明项实际引用。未独立验收的 helper 不增加顶层分数。与原文独立领取子任务有时序差异。
- [coord.py](coord.py) 使用文件互斥与原子替换。提交序列化，检查仍可并行。只接受绑定到本次 benchmark 的 Basic 成功回执或经验证的部分批次，复用原生 accept 复核依赖和哈希。已选目标不替换。若进程在 accept 成功、账本落盘前终止，原调用者重试同一 commit，审计前不得计分。没有挂载 ProofMason 的 Board、Library、调度器或旧工作区。
- Agent 规则通过只读任务文件和提示词注入。线程 ID 绑定首个写操作，各角色不可共用线程。共享 Unix 用户允许直接运行 Basic，因此角色、文件所有权和环境变量属于协作协议，不能视为强隔离。核对选择事件与账本，发现绕过应判该轮不可比。监督器内部 PM_ARM 仍是 codex，分析按 task/method.json 和 launch.json 分组。

## 准备

从仓库根目录执行。需要 Python 3.11、unzip、Docker、Basic zip、已批准的语义资产及父堆。默认 zip 位于 reports/pm-internal/harness-basic-fixed-0ec74341/，可显式给 stage.py 和 recheck.py 传 --archive。校验 SHA-256 后在临时目录展开，不从开发分支导入验证器。资产 JSON 要含锁定镜像 image 和 mounts，后者按容器路径映射本机绝对目录。支持 /runtime、/workspace/verification/isabelle、/sel4-project/verification/l4v、/semantic-base、/parent-heaps。只读取这些字段，历史运行目录不挂载。

```bash
C=regen/competitors
ENVIRONMENT=reports/proofmason-refine-cost-a6-auto-8h-20261229-001/protocol.json
INPUT=reports/proofmason-refine-cost-a6-auto-8h-20261229-001/task/benchmark.json
OUT=$(mktemp -d -p reports/pm-internal rq1.XXXXXXXX)
python3 -B -m unittest regen.competitors.test_competitors
for method in alpha hunt; do
    python3 -B "$C/stage.py" "$method" "$C/tiny.json" "$OUT/test-$method"
    python3 -B "$C/run.py" "$OUT/test-$method" "$ENVIRONMENT" --smoke
    python3 -B "$C/audit.py" "$OUT/test-$method"
    python3 -B "$C/stage.py" "$method" "$INPUT" "$OUT/$method" --agents 8
done
```

smoke 断网、不调用模型，使用两个微型目标、一个具名辅助引理和一条跨目标依赖。两组都实际调用 Isabelle 和冷构建。脚本覆盖 Agent Hunt 他人完成锁定目标、发起与响应子悬赏。正式工作区准备与启动分离，启动时核对所有初始文件，拒绝复用旧目录。

## Codex 运行和验收

传给 --home 的是每轮新建的私有目录，只含 .codex/auth.json，不能使用日常账号主目录。只挂载隔离登录和指定资产。默认同一宿主网络，16 CPU、34 GiB、4 槽、gpt-6.3-astra medium，43200 秒，含主会话在内共 8 人。对同机两组顺序执行，分别提供独立登录目录。结束后清理临时凭据，私有会话数据不进入提交。

```bash
python3 -B "$C/run.py" "$OUT/alpha" "$ENVIRONMENT" --home "$ALPHA_HOME" --seconds 43200
python3 -B "$C/run.py" "$OUT/hunt" "$ENVIRONMENT" --home "$HUNT_HOME" --seconds 43200
for method in alpha hunt; do
    python3 -B "$C/audit.py" "$OUT/$method"
    python3 -B "$C/recheck.py" "$OUT/$method" "$ENVIRONMENT" "$OUT/$method-recheck.json"
done
```

- 只读方法定义在 task/，各角色事件及收支在 work/files/.coord/ledger.json，选集快照在 log/cutoff/。通过 log/timeline.jsonl 追踪实际选择线程。audit.py 核对原始文件、提交者、回执、余额、选集和归档哈希。它不能代替语义审查。
- 默认终验要求所有目标齐全并调用 `pm build --full`。截止时的部分选集须显式加 `--partial`，仅用于覆盖率诊断。recheck.py 以截止选集在干净、断网环境重新批量检查并冷构建，完全一致才写新回执。零选集无需重放。重放耗时单列。完整实验另需审核规约和依赖边界。现有实现仅验证了 ARM Refine 环境。
- 未完成尾部用量核对时，保留 usage_complete=false 和 log_integrity=review，禁止声称成本相同。用量、时间、角色数、目标数和奖励规则均需随实验存档。
