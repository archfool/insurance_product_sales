---
name: insurance-customer-onboarding
description: 当用户要新建、开户注册、登记或补录一位保险客户或家庭的首份档案，或在开始保障检视前提供初始客户资料时使用。指导收集明确事实、避免重复建档，并调用保险客户档案 Tool 创建可继续更新的档案。
---

# 保险客户建档

创建一份由当前认证用户拥有的 `CustomerProfile`。只记录用户明确确认的事实；不要把推断、计算结果或未知信息伪装成客户事实。

## 工作流

1. 先取得稳定的 `customer_id` 和 `household_name`。若任一缺失，询问用户；不要自行编造客户 ID。
2. 当已有 `customer_id` 时，先调用 `insurance_get_customer_profile`。若已存在，告知用户并改用 `insurance_update_customer_profile`（必须使用读取到的 `version`）；不要重复创建。
3. 当查询确认档案不存在时，构造 `CustomerProfile` 并调用 `insurance_create_customer_profile`。最小合法资料为：

   ```json
   {
     "customer_id": "客户稳定标识",
     "household_name": "家庭或客户名称"
   }
   ```

4. 仅把用户明确提供的成员、财务和保单资料加入档案。省略未知字段；不要用 `0`、`[]` 或 `null` 代替“尚未确认”。只有用户明确确认“没有负债”或“没有保单”时，才分别传入空的 `liabilities` 或 `policies`。
5. 不要传入 `field_evidence`，也不要把模型推断、保障缺口、报价或推荐写入初始档案。推断事实应走后续的候选确认流程。
6. 创建成功后，向用户确认 `customer_id`、家庭名称和返回的 `version`（首个版本为 `1`）。如需开始保障检视，再调用 `insurance_coverage_review(action="start", customer_id=...)`。

## 重复与冲突

如果创建返回“已存在”或发生并发创建冲突，再读取该 `customer_id`。存在时继续使用已有档案及其版本；不要用新资料覆盖它。所有者由运行时决定，永远不要尝试传入或猜测其他用户的 owner ID。
