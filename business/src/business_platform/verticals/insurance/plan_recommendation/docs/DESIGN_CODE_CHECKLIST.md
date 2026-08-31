# 保险方案推荐 v13 设计—代码核对表

> 本表核对已经批准的服务设计、三份工作流蓝图和实际代码。它不是测试报告、业务验收报告，
> 也不是新的运行时组件。本次按开发者要求没有新增、修改或运行测试；文中的“通过”只表示
> 设计—代码静态核对通过。

## 1. 核对身份

| 项目 | 内容 |
| --- | --- |
| service_id | `insurance.plan-recommendation` |
| `SERVICE_DESIGN.md` | [SERVICE_DESIGN.md](SERVICE_DESIGN.md)，revision `0.5` |
| 主 Workflow 蓝图 | [insurance-plan-recommendation/v13.md](workflow_blueprints/insurance-plan-recommendation/v13.md) |
| 客观方案蓝图 | [insurance-plan-objective-design/v13.md](workflow_blueprints/insurance-plan-objective-design/v13.md) |
| 主观调整蓝图 | [insurance-plan-subjective-adjustment/v13.md](workflow_blueprints/insurance-plan-subjective-adjustment/v13.md) |
| approved blueprint revision | 三份均为 `1.0` |
| source index revision | `2` |
| TaskDefinition | `insurance/insurance-plan-recommendation/13`；`insurance/insurance-plan-objective-design/13`；`insurance/insurance-plan-subjective-adjustment/13` |
| 实现 commit/PR | 当前为本地未提交工作区；工作区还包含本次编码前已存在、部分已暂存的蓝图试点文档，不能把它们误算成单一提交 |
| 核对日期 | `2026-08-28` |
| 核对者 | Codex；最终设计批准和实现授权来自开发者 |

## 2. 总体结论

| 项目 | 结论 |
| --- | --- |
| 蓝图与代码是否一致 | 是；原先延期的超时默认值已经在后续专项中落实 |
| blocking 偏差数量 | `0` |
| resolved 偏差数量 | `8` |
| approved_exception 数量 | `0` |
| 是否需要更新工作流蓝图 | 已同步到三份 v13 revision `1.0`；五阶段 DAG 不变，M2 的来源、输入模式、副作用和失败合同按批准设计断代替换 |
| 是否需要新的 TaskDefinition version | 已完成；三份 TaskDefinition/Skill 升为 `13`，Service/Capability 升为 `9`，不注册 v12 兼容入口 |

核对结论的边界：三个 Workflow 的身份、20 个 Step、直接依赖、强类型合同、Interaction、
Convergence、MAPPER、Service Capability 和确定性规则均已与代码逐项对应。真实运行、模型输出
质量、数据库恢复和外部接口没有在本次核对中执行。

## 3. Service 设计对照

| `SERVICE_DESIGN.md` 规则 | 代码位置或对象 | 实际实现 | 结果 | 备注 |
| --- | --- | --- | --- | --- |
| 一个垂直服务只向 Lead 暴露一个完整 Primary Capability | `plan_service.py:build_insurance_plan_service_registration()` | Service `9` 只注册 `insurance.plan-recommendation.primary@9`，Node 不成为 Capability | `match` | Service 内部再启动完整 Workflow |
| Primary 指向主 Workflow v13 | `plan_service.py`、`service.py:InsuranceService.start_plan_recommendation()` | `start` 创建 `insurance/insurance-plan-recommendation/13` 根任务 | `match` | v12 不再注册，旧未完成任务不恢复 |
| 创建前绑定客户主体 | `plan_service.py` 的 subject resolver/TargetPolicy；`service.py:start_plan_recommendation()` | `start.customer_id` 在创建 Invocation 和 Task 前解析并再次读取正式档案；后续 action 复用真实 Run 主体 | `match` | 不从焦点或历史猜客户 |
| TargetPolicy 版本 7，模型不选择 Invocation/Run | `INSURANCE_PLAN_TARGET_POLICY`、TargetPolicy handler | `model_selects_target=False`；Runtime 按真实状态产生唯一候选、Selection、Input、NoAction、拒绝或有限修正 | `match` | 取得目标后仍复核真实 Interaction |
| `respond` 只能处理真实 PENDING Interaction | `plan_service.py:_insurance_plan_model_input_schema()` 和 TargetPolicy | 动态 Schema 固定真实 `interaction_id` 和回答分支；Continuation、owner、Invocation、Run、Task、kind 再核对 | `match` | 旧回答不会落到别的任务 |
| Stage 4 禁止修改客户事实、主题和预算 | `plan_service.py:_requests_protected_subjective_change()`、TargetPolicy | 对主观 child 的 `REVISE` 指令先做确定性保护字段检查；命中时不消费 Review | `match` | 如需改变上下文，新建任务 |
| `RETURN_IMMEDIATELY` 和执行后只读 Probe | `ServiceCapabilityDefinition`、`WorkflowCapabilityStateProbe` | Primary 使用 `RETURN_IMMEDIATELY`；执行开始后的异常先读取真实 Task 对账 | `match` | 不把普通 `AIMessage.content` 当成功 |
| 任务快照不写正式客户档案或方案业务表 | `service.py`、`workflow.py`、全部 Skill side effect | 只有 M1 是 `READ`；其它方案 Skill 为 `NONE`；删除旧 `archive-profile` 和专用档案 Review 写策略 | `match` | 快照只进入 `TaskRepository` |
| 正式结果为 `FinalInsurancePlanDeliverable` | `plan_service.py:_task_output()` | 从固定 Step `assemble-final-deliverable` 读取并用正式 Model 复核后投影 | `match` | 主 TaskDefinition 不配置 Workflow Convergence 结果字段 |
| 同步执行 | Capability handler 与 `InsuranceService.start_plan_recommendation()` | 一次 Capability 调用推进到稳定等待或终态 | `match` | 不展示更细 Node 进度 |
| 当前超时配置 | `SkillDefinition`、`ServiceCapabilityDefinition`、Service Capability Executor、`plan_service.py` | 公共 Agent/Handler/Capability 默认值为 180 秒、120 秒和 300 秒；显式 `None` 不启动 Capability 总倒计时；本服务仍显式为 300 秒 | `match` | 默认值和具体服务覆盖互不冲突 |

