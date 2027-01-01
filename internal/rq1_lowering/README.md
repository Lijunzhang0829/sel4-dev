# X86/Lowering 数据准备

上游为 [Google DeepMind code-verification](https://github.com/google-deepmind/code-verification/tree/3bd1195cb62b95de93641c5645f164cab5f6e74f/asm-verify/ProofLib/X86/Lowering)。从该仓库派生的内部实验集使用 Lean 4.37.0，保留 Apache 2.0 许可证。上游未将此目录作为独立 benchmark 发布。

## 边界

- 以 `ProofLib.X86.Lowering.Cert` 为根。按原始文件位置替换 654 条 theorem 的证明项，包括 268 条私有定理。无定理的 CertDefs 仍是依赖。保留原始定义、导入、局部宏、属性和注释。目标只涵盖显式 theorem，定义中的证明项未删。
- 任务格式为 `in-place-term-v1`。使用 manifest 中的 id 和文件定位，用 Lean 声明体替换整个占位（包括 `:=`）。原始模块和局部作用域是语义上下文。该格式与早期 Basic 独立目标 JSON 不同。不可把此任务直接传入旧版的单声明 Worker。
- `task/` 只含任务模板、元数据和许可证。`private/` 存放参考源、原始构建缓存、解析位置及答案，不能挂载给生成器。`stage/` 用于模板构建测试，排除了原始 Lowering 编译产物。模板构建允许 sorry，不能作为计分结果。
- 模板保留上游代码中的注释及辅助宏，参考构建和回填测试不属于模型实验。正式运行需要把提交的证明项送入独立的干净工作区，在完整仓库中检查声明、依赖和公理。不可使用含占位符的导入进行最终验收。

## 重建

在机器 B 上以空目录为工作目录，将本目录文件复制进去。build.sh 使用机器 B 已有的 Python 3.11 镜像，固定镜像 ID、禁网、6 CPU、50 GiB 上限。下载和渲染在宿主机执行。

```bash
set -e
bash fetch.sh
cp Extract.lean extract.sh path.sh private/
bash build.sh private lake build +ProofLib.X86.Lowering.Cert >reference.log 2>&1
bash build.sh private lake env bash /repo/extract.sh >extract.log 2>&1
python3 prepare.py .
python3 verify_task.py task
bash stage.sh
bash build.sh stage lake build +ProofLib.X86.Lowering.Cert >stage.log 2>&1
bash audit.sh
```

`source.sha256` 锁定原始 13 个文件。Extract.lean 在导入实际依赖后使用 Lean 命令解析器读取证明的 UTF-8 字节边界。prepare.py 检查语法跨度与声明清单是否一一对应，逐文件回填并与原始字节比较。Census.lean 对比两版编译产物中的名称、类型哈希和传递公理。类型哈希是回归检查，不能代替对不可信提交的内核重放。

```bash
python3 prepare.py . --batch private/solutions.json --out restored
```

批次是目标 ID 到 Lean 声明体字符串的 JSON 映射。接受完整的 `:=`、模式匹配 `|` 或结构体 `where` 声明体。普通项可简写为 `{"x0237":"rfl"}`。局部预览可加 `--partial`，缺失目标维持占位。渲染器只负责填入源文件，不评判证明是否正确。
