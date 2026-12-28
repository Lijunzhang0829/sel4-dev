# 七个重复辅助引理的 Isabelle 局部验证

本轮只检查 [7 个静态候选](local-priority.csv)，对应冻结实验 `proofmason-refine-reuse-a6-auto-8h-20261226-001`。**7 个都能删除本地声明并在原使用点直接引用既有引理**。共修改 11 处引用，净减少 39 行 aux、2,038 字节。没有增加导入，没有改动主规约、主证明、外层 context 或共享库。替换仅在隔离副本中生效。

## 完整目标 Theory 的结果

每组先重放不改动的原版，再分别删除一条本地声明并替换其全部使用点。对于有多个候选的目标，还把它们合并替换。所有请求都通过冻结的 `pm check-batch --resident`。同一目标每次都先卸载再完整重载。普通替换使用短名，另外给 c0180 做了一次限定名对照。

| 目标 | 被删本地引理 | 实际引用 | 原有依赖 | 修改使用点 | 单独检查 |
|---|---|---|---|---:|---|
| c0121 | d121_bind | beta_brun | 间接，经 c0085 | 1 | 通过 |
| c0121 | d121_prev_less | delta_prev_less | 直接，c0083 | 1 | 通过 |
| c0167 | gj_class | alpha_class | 直接，c0138 | 2 | 通过 |
| c0167 | gj_unique | gd_unique | 间接，共享库 | 2 | 通过 |
| c0167 | gj_path | gd_path | 间接，共享库 | 1 | 通过 |
| c0167 | gj_ancestor | gd_ancestor | 间接，共享库 | 2 | 通过 |
| c0180 | delta_bitmapQ | alpha_bitmap | 间接，经 c0105 | 2 | 通过 |

3 次原版、7 次逐条替换、2 次同目标合并替换、1 次额外限定名对照，共 13 次完整检查。c0121 的两处改动一起通过，c0167 的四处也一起通过。c0180 只有一项改动。见[逐次回执摘要](isabelle-runs.csv)、[替换差异](substitutions.diff)和[工件摘要](validation.json)。差异基于选集 JSON 的各目标 `aux` 字段，供核对，未应用到仓库。

### 为什么 4 条标注 context 的记录都能直接复用