## 4. Workflow 身份与版本对照

| Workflow | namespace/name/version | requires_subject | input_model | result_step/result_model | Agent、记忆和预算 | 代码位置 | 结果 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 主 Workflow | `insurance/insurance-plan-recommendation/13` | `True` | `PlanRecommendationTaskInputV13` | `None/None`；Service 从 M9 读取 `FinalInsurancePlanDeliverable` | `model_name=None`；`include_memory_context=False`；M5 Input 最多 3 轮，M6 最多 3 Candidate | `workflow.py:build_plan_recommendation_task_definition()` | `match` |
| 客观方案 Workflow | `insurance/insurance-plan-objective-design/13` | `True` | `ObjectivePlanWorkflowInput` | `assemble-objective-plan` / `ObjectiveInsurancePlanResult` | `model_name=None`；不加载主体记忆；Workflow 最多 3 Run | `workflow.py:build_objective_plan_task_definition()` | `match` |
| 主观调整 Workflow | `insurance/insurance-plan-subjective-adjustment/13` | `True` | `SubjectiveAdjustmentWorkflowInput` | `assemble-adjusted-plan` / `AdjustedInsurancePlanResult` | `model_name=None`；不加载主体记忆；Workflow 最多 5 Run | `workflow.py:build_subjective_plan_task_definition()` | `match` |

说明：主 Workflow 没有 Workflow Convergence。现有 Runtime 只允许为具有 Workflow
Convergence 的 `TaskDefinition` 配置 `result_step_id/result_model`，所以主 Workflow 把 M9 作为固定
终点，由 Service 读取并再次校验。这不改变销售人员获得的正式结果。

## 5. DAG 拓扑对照

### 5.1 主 Workflow

| 蓝图 Node/Step ID | kind | 蓝图与代码直接依赖 | 目标与版本 | 代码位置 | 结果 |
| --- | --- | --- | --- | --- | --- |
| `NODE-M-01` / `load-customer-profile-snapshot` | `SKILL` | 无 | `insurance-plan-load-customer-profile@13` | `workflow.py:_M1`、`build_plan_recommendation_task_definition()` | `match` |
| `NODE-M-02` / `load-existing-policy-snapshot` | `SKILL` | 无 | `insurance-plan-load-existing-policies@13` | `workflow.py:_M2` | `match` |
| `NODE-M-03` / `reconcile-loaded-context` | `SKILL` | M1、M2 | `insurance-plan-reconcile-loaded-context@13` | `workflow.py:_M3` | `match` |
| `NODE-M-04` / `review-loaded-context` | `SKILL` | M3 | `insurance-plan-review-loaded-context@13` | `workflow.py:_M4` | `match` |
| `NODE-M-05` / `complete-customer-context` | `SKILL` | M4 | `insurance-plan-complete-customer-context@13` | `workflow.py:_M5` | `match` |
| `NODE-M-06` / `review-completed-customer-context` | `SKILL` | M5 | `insurance-plan-review-customer-context@13` | `workflow.py:_M6` | `match` |
| `NODE-M-07` / `design-objective-insurance-plan` | `SUBWORKFLOW` | M6、M2 | `insurance/insurance-plan-objective-design/13` | `workflow.py:_M7` | `match` |
| `NODE-M-08` / `adjust-insurance-plan` | `SUBWORKFLOW` | M6、M2、M7 | `insurance/insurance-plan-subjective-adjustment/13` | `workflow.py:_M8` | `match` |
| `NODE-M-09` / `assemble-final-deliverable` | `SKILL` | M6、M2、M7、M8 | `insurance-plan-assemble-final-deliverable@13` | `workflow.py:_M9` | `match` |

### 5.2 客观方案 Workflow

