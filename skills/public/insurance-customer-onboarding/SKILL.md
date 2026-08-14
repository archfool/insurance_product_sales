---
name: insurance-customer-onboarding
description: 当用户要新建、开户注册、登记或补录一位保险客户或家庭的首份档案，或在开始保障检视前提供初始客户资料时使用。指导收集明确事实、避免重复建档，并进入统一的保险客户档案服务。
---

# 保险客户建档

创建一份由当前认证用户拥有的 `CustomerProfile`。只记录用户明确确认的事实；不要把推断、计算结果或未知信息伪装成客户事实。

## 工作流

1. 先取得稳定的 `customer_id` 和 `household_name`。若任一缺失，询问用户；不要自行编造客户 ID。
2. 把用户关于建档的完整原话和已经明确收集的事实交给
   `insurance_customer_profile_service`。Lead Agent 只选择服务，不要自行选择 create、read
   或 update，也不要构造 version、Capability ID 或 ServiceInvocation ID。
3. 客户档案服务会先读取已有档案。若同一 `customer_id` 已存在，应告知用户并确认是否更新
   已有完整文档；不要重复创建。确认不存在时，最小合法资料为：

   ```json
   {
     "customer_id": "客户稳定标识",
     "household_name": "家庭或客户名称"
   }
   ```

4. 仅把用户明确提供的成员、财务和保单资料加入档案。省略未知字段；不要用 `0`、`[]` 或 `null` 代替“尚未确认”。只有用户明确确认“没有负债”或“没有保单”时，才分别传入空的 `liabilities` 或 `policies`。
5. 不要传入 `field_evidence`，也不要把模型推断、保障缺口、报价或推荐写入初始档案。推断事实应走后续的候选确认流程。
6. 创建成功后，向用户确认 `customer_id`、家庭名称和返回的 `version`（首个版本为 `1`）。
   如需开始保障检视，再进入相应的保险服务；不要把客户档案服务内部的运行 ID 当作工作流
   task_id 使用。

## 重复与冲突

如果服务返回“已存在”或发生并发创建冲突，让客户档案服务重新读取该 `customer_id`。存在时
继续使用已有完整档案及其版本；不要用新资料覆盖它。所有者由运行时决定，永远不要尝试传入
或猜测其他用户的 owner ID。
