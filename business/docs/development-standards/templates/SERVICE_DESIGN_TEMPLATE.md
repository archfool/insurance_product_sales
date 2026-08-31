---
service_design_schema_version: "0.9"
service_design_revision: "0.1"
status: "DRAFT"
service_id: ""
service_version: ""
created_at: "YYYY-MM-DD"
updated_at: "YYYY-MM-DD"
implementation_paths: []
---

# `<Vertical Service 名称>` 服务设计

> 本文是该 Vertical Service 完整服务层设计的唯一正式定义处。任务 `docs/README.md` 只保存
> 服务职责范围摘要和本文链接；具体 Workflow 的 DAG、Node 和合同写入各 TaskDefinition 的
> 工作流蓝图。

## 1. 一页摘要

| 项目 | 内容 |
| --- | --- |
| 服务解决的问题 | `<一句话说明>` |
| 接受的主要请求 | `<启动、继续、查询等>` |
| 业务主体 | `<customer/order/...；没有则写不适用>` |
| Primary Capability | `<capability_id>` |
| TaskDefinition 数量 | `<数量和名称>` |
| 写操作或不可逆操作 | `<有/无；摘要>` |
| 当前阻塞问题 | `<数量和 ID>` |
| AI 新增与待确认事项 | `<数量和 ID>` |
| 相比上一 revision 的变化 | `<首次建立或变更摘要>` |

## 2. 服务职责范围

### 2.1 负责什么

- `<服务接受并负责完成的用户意图或业务操作>`

### 2.2 明确不负责什么

- `<相似但必须交给其它服务、普通聊天或人工处理的事项>`

### 2.3 触发和拒绝条件

| 场景 | 是否属于本服务 | 判定依据 | 处理方式 |
| --- | --- | --- | --- |
| `<用户请求>` | `<是/否>` | `<用户原话、受控状态或规则>` | `<选择服务/NoAction/交给其它服务>` |

## 3. 服务入口和 Lead Agent 边界

| 项目 | 设计 |
| --- | --- |
| Lead Agent 可见 Gateway Tool | `<一个垂直服务 Tool>` |
| Lead Agent 负责 | `<理解意图、选择服务、传递原话>` |
| Lead Agent 禁止 | `<组装复杂领域对象、猜 ID、直接调用 Workflow Node 等>` |
| ServiceAgent 负责 | `<在服务内选择完整 Capability>` |
| ServiceAgent 禁止 | `<绕过 Runtime、把自由文本当成功结果等>` |

## 4. 主体、身份和服务实例

| 项目 | 设计 |
| --- | --- |
| 主体类型 | `<customer/order/...>` |
| 主体从哪里解析 | `<强类型 Capability 输入/可信上下文>` |
| 何时必须确定 | `<创建 TaskInstance 之前>` |
| 是否允许后续更换 | `<禁止/不适用>` |
| owner/scope 来源 | `<Runtime 受控来源>` |
| ServiceInvocation 创建条件 | `<明确条件>` |
| 同主体多实例处理 | `<选择、拒绝或确定性规则>` |
| 焦点的用途和限制 | `<仅导航，不授予权限>` |

## 5. Service Capability 目录

> Capability 必须对应完整 Handler 或完整 Workflow；不能把内部 Workflow Node 展开成 Capability。

| Capability ID/版本 | 用户目的 | Handler / Workflow | 输入 Model | 输出 Model | TargetPolicy | CompletionPolicy | 副作用 | 可用状态 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `<id@version>` | `<目的>` | `<HANDLER/WORKFLOW + 目标>` | `<Model>` | `<Model>` | `<Policy>` | `<Policy>` | `<NONE/READ/WRITE/IRREVERSIBLE>` | `<条件>` |

### 5.1 Capability 选择规则

- `<哪些用户意图选择哪些 Capability>`
- `<哪些相似意图必须拒绝或请求 Input>`
- `<哪些 Runtime 状态会隐藏或收窄 Capability>`

## 6. ServiceInvocation、Run 和 Interaction 生命周期

| 动作/事件 | 前置状态 | 目标怎样确定 | 状态变化 | 成功结果 | 等待/失败 |
| --- | --- | --- | --- | --- | --- |
| `start` | `<条件>` | `<创建新 Invocation/复用禁止>` | `<变化>` | `<结果>` | `<处理>` |
| `respond` | `<PENDING Interaction>` | `<由可信 Continuation 定位>` | `<变化>` | `<结果>` | `<处理>` |
| `status` | `<条件>` | `<候选选择规则>` | `<无写入>` | `<结果>` | `<处理>` |
| `pause/resume/cancel` | `<条件>` | `<目标规则>` | `<变化>` | `<结果>` | `<处理>` |

必须说明：