在 c0167 的 [mkj](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/work/gamma/mkj#L5) 中，脚本拼接五个来源片段，把整个片段中的 `gd_` 改为 `gj_`，并删去 `valid_badges` 与 `mdb_chunked` 约束。这段变换可重建出与归档的 `jgraph` 完全一致的文本，且整段包含在最终 c0167 中。其间的 `unique`、`path`、`ancestor` 三个引理只是跟着更名。三者依赖的原引理在相同的共享库中，完整检查已经验证这些使用点可以保留原引用。

[send167](../../../reports/proofmason-refine-reuse-a6-auto-8h-20261226-001/work/gamma/send167#L8) 对一批名称统一登记 `context`，另一个循环也给 `alpha_class` 等登记相同理由。四条记录并不能证明四次独立的直接引用失败。四个归档的 c0167 检查请求中都已有 c0138 及该共享库，无法由此得知最早起草时的可用性。

### 短名冲突

c0180 的依赖中，c0007 和 c0105 都声明了 `alpha_bitmap`。前者是 `addToBitmap` 的性质，后者才是这里需要的就绪队列与位图的关系。两处使用点用短名均通过，明确写 `Goal_c0105.alpha_bitmap` 也通过。差异文件使用限定名以消除来源歧义。两次用到的 checker 状态不同，耗时不宜比较。

## Probe 短测与完整检查的差别

短测用同一版 `pm probe --raw --no-step-cache`。只在 Semantic_Base 的 Arch 上下文中放入一个已验收的来源引理片段，检查它能否证明原本地声明。没有注入未证明的假设。短测不包含完整目标的导入闭包，也不颁发正式验收回执。

- 7 次负对照不加载来源，全部在使用点报 `Undefined fact`。7 次预加载并引用全部通过。
- 每个候选对同一已缓存前缀交错运行 3 次本地重证和 3 次引用。42 次均命中前缀并通过。21 次重证中位数为 **75.4 ms**，21 次引用为 **47.3 ms**。首次加载来源加引用的 7 次中位数为 **80.6 ms**。
- 另做 3 次证明方法对照，共 59 次 Probe。详见[各案例中位数](probe-cases.csv)与[全部短测](probe-runs.csv)。时间取 Probe 的 `seconds`，包括服务轮询，轮询间隔约 30 ms。样本小，不能把几十毫秒的差异外推为端到端加速。

对 `d121_prev_less` 单独检验了四种写法，均使用同一前缀和 `[OF clear pq k]`。明确实例化时另指定 p、q、h、x、v。

| 方法 | 默认实例化 | 显式实例化 |
|---|---|---|
| fact | 失败 | 失败 |
| rule | 通过 | 通过 |

这里用 `by (rule delta_prev_less[OF clear pq k])` 就可以。完整目标中保留原有的 `frule` 与参数，只替换被引用的名称，也通过了。这一例说明若用单一 `fact` 短测作为硬性筛选，会错误丢弃可用引理。

## 目标 Theory 耗时

下表只列目标本身的 Isabelle 时间，排除上游 Theory 加载。各变体均仅运行一次。c0121 合并替换后更慢，c0167 更快。缺少相同预热条件下的重复测量，无法确定性能增益。

| 目标 | 原版 | 所有候选一起改用短名 |
|---|---:|---:|
| c0121 | 137.914 s | 146.805 s |
| c0167 | 43.805 s | 31.178 s |
| c0180 | 27.443 s | 26.958 s |

## 如何解释

这 7 个是事先按同声明、同证明、同外层上下文、已有依赖筛选的高相似候选。7/7 只适用于这组候选。建议先在批量改名或拷贝证明后检查已有依赖中的同声明引理，保留原策略和实例化，只替换使用点并检查整个目标。短测失败时保留错误类型，区分名称不可见与证明方法失败。

本次未运行完整仓库 build。原始已发布的 287 个目标和 39 个共享库中，未发现 7 个旧名字在各自文件外的显式出现。文本搜索无法排除对自动化的间接影响。每个变体仅完整重放一次，受上游加载、常驻进程和并发影响，不能据此推算全仓耗时、模型 token 或成功率收益。

## 复算

原实验归档、原容器的 Docker 元数据、镜像和检查点须保留。在工作树根目录指定新的输出目录。先核对归档清单，复用校验通过的 239 目标检查点，3 个待测目标均未纳入检查点。容器无网络，冻结工件只读挂载。检查使用 `quick_and_dirty=false`、`parallel_proofs=0`，不接受部分通过。结果审计核对已提交文本、未变的依赖、源文件哈希、目标重新加载、`HARNESS_COMPLETE` 和常驻服务单次请求返回码。

```bash
base=docs/pm-v5/reuse-20261226
python3 -B "$base/probe_local.py" reports/local-probes-new
python3 -B "$base/verify.py" reports/local-checks-new c0121 c0167 c0180
python3 -B "$base/verify.py" reports/local-qualified-new --qualified
python3 -B "$base/audit_validation.py" reports/local-probes-new reports/local-checks-new reports/local-qualified-new
```

本次 [短测](../../../reports/reuse-local-probes-003/results/probe.json)、[c0121](../../../reports/reuse-local-validation-003/results/)、[c0167 和 c0180](../../../reports/reuse-local-validation-004/results/)、[限定名对照](../../../reports/reuse-local-validation-005/results/) 分别归档。早先的准备与试跑未计入上述次数。初次采集曾将服务进程的返回码当成请求返回码，改用 `request_returncode` 后重新采集了完整对照。

