# 保险方案推荐 Tool 暴露与描述增强——工作进度及交接

> 创建日期：2026-07-29
> 最后更新：2026-07-29
> 当前状态：已完成（按用户要求未运行测试）
> 维护规则：每完成一个实施步骤，必须立即更新本文档的步骤状态、已完成内容和剩余工作，
> 然后才能进入下一步骤。

## 1. 工作目的

本次工作解决两个直接影响对话入口的问题：

1. 将 `insurance_plan_recommendation` Tool 加入 DeerFlow 当前实际生效的工具配置，使
   `Lead Agent` 在用户提出保险方案推荐诉求时能够选择该 Tool，并启动可恢复的
   `insurance-plan-recommendation` 业务任务。
2. 重写 `insurance_plan_recommendation()` 的 docstring。该 docstring 会在 LangChain
   绑定 Tool 时进入模型可见的工具描述，是 `Lead Agent` 判断“何时应使用这个 Tool、
   启动后应如何处理等待交互、何时不能自行生成普通文本方案”的主要语义依据。

如果只实现业务 Workflow、却没有把入口 Tool 暴露给 `Lead Agent`，用户的自然语言请求
只会停留在普通 Agent 对话回路，Workflow 内定义的客户档案 Review、年度预算输入、保额
分配 Review 和保费试算 Review 都不会发生。如果 Tool 已暴露但 docstring 描述不清，
模型仍可能不选择它，或在任务进入等待状态后绕过 `interaction_id` 和结构化响应协议。

## 2. 用户要求和不可扩大范围

- 必须让 `insurance_plan_recommendation` 对当前 `Lead Agent` 可见。
- docstring 必须清楚说明服务目的、适用原因、业务阶段和跨轮交互方式。
- 必须添加详细中文注释；注释涉及代码实体时保留其英文名称。
- 必须持续维护本文档，使新手开发者能够从未完成步骤继续工作。
- 不新增或修改任何测试代码。
- 不运行测试。
- 不实现前后版本兼容。
- 不修改保险方案推荐 Workflow 的业务 DAG、金额规则或持久化协议；这些不属于本次
  “暴露入口与增强 Tool 描述”的范围。

## 3. 开始工作时的现状

### 3.1 Tool 实现

- `business/src/business_platform/integrations/deerflow/tools.py` 已定义
  `insurance_plan_recommendation()`。
- Tool 已能调用 `InsuranceService.start_plan_recommendation()`，并支持 `start`、
  `status`、`interactions`、`respond`、`focus`、`focused_interactions`、`advance`、
  `suspend`、`resume` 和 `cancel`。
- 现有 docstring 主要描述参数和 Review 响应格式，对“保险方案推荐解决什么问题、
  为什么必须进入该 Workflow、完整业务阶段是什么”说明不足。

### 3.2 Tool 配置

- `config.example.yaml` 已登记 `insurance_plan_recommendation`，可作为新配置的模板。
- 当前实际运行读取的根目录 `config.yaml` 没有该条目，因此当前 `Lead Agent` 无法绑定
  或调用这个 Tool。
- `backend/debug.py` 在创建 `Lead Agent` 时读取工具列表并完成绑定，因此修改实际配置
  后需要重新启动 debug 进程才能生效。

## 4. 实施步骤与实时状态

### 步骤 1：创建工作进度和交接文档

状态：**已完成**

已完成：

- 创建本文档；
- 记录工作目的、当前配置差异、范围限制、实施步骤和中断接手方法。

### 步骤 2：向 Lead Agent 暴露 Tool

状态：**已完成**

已完成：

- 在当前实际生效的 `config.yaml` 保险工具区域登记
  `insurance_plan_recommendation`；
- 核对 `config.example.yaml` 中的同名条目保持一致；
- 增加中文配置注释，说明该 Tool 是 `Lead Agent` 进入保险方案推荐 Workflow 的模型
  可见入口，并注明已创建的 Agent 需要重启；
- 保持 `get_available_tools()` 的通用加载规则不变，没有把保险领域硬编码进 Harness。

### 步骤 3：重写 Tool docstring 并补充中文注释

状态：**已完成**

已完成：

- 说明保险方案推荐服务使用客户家庭情况、收入负债、健康、已有保障和保费预算；
- 说明不同客户的风险、家庭责任和经济能力不同，不能套用统一产品；
- 按实际 Workflow 顺序说明需求与缺口分析、档案确认、年度预算、保额确定与分配、
  险种和具体产品组合、保费试算、投保条件与理赔规则核验、最终方案；
- 明确这是一个可恢复、需要用户参与 Review 的业务任务，不是一次性文本生成；
- 明确 `start`、`interactions`、`respond` 等操作的使用时机和字段约束；
- 在函数实现附近补充中文注释，解释 Tool、`InsuranceService`、公共 Workflow
  dispatcher 和 `ToolRuntime` 的配合关系，以及缺少该边界时的后果。
- 明确用户提出保险方案推荐意图时应启动受控 Workflow，不能用一次性普通文本方案
  代替；
- 明确等待状态必须展示 `pending_interactions` 并等待用户回答，禁止模型自动接受或
  猜测 Review；
- 保留 Google-style `Args:`，并把 Review JSON 示例放在 `Args:` 之前，避免
  `@tool(parse_docstring=True)` 误解析示例键。

### 步骤 4：同步 README 与 AGENTS 文档

状态：**已完成**

已完成：

