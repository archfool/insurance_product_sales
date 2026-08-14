# 垂直服务等待内容去重与 Continuation 恢复修复进度

## 1. 文档用途

本文记录两个通用业务 Adapter 问题的修复目标、设计决定、实施步骤、当前进度和接手方法：

1. 等待用户回答时，`ToolMessage.content` 同时在 `message` 与 `display.text` 放入几乎相同的
   长正文，导致客户档案草稿被重复发送给 Lead Agent；
2. `_reply_to_continuation()` 把等待结果之后出现的任意 `ToolMessage` 都视为业务上下文污染，
   因而把 DeerFlow 为读取外置长结果而正常执行的 `read_file` 误判成 Continuation 损坏。

这份文档面向第一次接触该模块的开发者。即使当前工作突然中断，接手者也应当能够只根据本文
和文中列出的文件继续完成剩余工作。

## 2. 修改边界

本次只修改 `business/` 中 DeerFlow 与垂直服务之间的通用 Adapter，以及对应的业务开发规范。

主要代码文件：

- `business/src/business_platform/integrations/deerflow/service_tools.py`

同步文档：

- `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`
- 本进度与交接文档

明确不修改：

- 客户档案、保险方案、教学指导等具体垂直服务；
- Workflow Node、Skill、Handler 和领域 Repository；
- DeerFlow、LangChain、LangGraph；
- 数据库表结构和历史数据；
- 任何测试文件。

用户要求本轮不要运行测试，因此完成代码后只做只读的差异和修改范围复核，不执行单元测试、
集成测试、真实模型测试或测试形式的脚本。

## 3. 已确认的故障现场

客户档案服务生成的单份待审核草稿约 6,000 字符。通用 Adapter 生成
`ToolMessage.content` 时又把它同时放入：

- `message`：约 6,014 字符；
- `display.text`：约 6,089 字符。

最终序列化 JSON 达到 13,936 字符，超过 DeerFlow 当前 12,000 字符的 Tool 输出外置阈值。
DeerFlow 正常把完整结果写到 `.tool-results`，然后 Lead Agent 使用 `read_file` 读取并展示。

下一轮用户回复“接受”时，业务 Adapter 已经找到了合法的
`VerticalServiceToolArtifact` 和原 `ServiceInteractionContinuation`，但旧逻辑发现等待结果
之后还存在一条成功的 `read_file ToolMessage`，于是返回：

```text
reason_code = tool_executed_after_waiting_result
```

`read_file` 没有修改业务状态，也没有业务 Artifact；真正的问题是通用 Adapter 的分类条件过宽。

## 4. 最终设计

### 4.1 等待结果正文只保留一份

`ToolMessage.content` 中三个字段各自只承担一种职责：

- `message`：简短、确定性的状态摘要，不承载客户档案、方案表或完整问题；
- `display.text`：本轮需要 Lead Agent 完整展示给用户的唯一正文；
- `instruction`：只说明 Lead Agent 应如何处理结果，不复制业务正文。

等待结果的目标外形：

```json
{
  "status": "interaction_required",
  "result_kind": "interaction_required",
  "awaiting_user": true,
  "replayed": false,
  "message": "当前服务操作正在等待用户确认。",
  "display": {
    "text": "请审核下面这份完整客户档案草稿……"
  },
  "instruction": "请完整展示 display.text，然后结束本轮并等待用户回答；不要再次调用本服务。"
}
```

完整 `ServiceResponse` 和 Repository 审计数据不压缩；这里只压缩发给 Lead Model 的内容投影。
普通完成和错误响应没有长正文重复，继续使用自身的简短 `response.message`。

为了避免再次依靠截断隐藏重复，摘要应根据 Interaction / Continuation 类型确定性生成，而不是
截取 `response.message` 的前若干字符。

### 4.2 只有可信业务 Artifact 才能改变 Continuation

仍然只检查“上一条用户消息之后、当前用户消息之前”的紧邻窗口，不跨多个用户轮次搜索旧 ID。

窗口内的 `ToolMessage` 分成三类：

