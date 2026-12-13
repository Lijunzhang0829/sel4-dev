# Module 01 · Initial Planning（`regen/planning/`）构建方案与实现注意事项

> **职责边界**：`regen/planning/` 仅负责证明开始前的**一次性初始组织（Initial Planning）**，确定固定 Spec 的初始唯一归属、简短归属理由及可选跨组建议。证明过程中的队列调度、运行期 `Unstarted` Spec 迁移、受控新建 Theory、发布与封存全部归属 `regen/management/`。

---

## 1. 核心架构与保留机制

沿用 `shared-proof-workspace` 中已验证可靠的容器隔离与工作区交互底座（基于 `proofmason-v4` / `isabelle-checker-runtime` 移植精简）：

- **输入与上下文分离**：容器内挂载只读 `/input`、可写 `/workspace` 与只读 `/tool.py`（经 UNIX 域套接字 `/api/planner.sock` 访问宿主机侧受信任的 `WorkspaceHarness`）。
- **持久增量草案**：单个 Organization Agent 在 `/workspace` 中增量维护同一份 `plan.json`，并在 `NOTES.md` 记录跨页观察，无需在对话上下文中反复重抄整份计划。
- **按需读取**：分页只控制单次目录读取窗口，绝不预设“每页/每批生成一个 Theory”，也不前置聚类让 Agent 审批；小仓库与几百条 Spec 的大仓库共用同一套决策循环。

---

## 2. 工具面收敛（三类核心能力）

| Agent 决策动作 | 工具与数据呈现 | 关键语义约束 |
| --- | --- | --- |
| **1. 全局导航：找到值得一起看的 Spec** | 紧凑目录查询（支持分页、按 `context_id` / 导航标识符 / `--unassigned` 未分配状态筛选） | 每张卡片仅含 `spec_id`、`name`、去重后的短 `context_id` 及高区分度导航词。相同的有序上下文文本共享 `context_id`（仅表输入字面一致，不声称语义等价）；操作词优先取已有定义引用或冻结库 `parent-premises.sqlite` 可识别的定义名，降权关键字、局部变量与高频词（不硬编码 50% 阈值，防小目录误删核心共同操作）。标识符仅作导航提示，不解释为已证实的调用图。 |
| **2. 局部精读：判断分组边界** | `contracts <ID...>` 批量读取完整 `exact_statement` 与 `owned_context`；按需分页查 `definitions` / `search` / `inspect` | 由 Agent 自主决定读哪些、读多少；不要求逐条全量展开、不设固定采样率、不要求提交证据引用清单。 |
| **3. 增量成稿：持续维护全仓草案** | Agent 直接编辑 `/workspace/plan.json`；通过 `status` / `--unassigned` / `validate` 查看当前各组一句理由、各组规模及未分配总数与分页 ID | 后续页中的 Spec 可随时并入前面已建的任意组，提交前可随时改写分组或合并拆分；单 Theory 与多 Theory 均为合法输出（移除旧版对单个大 Theory 的警告）。 |

---

## 3. 六项定稿合同与实现红线

### 3.1 草案唯一事实源与增量校验（防跨容器状态失步）
- `/workspace/plan.json` 是当前草案的**唯一来源**；服务端**不缓存**草案状态。
- `status`、`--unassigned`、`validate`、`preflight`、`submit` 均由 `/tool.py` 客户端现场读取一次 `/workspace/plan.json` 随请求发送，服务端针对同一次请求载荷计算；普通目录浏览查询不附带草案。
- 若客户端读到写了一半的非法 JSON，直接报错，绝不回退返回旧结果。
- **两级校验分离**：
  - **局部草案校验（`status` / `validate`）**：仅检查非法 Theory 名、未知 Spec ID、跨组或组内重复分配；未分配目标仅返回总数与可分页列表，不把“尚未覆盖全部 Spec”当作错误刷屏。
  - **提交完整性校验（`preflight` / `submit`）**：强制要求 100% 固定 Spec 唯一归属。

