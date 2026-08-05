# 保险保障检视 Canonical JSON 稳定序列化修复进度及交接

## 一、工作目的

本次工作修复 `insurance-coverage-review@4` 的六个并行分析步骤在合法 Tool Call
已经通过第一次 Pydantic 校验后，仍被
`WorkflowAgent.validate_execution_decision()` 错误拒绝的问题。

问题集中在 `ScenarioParameters.medical_target_responsibilities`：

- 领域模型使用 `frozenset[MedicalResponsibility]` 表达“责任集合”，集合本身没有顺序；
- `SkillDefinition.normalize_input()` 使用 `model_dump(mode="json")` 把该集合输出成
  JSON 数组；
- Python 集合的迭代顺序受进程 hash seed 和元素插入布局影响，同一集合经过
  “JSON 数组 → `frozenset` → JSON 数组”的再次规范化后，数组顺序可能变化；
- `_same_canonical_json()` 有意把 JSON 数组顺序视为业务值的一部分，因此第二次结果
  与第一次结果顺序不同时会抛出
  `workflow agent decision arguments are not canonical Pydantic output`；
- 六个 `analyze-*` 步骤共享同一份 `CoverageReviewParameters`，所以会一起失败，
  确定性 calculator 和各维度 Handler 均没有机会执行。

修复目标是在不改变领域集合语义的前提下，让
`medical_target_responsibilities` 的 JSON 表示具有唯一、稳定的顺序。完成后，
`WorkflowAgent` 的严格 canonical 围栏继续保留，其他有序 JSON 数组的语义也不会被
放宽。

## 二、用户约束

- 保留 `frozenset`，只在 JSON 序列化时按 `MedicalResponsibility.value` 排序。
- 不新增或修改任何测试代码。
- 不运行单元测试、集成测试、端到端测试、类型检查或其它测试命令。
- 不增加旧字段、旧序列化顺序或历史任务数据的前后版本兼容分支。
- 新增和修改的关键代码必须有详细中文注释。
- 注释提及代码实体时使用原始英文名称，例如 `ScenarioParameters`、
  `medical_target_responsibilities`、`WorkflowAgent` 和 `_same_canonical_json`。
- 遇到用户没有明确指定的新设计选择时，暂停实现并先向用户确认。
- 每完成一个步骤立即更新本文档，保证工作中断后可由其他开发者继续。

## 三、已经确认的设计

用户已经确认采用以下方案：

1. `ScenarioParameters.medical_target_responsibilities` 继续使用
   `frozenset[MedicalResponsibility]`，不把顺序引入领域模型。
2. 为该字段增加仅用于 JSON 输出的 Pydantic `field_serializer`。
3. serializer 按每个 `MedicalResponsibility.value` 排序并输出字符串数组，使相同集合
   在不同进程 hash seed、不同输入顺序和重复规范化次数下得到同一 JSON 表示。
4. 不修改 `_same_canonical_json()`，因为该函数对普通 JSON 数组的顺序敏感是正确的
   安全边界。
5. 不增加版本判断、旧顺序识别或双格式读取逻辑。

## 四、文件范围

计划修改：

- `business/src/business_platform/verticals/insurance/coverage_review/parameters.py`
- `business/src/business_platform/verticals/insurance/README.md`
- `AGENTS.md`
- 本文档

明确不修改：

- 所有测试文件和测试辅助代码
- `WorkflowAgent` 的 canonical 比较逻辑
- Workflow 定义版本、Skill 版本、任务持久化 Schema 和数据库迁移
- `CustomerProfile`、calculator 和六个维度 Handler 的业务公式

## 五、实施步骤与状态

### 步骤 1：只读定位问题和确认改动边界

状态：**已完成**

要做：

- 沿异常文本定位 `WorkflowAgent` 的两次规范化和严格比较路径。
- 检查 `CalculationSkillInput`、`CoverageReviewParameters` 和
  `ScenarioParameters` 的嵌套字段类型。
- 使用失败任务的实际 `input_data` 确认具体发生变化的 JSON 路径。
- 检查工作区状态，避免覆盖用户已有改动。

已经做：

- 已确认 Tool Call 数量、名称、action 和第一次 Pydantic 校验都成功；异常发生在
  Handler 执行前的第二次规范化结果复核。
- 已确认不稳定字段是
  `/parameters/scenarios/*/medical_target_responsibilities`。
- 已使用失败任务的实际输入复现：同一责任集合的第一次和第二次 JSON 输出包含相同
  元素，但列表顺序可能不同。
- 已确认收集步骤不使用这个嵌套集合，因此能够完成；六个分析步骤共享它，因此同时
  失败。
- 已确认仓库当前存在大量用户已有的暂存和未暂存改动。本次只对“第四节”列出的文件
  做最小增量编辑，不整理、不覆盖其它改动。

还要做：

- 无。

### 步骤 2：建立工作进度与交接文档

状态：**已完成**

要做：

- 建立本文档。
- 记录目的、约束、已确认设计、文件范围、分步计划和中断后的接手方式。

已经做：

- 已创建本文档并完成上述信息。

还要做：

- 无。

### 步骤 3：实现稳定 JSON serializer

状态：**已完成**

要做：