1. **当前服务的可信业务消息**：`artifact` 能通过 `VerticalServiceToolArtifact` 校验，且
   `producer`、`service_id` 和当前 Tool 身份一致。它参与 Continuation 合并和覆盖判断；
2. **声称属于当前业务 Tool、但 Artifact 损坏的消息**：失败关闭，不能当作普通消息忽略；
3. **普通宿主 Tool 消息**：例如 `read_file`，不带业务 Artifact，也不冒充当前服务结果。
   它不参与业务 Continuation 判断，只保留在可选诊断信息中。

实现不能建立 `read_file` 名称白名单。判断依据必须是可信业务 Artifact，而不是宿主 Tool 名；
否则以后出现 `present_files` 或其它只读 Tool 时还会重复同类故障。

同一当前服务在窗口中存在多条业务结果时：

- 相同 `receipt_id + response_fingerprint` 视为同一稳定结果的等价重放；
- 最新可信结果仍带唯一 Continuation 时，恢复该 Continuation；
- 最新可信结果没有 Continuation 时，旧等待已经被后续业务结果覆盖，不能恢复旧 ID；
- 存在多个不等价、无法确定先后有效性的待答身份时，返回
  `INVALID_OR_AMBIGUOUS`；
- 当前服务业务消息的 Artifact 无效时，返回 `invalid_controlled_tool_artifact`。

Adapter 找到 Continuation 只表示找到可信定位线索。进入业务 Runtime 后仍必须从 Repository
复核 owner、scope、service、invocation、Interaction 的 `PENDING` 状态和一次性消费情况。

## 5. 实施步骤和状态

| 步骤 | 内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 建立本文，冻结问题、边界和详细设计 | 已完成 | 2026-08-13 已创建 |
| 2 | 修改等待结果的模型可见投影，去掉 `message` / `display.text` 长正文重复 | 已完成 | 已增加服务级/Workflow 级确定性短摘要；完整正文只进入 `display.text`，并记录投影后的字符数 |
| 3 | 重构 `_reply_to_continuation()` 的可信业务 Artifact 分类 | 已完成 | 普通 Tool 不参与业务控制；当前服务损坏 Artifact、多个待答身份和后续业务结果覆盖均有明确分流 |
| 4 | 同步长期 Tool 调用可靠性规范 | 已完成 | 开发规范升级到 1.5；旧交接文档中的过宽规则已替换 |
| 5 | 只读复核差异、修改范围和文档状态，不运行测试 | 已完成 | 已核对目标符号、Interaction 类型、文档规则和差异空白符 |

## 6. 接手者操作顺序

如果工作在完成前中断，请按下面顺序继续：

1. 阅读本文件第 3、4 节，不要重新把问题归因于客户档案 ServiceAgent；
2. 检查 `service_tools.py` 中 `vertical_service_tool_result()`：有 `display.text` 时，确认
   `message` 已是确定性短摘要；
3. 检查 `_reply_to_continuation()`：确认它不再因为任意后续 `ToolMessage` 返回
   `tool_executed_after_waiting_result`；
4. 确认当前服务 ToolMessage 的损坏 Artifact 仍然失败关闭，不能为了放过 `read_file` 而把
   所有 Artifact 校验都取消；
5. 同步 `TOOL_CALL_RELIABILITY_GUIDE.md`，删除“等待结果后出现任何 ToolMessage 都无效”
   这类过宽规则；
6. 更新本文步骤状态；
7. 遵守用户本轮要求，不运行测试。

## 7. 风险和注意事项

- 去重不能替代外置支持。合法业务正文将来仍可能超过阈值，因此两项修改必须同时完成；
- `ToolMessage.artifact` 才是下一轮定位线索，`content` 中的展示文字不能成为执行授权；
- 普通 Tool 不影响 Continuation，不等于所有后续业务 Tool 都可以忽略；
- 不能把用户的“接受”跨多个历史用户轮次匹配到更早 Interaction；
- 不要把完整客户档案复制进 Artifact。Artifact 保持为身份、指纹、Continuation 和错误摘要；
- 不要为了修复本问题修改 DeerFlow 的外置阈值或禁用 `read_file`。

