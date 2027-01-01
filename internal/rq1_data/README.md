# RQ1 数据准备与复核

对应 [实验方案 §1.2](../../docs/pm-v5/experiment.md)。本机根目录为 `reports/pm-internal/rq1-data/`。只向生成器提供 public 下的单个数据集目录和对应的受控证明器。private 包括原始源码、历史证明、校验用占位版本和工具链，evidence 包括审计结果，均不得挂载进生成环境。rq1-inputs.zip 仅收录 public 文件。相对路径和散列见 evidence/manifest.json。

| 数据集 | 冻结单位 | 检查方式 |
| --- | --- | --- |
| Refine | 287 个原始 ID | 机器 A，ARM Semantic_Base 父堆，按原上下文分组逐项加载声明 |
| CRefine | 309 个原始 ID | 机器 B，ARM CRefine_Semantic_Base 父堆，kernel_m 293 条，kernel 16 条 |
| CISC-Kernel | 117 条 lemma、13 条 theorem | AFP 的 15 个理论。原项目和从挖空模板回填后的 CISC-Kernel 都做完整构建 |
| eChronos | 200 条 lemma、8 条 theorem、4 条 schematic_goal | Isabelle2016-1 的 sched_prop_final。保留 lib 作为背景，排除 verif 中 3 条 oops |
| Agent Hunt | 393 条 Theorem，另有 230 个定义 | 原生 Megalodon 读取全部声明、检测最后一条非法命题与未完成证明 |

**计分边界。** 共 1,331 个证明目标。若只报固定命题，主表为 1,327 条，eChronos 的 t0088、t0090、t0093、t0095 单列。它们涉及待实例化的示意变量，保留其原始命令和完整工程依赖。排除项为 OG_Composition.thy 原始第 38、54 行和 OG_More.thy 第 315 行。Refine 的 c0051、c0120 同名 transferCaps_corres、命题不同，用 ID 区分。数据集内部去重检查使用声明文本和 ID。不同数据集分开报告。

## 上游与版本