### 3.2 提交静态检查清单（不给理由打分，守住确定性边界）
1. **Exact-once 归属**：每个固定 Spec 恰好归属一个 Theory；
2. **禁止空 Theory**：不允许残留 `contract_ids: []` 的空组（防增量挪组后遗留空壳）；
3. **同 Theory 内 Spec 短名唯一**：兼容当前 Checker 导出审计（[batch_checker.ML:138](../../regen/execution/batch_checker.py) `exported name` 按短名回查，不同 locale 下的同名事实虽在 Isabelle 各自合法，但在 `oops` 预检中不会注册入 `Global_Theory.facts_of`，若不在静态检查拦截会在生成期触发 `Ambiguous generated fact`）；
4. **Theory 命名合法与防撞名**：满足 `[A-Za-z][A-Za-z0-9_]*`、大小写不敏感唯一、避开预检保留名 `Planner_Preflight_All`，并避开上游名称集合（同时覆盖 `base_import`、可获得的已加载会话 Theory 名单及 `parent-premises.sqlite` 中的 `owner_theory`，避免漏掉无入库事实的上游包装/语法 Theory）；
5. **跨组建议引用有效**：可选 `suggested_imports`（或跨组建议）允许互指，但指向的目标 Theory 名必须在当前 `plan.json` 中真实存在，且绝不转化为阻塞启动的硬依赖。

### 3.3 原生声明预检复用 Checker 与作用域约定
- 每组仅绑定其固定基础 `base_import`，**建议边绝不进入预检 `.thy` header**。
- **上下文数组输入约定**：复用 `IsabelleChecker` 的上下文包装规则（`wrap_context` 按 `len(context)` 补 `end`），约定 `owned_context` 中**每个数组元素必须是一个完整的作用域开启块**（单块内可含多行，但不得把 `fixes`、`assumes` 拆成独立数组元素）。Planning 层原样传递合法 opener，遇到不符合约定的输入直接指出具体 Spec ID 与上下文字段。
- **批量预检性能与真实头校验注意**：`IsabelleChecker.check_declarations()` 单次调用会冷启动独立容器并将理论名设为 `Declaration_Check_v...`。实现多组预检时，应复用 `IsabelleChecker._source(..., theory_name=t['name'], statements_only=True, reuse_declaration_context=True)` 生成每组作用域隔离的 `.thy`（保证相邻声明的局部假设绝不泄漏），在同 `base_import` 下经单一 `Planner_Preflight_All` 入口一次性完成容器预检以同时校验真实 `theory <Name>` 头并避免几十组串行冷启动超时；仅在预检失败时对报错组单独调用 `check_declarations()` 精确定位失败 Spec。
- `l4v_word_context` 前导暂按当前基准适用范围保留，跨 benchmark 泛化留待数据集层统一处理。

### 3.4 超时检查点与安全恢复
- 旧版超时回滚会直接抹除整次请求期间的工作区修改。新版在每次**局部草案校验成功**时，由客户端一并附上常规文件且受大小限制的 `/workspace/NOTES.md`，服务端原子落盘与本次输入绑定的 `(plan.json, NOTES.md)` 检查点。
- 单次模型调用超时后：**先将 `/workspace` 回滚至调用前的干净基线快照**（清除被强杀进程残留的半写文件或临时脚本），**再将最近一次已完成局部校验的检查点 `(plan.json, NOTES.md)` 覆写回 `/workspace`**。
- 半写文件、未完成工具调用和未经确认的提交绝不升级为有效状态；检查点仅恢复编辑进度，不代表已提交。

---

## 4. 分层验收测试设计

1. **第一层：确定性 Harness 与预检语义单测（无 LLM）**
   - **大目录工具链路测试**：构造 120 条 Spec（每页 24 条，共 5 页），将同一操作相关 Spec 分散在不同页；通过真实 `/tool.py` 子进程 + UNIX socket 驱动分页浏览、标识符/上下文筛选、写入部分 `plan.json`、`--unassigned` 与 `status` 实时同步、跨页并入已有组、拦截空组/同短名冲突/悬空建议组名，直至完整提交。
   - **真实 Isabelle 声明预检测试**：覆盖多行单块 opener、真正嵌套的两层作用域块、以及相邻声明之间局部 `fixes`/`assumes` 不互相泄漏。
2. **第二层：带 LLM 的跨页组织验收测试**
   - 构造约 35 条真实 Spec（每页 10 条，分 4 页），关闭全量文件直读（不挂载全量 `contracts.json` 或 `catalog.json`）。
   - 审计 `queries/*.json` 确认 Agent 真实执行了跨页浏览/筛选并按 ID 读取过精确声明，且最终分组不按页机械切分。
   - **防退化双用例对照**：
     - 用例 A 包含一对同短名 Spec（自然阻止全塞进单一 Theory 偷懒过关，同时允许任意其他合法划分）；
     - 用例 B 无命名与上下文冲突，验证**单 Theory 输出在规则上同样可正常通过预检与提交**，防止测试夹具反过来固化成禁止单 Theory 的产品规则。