| 蓝图 Node/Step ID | kind | 蓝图与代码直接依赖 | 目标与版本 | 代码位置 | 结果 |
| --- | --- | --- | --- | --- | --- |
| `NODE-O-01` / `analyze-existing-policy-position` | `SKILL` | 无 | `insurance-plan-analyze-existing-policies@13` | `workflow.py:_O1` | `match` |
| `NODE-O-02` / `build-preliminary-insurability-constraints` | `SKILL` | 无 | `insurance-plan-build-insurability-constraints@13` | `workflow.py:_O2` | `match` |
| `NODE-O-03` / `load-eligible-product-offers-snapshot` | `SKILL` | 无 | `insurance-plan-load-product-offers@13` | `workflow.py:_O3` | `match` |
| `NODE-O-04` / `design-coverage-product-and-core-structure` | `SKILL` | O1、O2、O3 | `insurance-plan-design-objective-plan@13` | `workflow.py:_O4` | `match` |
| `NODE-O-05` / `calculate-premium` | `SKILL` | O1、O2、O3、O4 | `insurance-plan-calculate-objective-premium@13` | `workflow.py:_O5` | `match` |
| `NODE-O-06` / `assemble-objective-plan` | `SKILL` | O1～O5 | `insurance-plan-assemble-objective-result@13` | `workflow.py:_O6` | `match` |

### 5.3 主观调整 Workflow

| 蓝图 Node/Step ID | kind | 蓝图与代码直接依赖 | 目标与版本 | 代码位置 | 结果 |
| --- | --- | --- | --- | --- | --- |
| `NODE-S-01` / `analyze-claim-scenarios` | `SKILL` | 无 | `insurance-plan-analyze-claim-scenarios@13` | `workflow.py:_S1` | `match` |
| `NODE-S-02` / `analyze-structure-adjustment-options` | `SKILL` | 无 | `insurance-plan-analyze-structure-options@13` | `workflow.py:_S2` | `match` |
| `NODE-S-03` / `apply-subjective-plan-adjustment` | `SKILL` | S1、S2 | `insurance-plan-apply-subjective-adjustment@13` | `workflow.py:_S3` | `match` |
| `NODE-S-04` / `recalculate-and-revalidate-adjusted-plan` | `SKILL` | S1、S2、S3 | `insurance-plan-recalculate-and-revalidate@13` | `workflow.py:_S4` | `match` |
| `NODE-S-05` / `assemble-adjusted-plan` | `SKILL` | S1～S4 | `insurance-plan-assemble-adjusted-result@13` | `workflow.py:_S5` | `match` |

拓扑结论：

- [x] 代码 Step 集合与三份蓝图第 8 节正式拓扑表一致；
- [x] 没有额外增加或遗漏 Step；
- [x] 所有直接依赖一致；
- [x] M1/M2、O1/O2/O3、S1/S2 的并行关系一致；
- [x] 两个 Subworkflow 使用精确版本和显式 MAPPER；
- [x] 稳定 Step ID 没有因实现方便而更名。

## 6. 输入输出合同对照

所有本次新增 Model 都集中在 `plan_recommendation/models.py`，使用封闭 Pydantic 合同。正式客户
档案字段在 `verticals/insurance/models.py`；确定性转换在 `plan_recommendation/rules.py`。

