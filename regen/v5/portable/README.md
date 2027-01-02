# V5 协作层与 Basic 验证器

从仓库根目录运行。与[独立 Basic](../../../basic/README.md)使用相同镜像、资产和资源环境变量。先按 Basic 文档准备对应的工具链。目标目录必须尚不存在。

```bash
python3 -B -m regen.v5.portable.stage lean /tmp/v5-lean
python3 -B -m regen.v5.portable.stage coq /tmp/v5-coq
python3 -B -m regen.v5.portable.stage cisc /tmp/v5-cisc --data "$RQ1_DATA"
python3 -B -m regen.v5.portable.stage verify /tmp/v5-lean
# 已导出 IMAGE、LEAN，使用内置 std 任务
bash regen/v5/portable/run.sh /tmp/v5-lean < regen/v5/portable/smoke.sh
```

支持 `lean`、`lowering`、`coq` 和需要 `--data` 的 `refine`、`crefine`、`cisc`、`echronos`。按配置选择 **一个** 包和配套资产。每次 run.sh 启动全新的临时工作区，进程退出后选集与任务板随容器销毁。此入口仅运行命令，不启动模型或迁移历史实验。

## 方法边界

- `verifier/` 直接由 basic.stage.stage 生成。独立对照只挂载这个目录，可用 `bash basic/run.sh /tmp/v5-lean/verifier`。方法文件以只读挂载加入容器，未写入验证器、任务清单或回执指纹。
- `pm` 通过 PATH 暴露协作命令，其余命令原样转交 `./pm`。容器内的 `./pm` 始终为 Basic 原生入口。两者共用同一个任务和选集锁。只有 Basic 的正式检查回执可以用于 accept。不同后端的检查参数和输出格式沿用各自协议。
- `pm plan main helper` 使用原始词项分配。角色列表由调用者提供，可设置 PM_MAX_AGENTS。新入口禁用外部 Theory 计划，不打包排序、图分组或反馈实验。旧版显式 Theory 计划入口仍可用。
- `tasks brief events join retire assign share draft need unneed note handoff assist exchange artifact find decision` 复用 V5 的实现。涉及角色权限时显式设置 PM_AGENT，如 `PM_AGENT=main pm assist create set helper 'subgoal'`。交付和集成只影响协作状态。
- `find` 支持目标、已接受条目和草稿的词项检索及检索回执。沿用 V5 现有语法解析，不能据此假定已支持 Coq 或 Lean 的全部辅助声明与局部作用域。特定证明器查询使用 Basic 的 probe。独立 Library 提交、assist factor、扩展 Probe 回执、V5 原生队列和资源调度仍属于原 Isabelle 扩展入口。

## 验证

```bash
# RQ1_DATA 指向固定的 Isabelle 数据，PM_TEST_PYTHON_IMAGE 为本地 Python 3.9+ 镜像
python3 -B -m unittest regen.v5.test_portable regen.v5.test_harness_split
python3 -B basic/tests/test_split.py
```

测试分别生成两份包，对比验证器文件清单，检查方法隔离和原子发布。Coq 小任务只验证命令与协作状态，不调用 coqc。另可将 smoke.sh 输入 Lean std 或 CISC 环境，验证真实 check 前后任务板不变、accept 后任务消失且检索可见。