- 在 `parameters.py` 引入 Pydantic `field_serializer`。
- 为 `ScenarioParameters.medical_target_responsibilities` 增加仅用于 JSON 输出的
  serializer。
- 按 `MedicalResponsibility.value` 排序并返回字符串数组。
- 添加详细中文模块/类/方法注释，说明 serializer 与 `SkillDefinition.normalize_input()`
  及 `WorkflowAgent` canonical 围栏的配合关系。

已经做：

- 已在 `parameters.py` 引入 Pydantic `field_serializer`。
- 已为 `ScenarioParameters.medical_target_responsibilities` 增加
  `serialize_medical_target_responsibilities()`，并通过 `when_used="json"` 将影响
  限定在 JSON 序列化边界。
- serializer 已按 `MedicalResponsibility.value` 排序并返回字符串数组，不依赖
  `frozenset` 迭代顺序。
- `ScenarioParameters` 的 Python 字段类型和 calculator 读取到的运行时值仍为
  `frozenset[MedicalResponsibility]`，没有把顺序引入领域语义。
- 已扩展模块、`ScenarioParameters` 和 serializer 的中文说明，详细记录本模块与
  `InsuranceService`、`CalculationSkillInput`、`SkillDefinition.normalize_input()`、
  `WorkflowAgent` 和 calculator 的协作关系，以及缺少稳定序列化时的失败后果。

还要做：

- 无。

### 步骤 4：同步相关开发文档

状态：**已完成**

要做：

- 在保险领域 README 记录无序领域集合跨越 Workflow JSON 边界时必须稳定序列化。
- 在 `AGENTS.md` 记录相同开发约束，避免以后新增 `set`/`frozenset` 字段再次触发
  canonical 误判。
- 不记录兼容方案，不修改历史版本说明。

已经做：

- 已在保险领域 `README.md` 增加“Workflow 参数的稳定 JSON 边界”，说明：
  - Python 领域模型可以保留真实的无序集合语义；
  - 跨 Workflow Tool、持久化或 canonical JSON 边界时必须使用稳定业务键排序；
  - `ScenarioParameters.medical_target_responsibilities` 只在 JSON 模式排序；
  - 不得通过放宽 `WorkflowAgent` 对普通数组的顺序比较来绕过问题。
- 已在仓库 `AGENTS.md` 增加跨模块开发约束，要求所有进入 canonical JSON 的
  `set`/`frozenset` 字段提供确定性 serializer。
- 没有修改 Workflow/Skill 版本、历史任务数据或增加兼容分支。

还要做：

- 无。

### 步骤 5：人工差异审查与最终交接

状态：**已完成**

要做：

- 只读检查目标文件的最终差异和工作区状态。
- 确认没有新增或修改测试文件。
- 确认没有运行任何测试命令。
- 更新本文档的最终状态、剩余风险和后续接手说明。

已经做：

- 已人工审阅 `parameters.py` 差异，确认 `field_serializer` 使用
  `when_used="json"`，Python 领域字段仍为 `frozenset`。
- 已确认 serializer 只按 `MedicalResponsibility.value` 排序，不读取输入数组或
  `frozenset` 的现有迭代顺序。
- 已确认没有修改 `_same_canonical_json()`、Workflow/Skill 版本、持久化 Schema、
  calculator 或六个维度 Handler。
- 已对本次三个已跟踪目标文件执行 `git diff --check`，检查通过，没有空白错误；本文档
  是新增未跟踪文件，已单独人工阅读全部内容。
- 工作区中原本已经存在多项测试文件改动；本次没有打开编辑、添加或修改任何测试文件。
- 本次没有运行 Python、Ruff、类型检查、单元测试、集成测试、端到端测试或运行时模型
  请求。

还要做：

- 无。

## 六、当前交接说明

全部五个步骤均已完成，没有剩余代码或文档工作。实际增量改动为：

1. `ScenarioParameters.serialize_medical_target_responsibilities()` 在 JSON 模式按
   `MedicalResponsibility.value` 输出排序后的字符串数组。
2. 保险领域 README 和仓库 `AGENTS.md` 已记录无序集合进入 canonical JSON 时的稳定
   serializer 规则。
3. 本文档已记录目的、根因、设计、逐步状态、文件边界和验证限制。

由于用户明确禁止测试，本次没有运行代码验证 serializer 的实际输出。后续接手者只有在
重新获得测试或运行验证授权后，才应检查以下行为：

- `ScenarioParameters.model_dump(mode="python")` 仍保留 `frozenset`；
- `ScenarioParameters.model_dump(mode="json")` 对不同输入排列和不同进程 hash seed
  始终输出相同的排序数组；
- 对包含多项 `medical_target_responsibilities` 的
  `CalculationSkillInput` 连续执行两次 `SkillDefinition.normalize_input()` 后，
  `_same_canonical_json()` 返回 `True`；
- 六个 `analyze-*` 步骤能够越过 `WorkflowAgent` canonical 围栏并进入各自 Handler。

失败任务 `0db45343-ebfc-4798-ad78-8cc57642151a` 已经持久化为 `failed`，本次修复没有
增加自动恢复或历史任务兼容逻辑。部署新代码后，应按现有业务操作重新启动保障检视，
或使用系统已有且明确支持的失败步骤重试能力；不要为该任务增加专用兼容分支。