| Node/合同 | 模型输入 → 正式输出 | Runtime 校验/转换 | 关键字段所有权 | 结果 |
| --- | --- | --- | --- | --- |
| 主根输入 | `PlanRecommendationTaskInputV13` | TaskDefinition 精确校验；Service start 只提供客户、原话和日期 | `customer_context_answer` 仅供受控 M5 Continuation，不在 start Schema | `match` |
| M1 | `EmptySkillInput` → `StoredCustomerProfileSnapshot` | `_load_profile_handler()`、`build_stored_profile_snapshot()` | Handler 读取 TaskMemoryContext 并生成快照 ID/fingerprint | `match` |
| M2 | `EmptySkillInput` → `ExistingPolicyLoadOutput` | `_build_load_existing_policies_handler()`、`HttpExistingPolicySnapshotSource.fetch()`、`normalize_existing_policy_snapshot()` | HTTP Adapter 生成 `source_snapshot`；Python 重算 `normalized_snapshot`；AI 不参与 | `match` |
| M3 | `EmptySkillInput` → `LoadedCustomerContextCandidate` | `_reconcile_loaded_context_handler()`、`reconcile_profile_and_policies()` | 差异和采用来源由 Python 生成 | `match` |
| M4 | `EmptySkillInput` → `ConfirmedLoadedCustomerContext` | `_review_loaded_context_handler()` + Confirmation | AI 不参与；Runtime 管理决定和 ID | `match` |
| M5 | `CustomerContextCompletionDraft` → `CustomerContextCompletionOutput` | `_complete_customer_context_handler()`、客户上下文规则 | AI 负责候选、问题和低风险建议；Handler 合并回答、评估关键字段、控制轮次 | `match` |
| M6 | `CustomerContextReviewDraft` → `ConfirmedCustomerContextSnapshot` | `_review_customer_context_handler()`、`_apply_review_draft()` | AI 只改销售人员明确点名字段；Handler 冻结保护 fingerprint | `match` |
| M7 child | `ObjectivePlanWorkflowInput` → `ObjectiveInsurancePlanResult` | `_objective_handoff()` + child result_model | Mapper 组装，不让模型填写 subject/runtime 字段 | `match` |
| M8 child | `SubjectiveAdjustmentWorkflowInput` → `AdjustedInsurancePlanResult` | `_subjective_handoff()` + child result_model | Mapper 传递确认上下文、客观结果和冻结快照 | `match` |
| M9 | `FinalDeliverableDraft` → `FinalInsurancePlanDeliverable` | `_assemble_final_deliverable_handler()`、Service `_task_output()` | AI 只写 S07/M04；Handler复用最终方案、M03、warnings、快照引用 | `match` |
| O1 | `ExistingPolicyPositionDraft` → `ExistingPolicyPosition` | `_existing_policy_position_handler()`、`build_existing_policy_position()` | KEEP、保费和引用由 Handler 固定 | `match` |
| O2 | `PreliminaryInsurabilityAssessmentDraft` → `PreliminaryInsurabilityAssessment` | `_preliminary_insurability_handler()` | 只称初步判断；成员引用由 Handler 验证 | `match` |
| O3 | `ProductOfferSnapshotSkillInput` → `ProductOfferSnapshot` | `_product_offer_snapshot_handler()`、`build_product_offer_snapshot()` | `GENERATE`/`REUSE` 是封闭联合；ID/fingerprint 由 Handler 生成 | `match` |
| O4 | `ObjectivePlanDraft` → `ObjectivePlanCandidate` | `_objective_plan_handler()`、`assemble_plan()` | AI 做方案判断；名称、产品事实、金额、合计、ID、warnings 由 Handler 派生 | `match` |
| O5 | `EmptySkillInput` → `PremiumCalculationResult` | `_calculate_objective_premium_handler()`、`calculate_premium()` | 完全确定性 G06 | `match` |
| O6 | `EmptySkillInput` → `ObjectiveInsurancePlanResult` | `_assemble_objective_result_handler()` | 只组合同 Run 强类型输出 | `match` |
| S1 | `ClaimScenarioAnalysisDraft` → `ClaimScenarioAnalysis` | `_claim_scenario_handler()`、`formalize_claim_scenarios()` | 严重冲突必须引用冻结事实和当前方案产品/责任 | `match` |
| S2 | `StructureAdjustmentOptionsDraft` → `StructureAdjustmentOptions` | `_structure_options_handler()`、`formalize_structure_options()` | AI 提建议；Handler 固定 ID/引用 | `match` |
| S3 | `AdjustedPlanDraft` → `AdjustedPlanCandidate` | `_adjusted_plan_handler()`、`build_adjusted_candidate()` | AI 改业务方案；Handler 复制保护上下文并生成正式方案 | `match` |
| S4 | `EmptySkillInput` → `AdjustedPlanValidationResult` | `_revalidate_adjusted_plan_handler()`、`build_adjusted_validation()` | 完全确定性复算和硬边界检查 | `match` |
| S5 | `EmptySkillInput` → `AdjustedInsurancePlanResult` | `_assemble_adjusted_result_handler()` | 只组合同 Run 强类型输出 | `match` |

重点检查：

- [x] 模型输入都是封闭强类型合同，没有裸 `dict[str, Any]`；
- [x] Runtime ID、快照 ID、fingerprint、金额合计和 Evaluator 结论没有暴露给模型填写；
- [x] Handler 派生字段没有在 AI Draft 中重复定义；
- [x] 每个活动 Skill 都有正式 `output_model`；
- [x] 输出合同失败不会进入 ServiceAgent 参数修正或自动重放 Handler。

## 7. Node 行为对照

| Node | 蓝图责任 | 实际处理 | 结果 |
| --- | --- | --- | --- |
| M1 | 加载正式档案 | 只从根任务冻结记忆读取；身份不符或记忆缺失强类型失败 | `match` |
| M2 | 每任务一次性取得存量保单 | 按 `config.yaml` 调用 HTTP API，校验 customer/as_of/member 后冻结 `source_snapshot` 和 `normalized_snapshot`；失败不重试、不回退 AI | `match` |
| M3 | 以保单来源为准核对差异 | Python 对档案 policies 与存量快照逐项比较并写明采用来源 | `match` |
| M4 | 展示并确认加载基线 | Handler 构造完整 Confirmation；拒绝不修改原快照 | `match` |
| M5 | 三轮内补全 M01/S01/S02 | `continuation_state` 累积；高风险不得靠 AI 假设；第三轮仍缺失则失败 | `match` |
| M6 | 最多三个客户上下文 Candidate | 第一轮不自由改档案；后续只按明确 instructions 修改指定字段 | `match` |
| M7 | 运行客观方案 | 确定性 Mapper 创建 child；等待 child Review 后取得正式结果 | `match` |
| M8 | 运行主观调整 | 确定性 Mapper 传入冻结上下文和客观方案；不得返回 M5/M6 | `match` |
| M9 | 输出最终交付 | 不重写方案，只补 S07、M04 并汇总 M03 和引用 | `match` |
| O1 | G02 只做加保 | 旧保单全部 KEEP；计算已有保障和缺口，不生成退保/替换 | `match` |
| O2 | G03 贯穿式约束 | 输出初步可投性判断、未知项和预核保建议，不承诺核保结论 | `match` |
| O3 | 冻结可选产品和价格基础 | 首 Run GENERATE 中国平安产品；后续 Run 只接受真实快照 REUSE | `match` |
| O4 | 合并 G04/G05/基础 G07 | 同时设计产品、成员、责任、保额、期限、缴费和基础结构 | `match` |
| O5 | 明确保费试算 Node | 计算未来已有保费、新增保费、合计、原预算和 1.10 容忍上限 | `match` |
| O6 | 形成完整客观 Candidate | 合并 O1～O5 并交给规则 Evaluator 和人工 Review | `match` |
| S1 | G10 反向核验 | 只有可由冻结强类型证据直接证明的冲突才标硬冲突 | `match` |
| S2 | G07 主观结构建议 | 只输出与当前方案有关的设置、利弊、前提和建议级别 | `match` |
| S3 | 修改全部业务方案字段 | 可改产品/责任/保额/期限/缴费/结构；保护上下文不可改 | `match` |
| S4 | 复算并重新复核 | 检查保护 fingerprint、产品引用、只加保、G03、G10 和预算 | `match` |
| S5 | 形成完整主观 Candidate | 合并 S1～S4，交给规则 Evaluator 和人工 Review | `match` |