- 在用户文档中说明 `Lead Agent` 通过 `insurance_plan_recommendation` 进入受控任务；
- 在架构文档中说明该 Tool 必须同时出现在实际 `config.yaml` 和模板配置中；
- 不重复整份 Workflow 设计，只补充本次入口和 Tool 描述约束。
- 在根 `README.md` 说明修改工具配置后需要重启 Agent，并说明等待 Review 时不得自动
  确认或用普通文本方案替代 Workflow；
- 在 `backend/AGENTS.md` 记录 docstring 属于 LangChain 路由契约，以及
  `task_id`、`interaction_id`、`reviewed_revision` 的跨轮保留要求。

### 步骤 5：静态审查与完成交接

状态：**已完成**

已完成：

- 静态核对 `config.yaml` 与 `config.example.yaml`，确认两者使用相同的 Tool 名称、
  `insurance` 分组和 Python `use` 路径；
- 静态阅读重写后的 docstring，确认服务价值、业务阶段、等待交互、Review 回答协议和
  全部模型可见参数均已说明；
- 对本次涉及的 tracked 文档和 Python 文件执行 `git diff --check`，未发现空白错误；
- 未导入 Tool、未创建 Agent、未调用模型、未访问数据库、未运行 lint、pytest、测试
  收集或任何其它测试；
- 没有新增或修改测试代码。

## 5. 预计修改文件

- `config.yaml`：当前运行环境的 Tool 暴露配置。
- `business/src/business_platform/integrations/deerflow/tools.py`：Tool docstring 和中文注释。
- `README.md`：面向使用者的入口说明。
- `backend/AGENTS.md`：面向开发者的工具注册和运行说明。
- 本文档：持续进度和最终交接。

`config.example.yaml` 当前已经包含目标条目；除非静态核对发现不一致，否则不重复修改。

## 6. 中断后的接手方法

1. 先查看第 4 节，找到第一个不是“已完成”的步骤。
2. 执行只读的 `git diff -- <目标文件>`，确认工作区已有改动；本仓库在本任务开始前已有
   大量用户改动，不得重置、清理或覆盖无关文件。
3. 暴露 Tool 时只修改配置，不要在 `Lead Agent` 或 Harness 中硬编码保险领域 Tool。
4. 修改 docstring 时保持 Google-style `Args:`；JSON 示例必须放在 `Args:` 之外，避免
   `@tool(parse_docstring=True)` 把 JSON 键误识别为函数参数。
5. 不得新增、修改或运行测试；未运行验证必须明确留在交接记录中。
6. 每完成一步，先更新本文档，再继续下一步。

## 7. 当前剩余工作

- 用户要求范围内的代码和文档工作已经完成，没有尚未实施的步骤。
- 修改后的 `config.yaml` 只会影响重新创建的 Agent；当前正在运行的 `backend/debug.py`
  必须退出并重新启动，新的 Lead Agent 才会绑定该 Tool。
- 本次没有进行运行验证；Tool 实际选择质量、DeepSeek 对扩展 docstring 的遵循情况和
  Workflow 首次 Review 展示仍属于未验证项，这是用户明确禁止测试所形成的限制。

## 8. 最终改动清单

### 8.1 当前运行配置

- `config.yaml`
  - 登记 `insurance_plan_recommendation`；
  - 增加中文注释，解释该条目与 Lead Agent、Workflow Review 及重启要求的关系。
- `config.example.yaml`
  - 开始本任务前已经存在一致条目，本次只做静态核对，没有重复修改。

### 8.2 Tool 代码

- `business/src/business_platform/integrations/deerflow/tools.py`
  - 重写 `insurance_plan_recommendation()` docstring；
  - 说明服务目的、客户差异、风险和经济能力、完整业务步骤及当前数据来源边界；
  - 说明自然语言方案推荐请求必须进入受控 Workflow；
  - 说明 INPUT、Review、task focus 和跨轮 respond 协议；
  - 说明 `task_id`、`interaction_id`、`reviewed_revision` 不得自行构造；
  - 补充 `ToolRuntime` owner 隔离、`InsuranceService` 领域启动和
    `execute_workflow_action()` 公共分发之间的中文注释。

### 8.3 用户及开发文档

- `README.md`
  - 增加对话入口、实际配置、Agent 重启和禁止自动确认的说明。
- `backend/AGENTS.md`
  - 增加 Tool 注册规则和 docstring 作为 LangChain 路由契约的开发约束。
- 本文档
  - 按步骤持续记录实施状态、完成内容和验证限制。

## 9. 后续接手与未验证项

本任务已经完成，不需要后续开发者继续写代码。如果以后获得运行验证授权，接手者可以：

1. 退出并重启 `backend/debug.py`；debug 模式使用内存业务仓储，重启后需要在同一新进程
   重新创建用于验证的客户档案。
2. 确认启动日志中配置工具数量比修改前增加 1。
3. 输入“请为客户 00003 启动保险方案推荐”，确认出现
   `workflow_name=insurance-plan-recommendation`。
4. 确认任务先展示完整档案并等待 accept/revise，且不会直接生成最终方案。

以上步骤本次均未执行。后续若发现模型仍未展示等待交互，应先检查 Tool 返回的
`pending_interactions` 是否完整，再决定是否需要为保险 Tool 增加与教学 Tool 类似的精简
等待状态投影；该行为改造不属于本次已获授权范围，不能在没有新需求确认时顺带实施。
