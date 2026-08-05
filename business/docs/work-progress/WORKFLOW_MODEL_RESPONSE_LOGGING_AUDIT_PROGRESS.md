# Workflow 模型响应日志字段核查进度与工作交接

## 一、工作目的

本次工作核查
`business/src/business_platform/workflows/agent.py` 中
`WorkflowAgent._log_model_response()` 是否已经记录以下诊断字段：

1. `step.id` 和 `step.skill`。
2. 本次调用所使用的 `bound_model.kwargs["tools"][*]["function"]["name"]`。
3. `response.content_blocks[*]["type"]`。
4. 当 content block 的 `type` 为 `text` 时，对应的 `text`。
5. 当 content block 的 `type` 为 `tool_call` 时，对应的 `name` 和
   `args["reason"]`。

只有当前实现缺少上述字段时，才对 `agent.py` 做最小增量修改。若字段已经存在，则不
重复改写现有实现，以免覆盖工作区中尚未提交的其它改动。

## 二、用户约束

- 本文档必须详细记录工作目的、要做什么、已经做了什么、还要做什么。
- 当前工作必须拆分成步骤；每完成一个步骤就更新本文档，确保任务中断后可以直接交接。
- 不新增或修改测试代码。
- 不运行测试。
- 不增加代码前后版本兼容逻辑。
- 如果需要修改代码，新增或修改的关键逻辑必须带详细中文注释；注释提及类、方法、
  属性等代码实体时，保留其英文名称。
- 对用户未指定的代码设计选择，不擅自决策；先向用户确认，再实施。

## 三、当前工作区保护说明

开始核查时，`agent.py` 和原进度文档目录已经存在大量暂存或未暂存改动。这些
改动不是本次核查创建的，必须原样保留。本次工作目前只新增本文档，不整理、不回退、
不暂存，也不覆盖已有改动。

当前 `agent.py` 已经包含一套有限长度的模型响应日志摘要机制：

- `_LOG_TEXT_PREFIX_LIMIT` 将文本值限制为 320 个字符的前缀，并同时记录原始长度与
  是否截断。
- `_LOG_COLLECTION_LIMIT` 将 content blocks 和绑定 Tool 名称限制为前 12 项，并记录
  被省略的数量。
- `_response_content_blocks_log_summary()` 捕获访问
  `AIMessage.content_blocks` 时的异常，避免诊断日志反过来中断 Workflow。

上述限制属于开始本任务前已经存在的实现。本次用户要求没有明确要求删除限制或改成
无界打印，因此当前核查只判断指定字段是否进入日志，不擅自改变日志的安全与体积边界。

## 四、实施步骤与状态

### 步骤 1：只读盘点目标实现和工作区

状态：**已完成**

要做：

- 查找 `business` 目录内是否存在更细粒度的 `AGENTS.md`。
- 读取 `WorkflowAgent._log_model_response()`、其调用点和相关日志摘要辅助函数。
- 检查目标文件和进度文档目录的工作区状态，防止覆盖已有改动。

已经做：

- 已确认 `business` 目录内没有额外的 `AGENTS.md`，本次遵循仓库根目录
  `AGENTS.md`。
- 已定位 `WorkflowAgent._log_model_response()` 及
  `_content_log_summary()`、
  `_response_content_blocks_log_summary()` 和
  `_bound_tool_function_names_log_summary()`。
- 已确认 `agent.py` 处于已有改动状态；本次不能把现有差异当作可清理内容。
- 已确认没有读取、修改或运行任何测试代码。

还要做：

- 从步骤 2 继续，逐项建立用户要求与实际日志字段之间的映射。

### 步骤 2：逐项核对指定日志字段

状态：**已完成**

要做：

- 核对 `step.id` 和 `step.skill` 的日志键和值。
- 核对绑定 Tool schema 的 `function.name` 是否从本次 `bound_model.kwargs` 读取。
- 核对 `content_blocks` 的 `type`、text block 的 `text`，以及 tool-call block 的
  `name` 和 `args.reason`。
- 记录有限长度摘要对字段值呈现方式的影响。

已经做：

- 已确认 `_log_model_response()` 的 `model` 参数在调用点接收局部变量
  `bound_model`。