## 8. Prompt 设计合同对照

| Prompt | 蓝图职责 | 代码位置 | 实际边界 | 结果 |
| --- | --- | --- | --- | --- |
| ServiceAgent | 只选择完整 Primary action，不直接做方案 | `plan_service.py:VerticalServiceDefinition.agent` | 禁止猜客户/Run/Interaction；动态 Schema 和 TargetPolicy 承担真实约束 | `match` |
| 主 Workflow Agent | 只处理当前唯一主 Node | `workflow.py:build_plan_recommendation_task_definition()` | 不改主体、正式档案、保护上下文或 DAG；M2 使用 `DISABLED`，MAPPER 不交给模型 | `match` |
| 客观 Workflow Agent | 做 G02～G06 业务判断但不填系统派生字段 | `workflow.py:build_objective_plan_task_definition()` | 产品快照、G03称呼、只加保和反馈边界写入 Prompt，Python 仍复核 | `match` |
| 主观 Workflow Agent | 做 G07/G10 和方案调整 | `workflow.py:build_subjective_plan_task_definition()` | 禁止改客户事实/主题/预算；严重冲突必须有证据，Python 再复核 | `match` |
| 20 个 Skill description | 每个 Node 只看自己的职责和 Schema | `workflow.py:_main_skill_bindings()`、`_objective_skill_bindings()`、`_subjective_skill_bindings()` | description 与 input/output Model、AI/Handler 分工一致 | `match` |

- [x] 蓝图只记录 Prompt 设计合同，没有复制完整实现 Prompt；
- [x] Prompt、description 和 Model 使用相同字段含义；
- [x] Prompt 没有代替 TargetPolicy、Pydantic、Handler、Evaluator、CAS 或 lease；
- [x] AI 新增设计和假设均有集中记录或强类型边界。

## 9. Dispatch 对照

不适用。三份 Workflow 都没有 Dispatch；代码没有额外注册 Dispatch binding。

## 10. Subworkflow 对照

| 调用 Step | child 精确目标 | handoff mode | Mapper 职责 | parent → child | child 校验 | 结果 |
| --- | --- | --- | --- | --- | --- | --- |
| `design-objective-insurance-plan` | `insurance/insurance-plan-objective-design/13` | `MAPPER` | `_objective_handoff()` 只读取父业务快照并返回封闭结果 | 确认客户上下文 + 存量保单快照 | `ObjectivePlanWorkflowInput` | `match` |
| `adjust-insurance-plan` | `insurance/insurance-plan-subjective-adjustment/13` | `MAPPER` | `_subjective_handoff()` 只读取父业务快照和正式 objective child result | 确认上下文 + 存量保单 + 产品快照 + objective result | `SubjectiveAdjustmentWorkflowInput` | `match` |

两个 Mapper 都在主 `TaskRegistration` 局部注册；不访问外部系统，不生成 owner、subject、root、
parent、depth 或 `__workflow_parent__`，也没有失败后转 LLM 的回退路径。

## 11. Interaction 对照

| Interaction | 类型 | 创建位置 | 展示和回答合同 | ID/旧回答约束 | 接受、修改或拒绝 | 结果 |
| --- | --- | --- | --- | --- | --- | --- |
| 加载基线确认 | 正常路径 `Confirmation`；Rule `NEEDS_HUMAN` 时兜底 `Review` | M4 + `CONV-M-01` | Confirmation 展示加载基线；兜底 Review 由 `_loaded_context_review_prompt()` 展示同一 Candidate | 动态 Schema 固定真实 ID；Runtime 一次性消费 | 正常接受继续；拒绝 FAILED；兜底入口不替代 Confirmation | `match` |
| 客户上下文补充 | `Input`，最多 3 轮 | M5 `SkillNeedsInput` | `customer_context_answer` 可一次补本轮多个字段 | path 和轮次受控；`continuation_state` 保留前轮 | 回答后重跑当前 Node；高风险仍缺失最终 FAILED | `match` |
| 客户上下文审核 | `Review` | M6 Human Evaluator | 完整展示事实、推断、主题、预算和假设 | Candidate revision 受控 | ACCEPT 冻结；REVISE 新 Candidate；REJECT FAILED | `match` |
| 客观方案审核 | Workflow `Review` | O6 后 Human Evaluator | 逐产品、成员、责任、保额、保费、期限展示 | Run/Candidate revision 受控 | ACCEPT child 完成；REVISE 新 Run；REJECT FAILED | `match` |
| 主观方案审核 | Workflow `Review` | S5 后 Human Evaluator | 展示 G07/G10、调整方案和复算 | Run/Candidate revision 受控 | ACCEPT child 完成；REVISE 新 Run；REJECT FAILED | `match` |
| 多目标定位 | Service `Selection` | TargetPolicy | 只返回真实可执行候选 | 候选 ID 来自 Repository | 选择后重新复核；不让模型自由填目标 | `match` |

