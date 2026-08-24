# 教学资料

本目录保存面向新手开发者的业务平台学习资料。这里的文档侧重解释“系统实际怎样运行”，使用
真实日志、调用顺序和流程图帮助读者理解 Lead Agent、ServiceAgent、Workflow、Tool 和 Runtime
之间的分工。

当前资料：

- [从 debug.log 看 Lead Agent 与 ServiceAgent 的完整调用流程](LEAD_AND_SERVICE_AGENT_LLM_CALL_FLOW_FROM_DEBUG_LOG.md)：基于 `backend/debug.log` 第 13674～13689 行，逐行解释一次客户档案修改请求中的 5 次 LLM 调用、3 次 ServiceAgent Tool 选择及其数据依赖。
- [保险方案推荐：业务逻辑学习流程图](INSURANCE_PLAN_RECOMMENDATION_BUSINESS_FLOW.md)：面向非代码
  业务人员解释客户确认、档案归档、预算与已有保障、保额 Review、产品保费 Review、理赔和
  最终交付，以及硬失败与业务警告的边界。

后续新增资料时，应优先使用通俗中文，并明确区分：

- 哪一步调用了 LLM；
- 哪一步只是中间件或 Python Runtime；
- 哪一条日志只表示 Tool 被模型选中；
- 哪一条日志才能证明 Tool 已经校验或执行；
- 多轮调用属于正常编排、协议修正还是失败重试。