- Refine 源为本机 proofmason-refine-cost-a6-auto-8h-20261229-001 的无答案任务清单。CRefine 源为机器 B 的 proofmason-crefine-a8-auto-8h-20261228-001。另与 codex-crefine-astra63-medium-s10-c4-12h-20261227-001 逐条比较 ID、原始 ID、名称、命题、上下文及父导入。两份历史 JSON 的外围字段有差异。检查时绕过已裁剪的源码重编译，直接加载冻结父堆，按完全相同的上下文分组，使用 oops 结束每个待证命题，不导出事实。只有带 RQ1_COMPLETE 且无错误的 *-group.log 是最终依据。
- [CISC-Kernel](https://www.isa-afp.org/entries/CISC-Kernel.html) 的 AFP 归档按 SHA-256 固定，保留目录、局部上下文、解释、定义及终止性等支撑义务。未保留目标证明和展示文档。下载地址会变化，摘要不符时从本机 private/cisc.tgz 恢复。
- [eChronos 原始提交](https://github.com/echronos/echronos-proofs/tree/5983821e591c6878f1fe96aa831e11c5c97ce385) 指定 Isabelle2016-1。禁止选用 sched_prop_final_skip。生成目标覆盖 verif 目录，不对 lib 和原始公理计分。
- [Agent Hunt 论文](https://arxiv.org/abs/2603.06737) 的代数拓扑仓库为 [alg_top](https://github.com/mgwiki/alg_top/tree/d1b798606a3bd840e48ea6d48ca4a9b85da06dc1)。取 2026-02-16 18:03:56 UTC 版本，SHA-256 与稍后的 b08c7f7752 一致。只抽取 Section AlgTop 内的定理。原始文件有 392 组显式 admit/Admitted，最后的 ex85_3_covering_of_wedge_in_torus 没有显式结束，模板为其补上独立插槽和节尾。删除手工提示、答案性注释和钱包记录，保留 393 笔原始悬赏共 45,150，未统一为模拟积分。background.mg 是节前的上游基础环境，含既有公理和已证明的背景定理。实际检查器来自 [同日提交](https://github.com/mgwiki/alg_top/tree/fd2ca30efb07fdd643e495ba54ee6672482757a8/bin)。验证用的 393 个临时占位证明一律不计分，不允许将占位目标用作已证前提。

## 复算

在仓库根目录运行，工具依赖见 sources.sh。首次运行需要已配置的 serverb、本机 seL4 资产、对应 Docker 镜像、Isabelle Scala 和 Ubuntu 24.04 兼容的运行库。无需模型。单独复算请用新目录保留原始证据。

```bash
set -e
K=internal/rq1_data
D=reports/pm-internal/rq1-data
bash "$K/sources.sh"
python3 -B "$K/prepare.py"
python3 -B "$K/check_hunt.py"
bash "$K/verify.sh" refine < "$K/isabelle.sh" > "$D/evidence/refine-group.log" 2>&1
ssh serverb "bash -c $(printf '%q' "$(cat "$K/verify.sh")") check crefine" < "$K/isabelle.sh" > "$D/evidence/crefine-group.log" 2>&1
for name in cisc echronos; do
  python3 -B "$K/render.py" "$D/public/$name" "$D/private/$name-reference.json" "$D/private/$name-roundtrip"
done
bash "$K/verify.sh" cisc "$D/private/CISC-Kernel" < "$K/isabelle.sh" > "$D/evidence/cisc-container.log" 2>&1
bash "$K/verify.sh" cisc "$D/private/cisc-roundtrip" < "$K/isabelle.sh" > "$D/evidence/cisc-replay.log" 2>&1
(
  cd "$D/private"
  Isabelle2016-1/bin/isabelle build -j1 -o threads=4 -d echronos-proofs/verif sched_prop_final > ../evidence/echronos-original.log 2>&1
  printf 'session sched_prop_final_RQ1 = Main +\n  theories\n    OG_Composition\n    EChronos_arm_sched_prop_bare_proof\n' > echronos-roundtrip/verif/ROOT
  Isabelle2016-1/bin/isabelle build -v -j1 -o threads=4 -o quick_and_dirty=false -d echronos-roundtrip/verif sched_prop_final_RQ1 > ../evidence/echronos-replay.log 2>&1
)
python3 -B -m unittest internal.rq1_data.test_inputs
python3 -B "$K/audit.py"
```

render.py 用 ID 到证明正文的 JSON 做离线回填，要求目标集完全一致，不承担运行时安全验收。涉及 locale、前置定理和局部语法时必须保留原位上下文。冻结 Basic 的默认入口只识别 Refine 父导入。机器 B 的 CRefine 需要其既有父堆及 locale 绑定，CISC-Kernel、eChronos 需要原位理论适配，Megalodon 需要独立后端。这里验证数据准备，未执行 RQ1 生成对比，也没有改动 Basic 发行包。

## 本轮验收记录

本机 [输入包](../../reports/pm-internal/rq1-data/rq1-inputs.zip) 共 53 个文件，SHA-256 为 `95e96d6baea989a0153c0a62eb3c55bfa52a223ed122e62facee031985f80aab`。[审计清单](../../reports/pm-internal/rq1-data/evidence/audit.json) 记录各项检查范围与日志摘要。三个单元测试通过。输入包和原始证据仅保存在本机，复算后可核对散列，构建日志中的时间会随运行变化。

eChronos 原始最终会话耗时 39 分 10 秒。独立回填构建从 Main 开始，合并 OG 与最终会话，关闭 quick_and_dirty，耗时 46 分 33 秒。两种构建加载的理论集合相同，共 28 个，含背景依赖。两次分别记录到 43 和 40 次局部 Method timed out 警告，均完成完整构建。详见 [会话记录](../../reports/pm-internal/rq1-data/evidence/echronos-sessions.json)。两次会话范围不同，不宜直接比较耗时。

## CISC-Kernel 与 eChronos 的 Semantic Base

两组实验使用 Refine 的 Isabelle 源码版本 `74b2d1278b57797572abe5842e318d17ed131c55`、Poly/ML 5.9.1 和 HOL。使用隔离的堆目录，两个会话均名为 Semantic_Base，禁止合并目录或跨数据集复用进程。父堆路径和 SHA-256 见 [本机审计记录](../../reports/pm-internal/rq1-data/evidence/semantic-audit.json)。准备阶段只读取已冻结的公开模板。生成时仅挂载对应目录的 base、contracts.json 和经过核验的父堆，另需配套 HOL、Pure 和工具链。test 和 Check 会话仅用于复核。

| 数据集 | 声明检查 | 语义层处理 |
| --- | --- | --- |
| CISC-Kernel | 129 条直接加载，1 条在局部前提下检查。35 条有 locale | 保留无条件的 Policy 解释。独立证明 typedef 非空，不引入 initial_invariant 事实。移出依赖目标的 Policy_properties 和 Inst 解释 |
| eChronos | 212 条直接加载，含 4 条 schematic_goal | 保留 OG 语义、语法、背景推理规则和上游 10 个公理声明。移除旧 ML 策略、目标相关的事实别名，调整旧版 op 和注释语法。仅 t0039、t0133 的声明去掉了注释 |

每条声明使用 contracts.json 的 import 和 context，先加载对应理论，再以 oops 结束目标。测试检查具名目标的预期限定名未在相应父理论注册，另做源码扫描。此检查不证明跨版本逻辑等价，也不计作生成成功。CISC 的 t0051 必须等 t0050 真正通过后才可执行 after_proof 恢复 Inst 解释。测试中提供的局部假设只检查命题解析，不进入父堆。原 Policy_properties 解释可在 t0010 完成后由生成侧重新推导。

### 复算与版本切换

在仓库根目录执行。新建目录首次运行时由 build 生成 base 和 test。测试采用 quick_and_dirty=false。若已有同名输出，build 会再生成这两个目录。

```bash
set -e
D=reports/pm-internal/rq1-data
for n in cisc echronos; do
  for mode in build test smoke; do
    case "$mode" in
      build) log=sem-$n ;;
      test) log=sem-$n-test ;;
      smoke) log=smoke-$n ;;
    esac
    bash internal/rq1_data/semantic.sh "$n" "$mode" > "$D/evidence/$log.log" 2>&1
  done
done
python3 -B internal/rq1_data/semantic_audit.py
```

服务测试覆盖冻结 Basic 的 ML 层。原版 Probe 在两个新父堆上都因无 Arch locale 而启动失败。services.sh 仅在一次性容器副本中取消 Arch 预解释，只测试默认上下文。Resident 加载冻结 batch.ML。两个服务均在同一进程中依次接受领域定义等式、拒绝 False、再次接受正确证明。详见 [CISC 日志](../../reports/pm-internal/rq1-data/evidence/smoke-cisc.log) 和 [eChronos 日志](../../reports/pm-internal/rq1-data/evidence/smoke-echronos.log)。尚未将 t 编号、匿名目标、各理论导入和分阶段解释接入冻结版 Basic 的完整 CLI。

旧版负测在 2016-1 的 Main 堆直接编译相同服务 ML。[Probe 日志](../../reports/pm-internal/rq1-data/evidence/sem-2016-probe.log) 显示缺 Outer_Syntax.parse_text、Toplevel.make_state 等，[Resident 日志](../../reports/pm-internal/rq1-data/evidence/sem-2016-resident.log) 显示 Thy_Info.use_theories 类型不匹配、缺 Execution.join 等。换版本需重建父堆、隔离缓存、重启服务并重测接口。2016-1 保留用于原始工程复核。
