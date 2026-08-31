# `<服务或任务名称>` 资料索引

> 使用说明：只有确实存在需求文档、参考资料、会议纪要或外部合同时，才复制本模板并创建
> `source_materials/SOURCE_INDEX.md`。没有书面资料时不要创建空索引。

| 项目 | 内容 |
| --- | --- |
| 索引版本 | `<例如：1>` |
| 最近更新 | `<YYYY-MM-DD>` |
| 适用服务 | `<service_id>` |
| 当前需求基线说明 | `<资料与开发者当前确认怎样共同形成当前需求>` |

## 1. 使用规则

- `originals/` 保存原件；`normalized/` 保存 OCR、文本提取、表格转换等派生内容；
- 派生资料必须引用原件的 `source_id`，不能冒充原件；
- 不希望提交到 Git 的路径直接写入适用的 `.gitignore`；
- 本索引不使用 public、internal、restricted、local_only 等资料分类；
- API Key、密码、Session 和 Authorization Header 禁止放入资料区；
- 工作流蓝图引用稳定 `source_id`，不要只引用可能变化的文件名。

## 2. 资料清单

| source_id | 标题 | 路径或链接 | 类型 | 版本/日期 | 权威级别 | 状态 | 适用范围 | 完整性 | 校验值（可空） | 备注 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `SRC-001` | `<资料名称>` | `originals/<文件名>` | `requirement` | `<v1 / YYYY-MM-DD>` | `authoritative` | `active` | `<服务/Workflow/Node>` | `full` | `<SHA-256，可空>` | `<冲突、缺页、使用限制等>` |

字段说明：

- `source_id`：稳定资料 ID，例如 `SRC-001`；
- `类型`：例如 `requirement`、`policy`、`meeting`、`example`、`api_contract`；
- `权威级别`：`authoritative`、`supporting` 或 `example_only`；
- `状态`：`active`、`superseded` 或 `draft`；
- `适用范围`：整个服务、某个 Workflow 或某些 Node；
- `完整性`：`full`、`excerpt`、`transcript` 或 `ocr`；
- `备注`：记录资料冲突、缺页、OCR 风险和使用限制，不记录资料权限分类。

## 3. 派生资料对应关系

| 派生资料 | 来源 source_id | 处理方式 | 处理日期 | 已知风险 |
| --- | --- | --- | --- | --- |
| `normalized/<文件名>.md` | `SRC-001` | `<PDF 文本提取/OCR/表格转换等>` | `<YYYY-MM-DD>` | `<页码偏移、识别错误等>` |

## 4. 冲突和缺失

| ID | 涉及资料 | 问题 | 对当前需求的影响 | 当前处理 | 是否阻塞 |
| --- | --- | --- | --- | --- | --- |
| `SRC-Q-001` | `SRC-001, SRC-002` | `<冲突或缺失>` | `<受影响 Requirement/Workflow>` | `<待开发者确认/已由 DEC 解决>` | `<是/否>` |

## 5. 读取记录

| source_id | 读取状态 | 实际读取范围 | 读取日期 | 备注 |
| --- | --- | --- | --- | --- |
| `SRC-001` | `<完整/节选/无法读取>` | `<全部/p.1-p.20/section=...>` | `<YYYY-MM-DD>` | `<格式或 OCR 风险>` |

## 6. 版本变更记录

| 索引版本 | 日期 | 变化 | 受影响的 Requirement 或蓝图 | 开发者确认 |
| --- | --- | --- | --- | --- |
| `1` | `<YYYY-MM-DD>` | `<首次建立>` | `<REQ/BP ID>` | `<确认情况>` |