## 8. 当前交接结论

第 2 步已经完成：

- 新增 `_service_waiting_summary()`，按服务级 Input、Selection、Confirmation 生成短摘要；
- 新增 `_workflow_waiting_summary()`，按 Workflow Input、Selection、Confirmation、Review
  生成短摘要，混合类型使用通用说明；
- `vertical_service_tool_result()` 在存在 `display.text` 时不再复制完整
  `response.message`；
- `instruction` 明确要求 Lead Agent 只展示 `display.text`，不能与 `message` 拼接；
- 新增 `vertical_service_waiting_content_projected` DEBUG 事件，记录摘要、正文和最终内容的
  字符数，不额外复制正文。

第 3 步已经完成：

- 新增 `_claims_vertical_service_artifact()`，只根据协议 `producer` / `artifact_version`
  识别业务 Artifact，不维护 `read_file` 白名单；
- 新增 `_ordinary_tool_diagnostic()`，普通 Tool 只留下名称、Call ID 和状态，不参与业务
  Continuation 身份计算；
- 当前 Tool 的 Artifact 缺失、损坏或指向其它服务时仍返回
  `invalid_controlled_tool_artifact`；
- 相同 `receipt_id + response_fingerprint` 的重放会合并；
- 多个不等价当前服务待答身份返回 `multiple_continuation_identities`；
- 后续可信当前服务结果已经没有 Continuation 时返回
  `continuation_superseded_by_later_service_result`，不会降级成新请求；
- 同一窗口还存在其它垂直服务待答项时返回
  `multiple_pending_service_continuations`；
- 恢复成功且忽略过普通 Tool 时，记录 `vertical_service_continuation_restored` DEBUG 事件；
- Runtime 后续的 Repository `PENDING` 复核保持不变。

第 4 步已经完成：

- `TOOL_CALL_RELIABILITY_GUIDE.md` 升级为 1.5；
- 新增“长正文只有一个权威位置”的规则，明确 `message`、`display.text` 和
  `instruction` 的职责；
- 新增 Continuation 的 Artifact 分类、普通 Tool 排除、等价重放、失败关闭和 Repository
  二次复核规则；
- 新增 Continuation 分类日志、常见反模式、开发前检查项和代码评审项；
- 修正 `INSURANCE_PLAN_LIVE_TEST_BUG_ANALYSIS_AND_FIX_HANDOFF.md` 中“出现任何其它
  `ToolMessage` 就放弃”的旧表述，改为只在可信业务消息冲突时失败关闭。

第 5 步已经完成：

- 已确认 `ServiceInteractionKind` 当前只有 Input、Selection、Confirmation，
  `_service_waiting_summary()` 覆盖完整；
- 已确认活动代码中不存在旧的 `tool_executed_after_waiting_result` 分支；本文保留该字符串只为
  记录真实故障现场，不代表现行逻辑；
- 已确认新的忽略原因、覆盖原因和等待内容体积日志均位于通用
  `integrations/deerflow/service_tools.py`；
- 已对本次涉及的代码和文档执行只读 `git diff --check`，没有发现空白符错误；
- 没有修改具体垂直服务、数据库、测试文件、DeerFlow、LangChain 或 LangGraph；
- 按用户要求，没有运行任何测试、服务、模型调用或 Python 执行式校验。

## 9. 完成交接

本次两个目标均已完成，没有剩余编码步骤：

1. 等待用户回答时，模型可见内容不再把完整客户档案同时复制进 `message` 和
   `display.text`；
2. 下一轮 Continuation 只由可信垂直服务 Artifact 控制，`read_file` 等普通 Tool 不再使
   合法等待上下文失效。

后续如果安排动态验证，应重点观察两条结构化日志：

- `vertical_service_waiting_content_projected`：比较短摘要、正文和完整 content 的字符数；
- `vertical_service_continuation_restored`：确认普通 Tool 被标记为
  `non_business_tool_message_ignored`，同时恢复的 Continuation 仍由 Repository 复核。