Confirmation 的 `rejection_reason` 只保存在 `ServiceCapabilityAttempt` 的完整调用审计；公共
Workflow Confirmation 只消费 `approved`。这项 Runtime 适配已由开发者批准并同步回蓝图。

## 12. Convergence 对照

| Convergence | scope | Producer/Candidate | Evaluator | feedback | budgets | 耗尽 | 代码位置 | 结果 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `CONV-M-01` | Node | M4 加载基线 | Rule `insurance-plan-loaded-context-rule@13`；Human escalation `insurance-plan-loaded-context-human-review@13`；正常接受后另建 Confirmation | 只有 Rule `NEEDS_HUMAN` 才进入兜底 Review | `max_iterations=1` | evaluator error=`FAIL`，不自动重跑 | `_single_confirmation_policy()`、`_loaded_context_review_prompt()` | `match` |
| `CONV-M-02` | Node | M6 客户上下文 Candidate | `insurance-plan-customer-context-human-review@13` | Review instructions 只用于下一 Candidate | `max_iterations=3`、`no_progress_limit=2` | `FAIL` | `_customer_context_review_policy()` | `match` |
| `CONV-O-01` | Workflow | 完整 O1～O6 Run | 规则 `insurance-plan-objective-constraint-evaluator@13`，通过后人工 Review | 进入下一完整 Run；产品快照 REUSE | `max_iterations=3`、`no_progress_limit=2` | `FAIL` | `_objective_workflow_policy()` | `match` |
| `CONV-S-01` | Workflow | 完整 S1～S5 Run | 规则 `insurance-plan-subjective-constraint-evaluator@13`，通过后人工 Review | Review instructions 进入下一 Run 的 `workflow_feedback` | `max_iterations=5`、`no_progress_limit=2` | `FAIL` | `_subjective_workflow_policy()` | `match` |

O5/S4 明确计算数据；Evaluator 只消费正式结果判断是否接受、进入人工 Review 或新 Run，不把
整个计算 Node 塞进 Evaluator。

## 13. 主体、记忆、字段所有权和服务边界

| 蓝图规则 | 代码位置 | 实际实现 | 结果 |
| --- | --- | --- | --- |
| subject 创建前绑定且不可变 | `plan_service.py`、`service.py:start_plan_recommendation()`、三个 `TaskDefinition.requires_subject` | Service 先解析并复核客户；child 继承同一 root subject | `match` |
| 正式档案只读 | `service.py`、M1 handler | 根任务创建时由 `TaskMemoryContext` 冻结；M1 不刷新、不写回 | `match` |
| Agent 不直接看到完整记忆 | 三个 `WorkflowAgentDefinition.include_memory_context=False` | M1 Handler 读取系统快照；AI 只读取当前 Node 强类型业务投影 | `match` |
| `customer_type` 一个主类型加多个辅助特征 | `insurance/models.py:CustomerType` | 正式档案字段可空；v13 只把主类型用于当前业务判断 | `match` |
| `focus_topic` 是本次咨询主题 | `insurance/models.py:FocusTopic`、M5/M6 | 可存在正式结构，但本 Workflow 只改任务快照 | `match` |
| 关键字段不等于 Pydantic 必填 | `rules.py:critical_field_rules()` | 关键性由当前 Workflow 规则评估，没有给全局档案字段加通用标签 | `match` |
| 存量保单优先 | `rules.py:reconcile_profile_and_policies()` | 差异展示并明确计算采用存量保单快照；原快照不直接修改 | `match` |
| 方案只在任务内存在 | `InsurancePlanSnapshot`、三个 Workflow 输出 | 没有保险方案业务表或 archive Node | `match` |

## 14. 副作用、幂等、并发、失败与恢复