- Primary Run 与其它 Run 的关系；
- 待答 Interaction 怎样进入下一轮；
- 同一服务是否允许重复、并行或嵌套 Invocation；
- 同一实例为什么不能偷偷切换主体；
- 旧 Run 怎样保留，何时使用 stale 标记而不是删除。

## 7. TargetPolicy 和目标选择

| Capability/Action | 是否由模型选目标 | 候选来源 | 无候选 | 唯一候选 | 多候选 | 需要修正时 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `<id/action>` | `<是/否>` | `<Repository/Continuation>` | `<Input/NoAction/拒绝>` | `<执行>` | `<Selection/拒绝>` | `<仅允许的有限修正>` |

记录所有 Action 与实例、Run、Interaction 的组合约束。Prompt 只能解释语义，不能代替
TargetPolicy、状态校验或租约后的只读复核。

## 8. 跨服务协调和副作用边界

| 操作 | 影响的对象或旧结果 | 副作用级别 | 写策略/服务边界 | 幂等或并发 | 失败后对账 |
| --- | --- | --- | --- | --- | --- |
| `<操作>` | `<对象>` | `<级别>` | `<必须经过的 Service/Policy>` | `<规则>` | `<Probe/人工处理>` |

明确哪些写操作属于本服务，哪些必须调用其它服务的公开 API，哪些操作会让既有结果变为 stale。

## 9. TaskDefinition 目录

| TaskDefinition namespace/name/version | 工作范围 | 主/子 Workflow | 启动它的 Capability 或父 Workflow | 正式结果 | 工作流蓝图 |
| --- | --- | --- | --- | --- | --- |
| `<namespace/name/version>` | `<独立任务范围>` | `<PRIMARY/SUBWORKFLOW>` | `<来源>` | `<Result Model>` | `[蓝图](workflow_blueprints/{task-definition-name}/v{version}.md)` |

一个 TaskDefinition 必须对应一份工作流蓝图。不要在本节复制 DAG。

## 10. ServiceAgent Prompt 设计合同

> 这里只记录 Prompt 设计规则，不复制代码中的完整 Prompt 文本。

### 10.1 职责

- `<模型必须完成的判断>`

### 10.2 可以使用的事实

- `<用户原话、模型可见强类型状态等>`

### 10.3 禁止事项

- `<不得猜 ID、不得补授权、不得把普通正文当成功等>`

### 10.4 最小正确示例

~~~text
<一个最小的 Capability 选择或受控 Interaction 回答示例>
~~~

### 10.5 常见错误示例

~~~text
<一个最常见错误，以及必须怎样避免>
~~~

### 10.6 最终 Prompt 实现位置

| Prompt/description | 代码位置 | 设计—代码核对要求 |
| --- | --- | --- |
| `<名称>` | `<path:symbol>` | `<职责、事实边界、禁止事项和示例必须对应>` |

## 11. 服务级失败、等待和结束语义

| 情况 | Capability 是否执行 | Service/Run 状态 | 用户看到什么 | 是否可自动重试 | 恢复方式 |
| --- | --- | --- | --- | --- | --- |
| `<情况>` | `<是/否/未知>` | `<状态>` | `<结果>` | `<是/否>` | `<处理>` |

普通 `AIMessage.content` 不能成为成功结果。等待必须使用真实 Interaction；执行后异常不能伪装成
输入修正或自动重放写操作。

## 12. 当前需求和服务规则核对

| Requirement ID | 当前要求 | 当前状态 | 本文落点 | 关联 Capability/TaskDefinition | 已知依据（可空） |
| --- | --- | --- | --- | --- | --- |
| `REQ-SVC-001` | `<要求>` | `<当前有效/待确认/已替代>` | `<章节>` | `<id>` | `<开发者确认/SRC/无>` |

## 13. AI 新增与待确认事项

| ID | 类别 | 内容 | 为什么出现 | 影响范围 | 风险 | 建议 | 是否阻塞 | 开发者结论 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ASM-SVC-001` | `<TEMPORARY_ASSUMPTION/OPTIONAL_PROPOSAL/CONFLICT/OPEN_QUESTION/DERIVED>` | `<内容>` | `<原因>` | `<Capability/TaskDefinition>` | `<高/中/低>` | `<建议>` | `<是/否>` | `<pending/accepted/rejected>` |

## 14. 审批与变更记录

### 14.1 当前批准记录

| 项目 | 内容 |
| --- | --- |
| approved service design revision | `<未批准则写未批准>` |
| 确认者 | `<可识别名称；不记录角色>` |
| 确认日期 | `<YYYY-MM-DD>` |
| 未阻塞事项 | `<ID>` |

### 14.2 变更记录

| revision | 日期 | 变化 | 受影响 Capability/TaskDefinition | 是否需要更新蓝图 | 开发者确认 |
| --- | --- | --- | --- | --- | --- |
| `0.1` | `<YYYY-MM-DD>` | `<首次建立>` | `<范围>` | `<是/否>` | `<状态>` |