- 已确认主日志格式包含 `step_id`、`step_skill`、
  `bound_tool_function_names` 和 `content_blocks`。
- `step_id` 的实参是 `step.id`，`step_skill` 的实参是 `step.skill`。
- `bound_tool_function_names` 的实参是
  `_bound_tool_function_names_log_summary(model)`；由于传入的 `model` 就是调用点的
  `bound_model`，该辅助函数读取的是
  `bound_model.kwargs["tools"][*]["function"]["name"]`。摘要同时记录 Tool 总数、
  前 12 个名称和省略数量。
- `content_blocks` 的实参是
  `_response_content_blocks_log_summary(response)`。该辅助函数直接读取
  `response.content_blocks`，随后由 `_content_log_summary()` 逐块记录 `type`。
- 对 `type == "text"` 的 block，日志在 `text` 键下记录原始 `text` 的类型、长度、
  前 320 个字符及是否截断。
- 对 `type == "tool_call"` 的 block，日志记录 `name`，并从 `args` 读取 `reason`；
  `reason` 同样记录类型、长度、前 320 个字符及是否截断。现有实现还兼容
  `type == "function_call"` 和 `arguments`，但本次没有增加、修改或依赖这些兼容分支。
- 已确认指定字段全部进入同一条 `WorkflowAgent LLM response` 的 `INFO` 日志。

还要做：

- 无。

### 步骤 3：判断是否需要修改代码

状态：**已完成**

要做：

- 如果任何指定字段缺失，对 `agent.py` 做最小增量修改并补充详细中文注释。
- 如果字段均已存在，明确记录“不修改代码”的结论，避免重复实现。
- 若出现用户未指定的实现选择，停止代码修改并先请求用户确认。

已经做：

- 已完成指定字段与当前实现的逐项映射，正在判断是否存在缺口。
- 已确认用户指定的所有字段都已记录，不存在需要补充的日志字段。
- 决定不修改 `agent.py`：重复添加日志会产生同义输出，也可能干扰当前工作区已有改动。
- 没有修改既有的文本截断、集合数量上限、访问异常摘要或
  `function_call`/`arguments` 分支；这些都不是本次为前后版本兼容而新增的代码。
- 没有遇到必须通过代码设计选择才能补齐字段的缺口，因此无需在本次工作中暂停等待
  额外方案确认。

还要做：

- 无。

### 步骤 4：静态复核与最终交接

状态：**已完成**

要做：

- 仅通过源码阅读和差异检查确认本次文件范围。
- 明确记录是否修改了 `agent.py`、是否修改了测试，以及是否运行了测试。
- 更新本文档中的最终结论、剩余工作和接手方式。

已经做：

- 已进入最终静态复核。
- 已重新检索主日志格式、绑定 Tool 名称摘要调用、`content_blocks` 摘要调用，以及
  `text`/`tool_call` 的分支条件，字段映射与步骤 2 的记录一致。
- 已确认 `agent.py` 在本次任务开始和结束时都保持原有的 `AM` 工作区状态；本次没有
  编辑该文件，也没有整理、回退或暂存其中的既有改动。
- 本次实际新增的文件只有本文档。
- 没有新增、修改或读取测试代码，也没有运行任何测试命令、测试框架、类型检查、
  Linter、格式化器或运行时模型调用。

还要做：

- 无。

## 五、当前交接说明

本次四个步骤已全部完成，没有剩余的代码或文档工作。

最终结论是：当前工作区中的 `WorkflowAgent._log_model_response()` 已经打印用户指定
的所有字段，所以本次没有修改 `agent.py`。日志中的 `text` 和 `args.reason` 采用
有限前缀摘要，绑定 Tool 名称与 content blocks 采用有限集合摘要；摘要仍保留字段名、
值前缀、原始长度和省略数量。

如果后续明确要求记录完整原始 `text`、完整原始 `args.reason`，或不设上限地记录所有
Tool/content blocks，这将改变现有的日志体积与敏感数据边界，属于新的实现方案。接手者
必须先取得用户确认，再修改 `_LOG_TEXT_PREFIX_LIMIT`、`_LOG_COLLECTION_LIMIT` 或相关
摘要函数；不得把这种新要求解释为本次仍未完成。