| 蓝图规则 | 代码位置或证据 | 实际实现 | 恢复或对账 | 结果 |
| --- | --- | --- | --- | --- |
| M1、M2 只读，其它 v13 Skill 无领域副作用 | `_main_skill_bindings()`、`_objective_skill_bindings()`、`_subjective_skill_bindings()` | M1/M2=`READ`，其余=`NONE` | M2 读取 API；双快照只由 TaskRepository 保存 | `match` |
| 每个任务的临时外部数据只取得一次 | M2、O3 handlers + snapshot fingerprint | M2 是根 DAG 单次 HTTP Node；O3 后续 Run 必须按 ID/fingerprint REUSE | 任务恢复读取原 Step/Run 输出，不重新请求 M2 | `match` |
| 已有保费只算未来 12 个月真实负担 | `rules.py:annualize_existing_policy()`、`existing_future_premium_lines()` | 排除缴清和完成趸缴，按 `[as_of, as_of+12个月)` 计算剩余期数 | 确定性重算 | `match` |
| G06 公式 | `rules.py:calculate_premium()` | 已有未来年度保费 + 新增年度保费；容忍上限 `maximum_amount × 1.10` | Evaluator 读取正式结果 | `match` |
| 产品和责任引用安全 | `rules.py:assemble_plan()`、G10 引用规则 | 未知、歧义、越界或重复引用强类型失败；可说明问题留 warning | 新 Run 修改方案 | `match` |
| Handler 异常不自动重放 | 公共 Runtime + Capability completion/Probe | Service 参数修正发生在 Handler 前；执行后只读 Probe 对账 | 用户修复原因后新任务或按真实等待继续 | `match` |
| 失败链保持强类型 | `rules.py:domain_failure()`、Evaluator issues、公共 `WorkflowFailure` | Handler 使用领域码；公共 Confirmation/Convergence 分支保持公共顶层码并在详情映射领域含义 | child/Run/Service 传播同一根因 | `match` |
| warning、等待和 hard failure 分开 | Models、Evaluators、Interaction | 低风险缺失、一般 G10 不确定性进入假设/warning；人工决定进入 Interaction；硬边界才 FAILED | 按各自路径继续 | `match` |
| 旧任务不兼容 | 注册项版本和 Service v9 | Catalog 只含三个 v13 定义，不读 v12 payload，不保留旧 M2 AI Schema | 旧未完成任务作废 | `match` |

- [x] SideEffectLevel 与蓝图一致；
- [x] Task/Interaction/Run 使用现有 revision、CAS 和 lease；
- [x] Handler 开始后的异常不会作为模型参数错误自动重复执行；
- [x] WorkflowFailure 使用公共传播链；
- [x] warning、Interaction、取消和 hard failure 没有混为一类。

## 15. AI 新增与待确认事项落实情况

| ID | 开发者结论 | 代码位置 | 实际落实 | 结果 |
| --- | --- | --- | --- | --- |
| `ASM-SVC-001` | `resolved` | Service/Capability/Task 常量 | 当前 Service/Capability=`9`，TargetPolicy=`7`，Task/Skill=`13`；v12 只保留历史文档 | `match` |
| `ASM-SVC-002` | `resolved` | v13 注册、配置和 M2 | 已发布新的 TaskDefinition 版本并接入 HTTP API；不提供 v12 兼容层 | `match` |
| `ASM-M-001` | `accepted` | `insurance/models.py` | 初版 `CustomerPrimaryType` 和 `CustomerTrait` 已实现 | `match` |
| `ASM-M-002` | `accepted` | `rules.py:critical_field_rules()` | 固定高风险、条件高风险和低风险规则集中定义 | `match` |
| `ASM-M-003` | `accepted` | `_customer_context_review_policy()` | 最多 3 个 Candidate | `match` |
| `ASM-M-004` | `accepted` | `models.py`、`workflow.py` | 语义保持；实际 Python 名称已回写第 18 节和本表 | `resolved` |
| `ASM-O-001` | `accepted` | 产品联合 Model | 概念名拆成 `GenerateProductOffersDraft` / `ReuseProductOffersDraft` 两个封闭分支 | `resolved` |
| `ASM-O-002` | 延期到产品 API 版本 | O3 当前实现 | v13 的存量保单 API 已接入；产品 catalog/quote API 合同仍待后续提供，当前不预造其边界 | `match` |
| `ASM-O-003` | `accepted` | O3 handler + Workflow feedback | 后续 Run 复用上一正式产品快照，不重新生成 | `match` |
| `ASM-S-001` | `accepted` | 主观 Model/Skill | 实际 Python 名称保持字段语义，映射已写入蓝图和本表 | `resolved` |
| `ASM-S-002` | `accepted` | `_subjective_workflow_policy()` | 最多 5 个完整 Run | `match` |
| `ASM-S-003` | `accepted` | G10 Draft、规则和 S4 validation | 只有强类型证据可证明的严重冲突才硬阻塞 | `match` |

## 16. 偏差清单

偏差状态只使用 `resolved`、`approved_exception` 和 `blocking`。

