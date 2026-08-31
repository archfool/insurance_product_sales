# 编号 10086 教学指导服务文档

本目录是 `tutorial.guidance@2` 的工作流蓝图试点入口。当前文档根据版本 `6` 的已有代码整理，
用于让开发者审核“代码目前怎样运行”；它们不是对历史原始需求的还原，也尚未成为已批准的设计
基线。

## 服务职责范围摘要

编号 10086 教学指导服务只在用户明确进入该服务时，管理一项可恢复的文章写作教学任务：它负责
启动或继续任务、查询状态和待答项、提交真实 Workflow Interaction 的回答，以及暂停、恢复和取消
任务。新任务的启动还要求用户原话明确包含完整编号 `10086`。

普通文章写作、润色或咨询如果没有明确编号 `10086`，不属于本服务的新任务启动范围。Lead Agent
只选择 `tutorial_guidance_service` 并传递用户原话；ServiceAgent 只选择完整的 Primary
Capability。两者都不能直接调用 `collect-topic`、`draft-article`、`confirm-article` 等内部
Workflow Node，也不能替用户确认、选择或编造文章主题。

完整服务层规则见 [SERVICE_DESIGN.md](SERVICE_DESIGN.md)。

## TaskDefinition 与工作流蓝图

| TaskDefinition | 工作范围 | 蓝图状态 | 工作流蓝图 |
| --- | --- | --- | --- |
| `tutorial/tutorial-write-article/6` | 从主题收集到最终文章交付的主 Workflow | `NEEDS_CLARIFICATION`（3 个高风险问题） | [v6](workflow_blueprints/tutorial-write-article/v6.md) |
| `tutorial/tutorial-editorial-review/6` | Dispatch 选择后独立生成编辑审阅意见 | `READY_FOR_REVIEW` | [v6](workflow_blueprints/tutorial-editorial-review/v6.md) |
| `tutorial/tutorial-archive-article/6` | 对用户已确认的文章生成归档摘要 | `READY_FOR_REVIEW` | [v6](workflow_blueprints/tutorial-archive-article/v6.md) |

蓝图导航和状态说明见 [workflow_blueprints/README.md](workflow_blueprints/README.md)。一个
`TaskDefinition` 只对应一份当前工作流蓝图。

## 当前资料情况

本次没有发现独立的需求文档、会议纪要或其它需要纳入资料区的原始材料，因此不创建空的
`source_materials/` 和 `SOURCE_INDEX.md`。开发者已经确认的服务范围以工作流蓝图驱动开发方案
中的当前决定为依据；其余具体行为均明确标为从版本 `6` 代码整理的 `DERIVED` 项，等待开发者
审核。

## 当前试点边界

- 开发者已在 2026-08-26 将阶段 C 标记为已完成，但暂不进行内容审核和升级；阶段完成只表示
  本轮 as-built 文档生成与格式试点已经关闭，不改变以下文档审批状态；
- 本次只补写 as-built 文档，不修改现有 Workflow 代码；
- 不包含代码测试或业务验收；
- 不创建设计—代码核对表；蓝图第 18 节只记录本次反向整理使用的实际代码映射；
- 所有文档均未获批准；主蓝图和服务设计因三个高风险问题处于 `NEEDS_CLARIFICATION`，两个
  child 蓝图处于 `READY_FOR_REVIEW`。AI 不会把任何状态改为 `APPROVED_FOR_IMPLEMENTATION` 或
  `IMPLEMENTED`；
- 开发者审核后，需要把接受、拒绝或修改的 `DERIVED` 项写回文档并形成新的 revision。