| DEV-ID | 偏差 | 影响范围 | 原因 | 状态 | 处理方式 | 开发者确认 | 证据 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `DEV-001` | 根输入比初稿多可选 `customer_context_answer` | M5 Input 续接 | 现有 Runtime 会把 Input patch 合回根 input_model | `resolved` | 字段只供受控 Continuation；start Schema 不暴露；蓝图已同步 | 开发者“全部按推荐方案处理” | `PlanRecommendationTaskInputV13`、蓝图 6.2 |
| `DEV-002` | Confirmation 拒绝原因不能重复写入 TaskRepository | M4 审计 | 公共 Confirmation 只消费 `approved` | `resolved` | 拒绝原因保存在完整 `ServiceCapabilityAttempt`；TaskRepository 保留快照、Interaction 和决定 | 开发者“全部按推荐方案处理” | Service answer Model、蓝图 M4 |
| `DEV-003` | Confirmation/Convergence 的顶层失败码是公共码 | 失败合同 | 公共 Runtime 对通用分支统一归约 | `resolved` | 保持公共顶层 `reason_code`，领域码进入 Handler failure、Evaluator issues 或清楚说明 | 开发者“全部按推荐方案处理” | `domain_failure()`、三份蓝图错误章节 |
| `DEV-004` | 若干概念类名与最终 Python 名不同 | 实现映射 | 使用封闭判别联合和现有 `workflow_feedback` 更符合 Runtime | `resolved` | 蓝图第 18 节改为实际名称；不改变字段和责任边界 | 对应 ASM 均已接受 | `GenerateProductOffersDraft`、`ReuseProductOffersDraft`、主观 feedback |
| `DEV-005` | 主 Workflow 没有配置 `result_step_id/result_model` | 主结果投影 | 现有 Runtime 要求该配置只用于 Workflow Convergence | `resolved` | M9 保持固定终点；Service `_task_output()` 读取并用 `FinalInsurancePlanDeliverable` 校验；蓝图已同步 | 开发者“全部按推荐方案处理” | `build_plan_recommendation_task_definition()`、`_task_output()` |
| `DEV-006` | 公共超时默认值经过延期、落实和回调 | Service/Runtime 超时 | 开发者重新开启超时专项后，最终把 Capability 默认值定回 300 秒 | `resolved` | 公共默认值最终为 180/120/300 秒；Executor 仍正确解释显式 `None`；保险方案保持显式 300 秒 | 开发者本次明确确认并要求修改 | `SERVICE_DESIGN.md` 5.2、`workflows/models.py`、`services/models.py`、`services/execution.py`、`plan_service.py` |
| `DEV-007` | M4 Rule Evaluator 初稿没有写出必须可解析的 Human escalation | M4 启动期 Catalog 和异常升级 | 平台要求所有非 Human 主 Evaluator 显式绑定 Human `escalation_evaluator` | `resolved` | 代码已绑定 `_LOADED_CONTEXT_HUMAN` 和完整 Prompt builder；蓝图/核对表已同步；正常 Rule→Confirmation 路径不变 | 平台强制约束，不改变已批准业务流程 | `_single_confirmation_policy()`、`_loaded_context_review_prompt()`、主 TaskRegistration |
| `DEV-008` | M2 需要正式档案成员 ID，但仍要与 M1 并行 | M1/M2 拓扑和档案版本一致性 | 若改为依赖 M1 会拉长关键路径；若另查数据库可能读取不同版本 | `resolved` | M1、M2 都读取根任务同一份冻结 `TaskMemoryContext`；M2 只投影成员 ID，不写档案 | v13 蓝图已明确，开发者批准并授权实现 | `_frozen_customer_profile()`、`_build_load_existing_policies_handler()`、主蓝图 M2 |

`blocking` 和 `approved_exception` 均为零。真实生产存量保单 API 后续可能增加的认证或字段、产品与
报价 API、报价有效期、更细进度和运行验证，都是已经明确延期的工作，不是本次代码遗漏的蓝图 Step。

## 17. 静态核对证据与最终结论

v13 存量保单 API 断代实现只执行以下静态检查：

- 本次涉及的 13 个 Python 文件通过 `py_compile`；
- 本次涉及的 Python 文件通过完整 Ruff check，并执行 Ruff format；
- 三份 `TaskRegistration` 在不调用模型和外部 API 的情况下成功装配，版本均为 `13`；
- DeerFlow 接入层使用当前 `config.yaml` 成功读取 URL 和 `30.0` 秒 HTTP 总超时；
- Service/Capability 常量静态核对为 `9/9`，显式 Capability 时限仍为 `300` 秒；
- 最终 `git diff --check` 结果记录在本次工作进度文档中。

明确没有执行 pytest、测试收集、真实 Workflow、LLM、数据库、网络、Mock HTTP 联调或业务验收；
没有新增或修改测试代码。本表只按代码定义、静态装配和配置投影进行了逐项核对。

- [x] `blocking` 偏差为零；
- [x] 原超时 `approved_exception` 已在后续专项中解决；
- [x] 代码没有静默改变已批准业务设计；
- [x] 已把实际 Runtime 适配和代码名称同步回文档；
- [x] 三份工作流蓝图状态可以更新为 `IMPLEMENTED`。

最终说明：保险方案推荐 v13 的设计—代码静态核对完成。M2 已通过现有 `config.yaml` 体系接入
存量保单 HTTP API，并按批准设计保存来源/规范化双快照；没有兼容 v12 未完成任务。以后真实
存量保单接口如果保持当前必要字段合同，可以只调整配置和 Adapter；如果改变业务合同，应发布
新的 TaskDefinition/蓝图版本。产品/报价 API、LLM 技术重试仍是独立议题。Request Receipt 与
Invocation 租约已经由 Service Runtime 独立专项完成配置拆分和定期续租；它们不是本蓝图的
业务 Node，也不改变本表中的 v13 业务映射。
