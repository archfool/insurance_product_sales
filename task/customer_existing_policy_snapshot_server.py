"""客户存量保单查询 Mock API。

为什么需要这个服务：
    保险方案推荐需要先读取客户当前已经持有的保单，才能分析已有保障、已有保费
    和后续可能存在的保障缺口。本文件提供一个完全独立的 Mock 数据源，方便本地
    联调和演示；它不连接数据库，也不依赖项目中的“保险方案推荐”代码。

提供什么服务：
    提供一个同步的 HTTP POST 接口，根据客户 ID 返回该客户及其家庭成员的存量
    保单快照。快照中的保单字段参考保险方案推荐的 load-existing-policy-snapshot
    节点，包含保单身份、险种、投保人与被保人、保额、保费、缴费计划、保障期限、
    受益人和理赔记录等信息。

接口地址：
    POST http://127.0.0.1:8080/customer-existing-policy-snapshot

请求格式：
    Content-Type: application/json
    请求体只能包含两个入参 customer_id 和 as_of，二者都不能为空；as_of 使用
    YYYY-MM-DD 格式，例如：
    {"customer_id": "00001", "as_of": "2026-08-28"}

    as_of 是本次查询的保单计算基准日，服务会在响应中原样返回该日期。

成功响应格式（HTTP 200）：
    {
        "customer_id": "00001",
        "customer_name": "赵平安",
        "family_members": [...],
        "existing_policy_snapshot": {
            "snapshot_id": "...",
            "revision": 1,
            "customer_id": "00001",
            "as_of": "2026-08-28",
            "policies": [
                {
                    "policy_id": "...",
                    "policy_number": "...",
                    "product_name": "...",
                    "policy_category": "critical_illness",
                    "insurer": "中国平安",
                    "policyholder_member_id": "M001",
                    "insured_member_id": "M001",
                    "status": "active",
                    "is_effective": true,
                    "sum_assured": 500000,
                    "first_premium": 12000,
                    "installment_premium": 12000,
                    "annual_premium": 12000,
                    "payment_frequency": "annual",
                    "payment_completed": false,
                    "effective_date": "2024-06-01",
                    "coverage_end_date": null,
                    "payment_end_date": "2043-06-01",
                    "next_due_date": "2027-06-01",
                    "coverage_term": "终身",
                    "beneficiary": "法定继承人",
                    "allows_top_up": false,
                    "claim_status": "无理赔记录",
                    "accumulated_claim_count": 0,
                    "accumulated_claim_amount": 0
                }
            ]
        }
    }

错误响应格式：
    请求体不是 JSON、缺少 customer_id/as_of 或包含其它入参时返回 HTTP 400，例如：
    {"error": "请求体只能包含 customer_id 和 as_of"}
    客户不存在时返回 HTTP 404，例如：
    {"error": "客户不存在", "customer_id": "00002"}

启动：python task/customer_existing_policy_snapshot_server.py
"""

import json
from datetime import date

import tornado.ioloop
import tornado.web


# Mock 数据直接放在本文件中，保持服务可以单独启动，不依赖仓库中的其它模块。
MOCK_CUSTOMERS = {
    "00001": {
        "customer_id": "00001",
        "customer_name": "赵平安",
        "family_members": [
            {
                "member_id": "M001",
                "name": "赵平安",
                "relationship": "self",
                "age": 35,
                "occupation": "企业中层管理",
            },
            {
                "member_id": "M002",
                "name": "李慧",
                "relationship": "spouse",
                "age": 32,
                "occupation": "教师",
            },
            {
                "member_id": "M003",
                "name": "赵小宝",
                "relationship": "child",
                "age": 5,
                "occupation": None,
            },
        ],
        "existing_policy_snapshot": {
            "snapshot_id": "policy-snapshot-00001-v1",
            "revision": 1,
            "customer_id": "00001",
            "as_of": "2026-08-28",
            "policies": [
                {
                    "policy_id": "EP-00001-001",
                    "policy_number": "PA00001001",
                    "product_name": "平安福（2021）重疾险",
                    "policy_category": "critical_illness",
                    "insurer": "中国平安",
                    "policyholder_member_id": "M001",
                    "insured_member_id": "M001",
                    "policyholder_insured_relationship": "本人",
                    "status": "active",
                    "is_effective": True,
                    "sum_assured": 500000,
                    "first_premium": 12000,
                    "installment_premium": 12000,
                    "annual_premium": 12000,
                    "payment_frequency": "annual",
                    "payment_completed": False,
                    "policy_year": 3,
                    "application_date": "2024-05-15",
                    "effective_date": "2024-06-01",
                    "coverage_end_date": None,
                    "payment_end_date": "2043-06-01",
                    "next_due_date": "2027-06-01",
                    "coverage_term": "终身",
                    "beneficiary": "法定继承人",
                    "allows_top_up": False,
                    "claim_status": "无理赔记录",
                    "accumulated_claim_count": 0,
                    "accumulated_claim_amount": 0,
                },
                {
                    "policy_id": "EP-00001-002",
                    "policy_number": "PA00001002",
                    "product_name": "平安e生保长期医疗险",
                    "policy_category": "medical",
                    "insurer": "中国平安",
                    "policyholder_member_id": "M001",
                    "insured_member_id": "M001",
                    "policyholder_insured_relationship": "本人",
                    "status": "active",
                    "is_effective": True,
                    "sum_assured": 4000000,
                    "first_premium": 199,
                    "installment_premium": 199,
                    "annual_premium": 199,
                    "payment_frequency": "annual",
                    "payment_completed": False,
                    "policy_year": 2,
                    "application_date": "2025-06-01",
                    "effective_date": "2025-06-15",
                    "coverage_end_date": "2027-06-14",
                    "payment_end_date": None,
                    "next_due_date": "2027-06-15",
                    "coverage_term": "20年保证续保",
                    "beneficiary": "赵平安本人",
                    "allows_top_up": False,
                    "claim_status": "无理赔记录",
                    "accumulated_claim_count": 0,
                    "accumulated_claim_amount": 0,
                },
                {
                    "policy_id": "EP-00001-003",
                    "policy_number": "PA00001003",
                    "product_name": "平安福（2021）重疾险",
                    "policy_category": "critical_illness",
                    "insurer": "中国平安",
                    "policyholder_member_id": "M001",
                    "insured_member_id": "M002",
                    "policyholder_insured_relationship": "配偶",
                    "status": "active",
                    "is_effective": True,
                    "sum_assured": 300000,
                    "first_premium": 9800,
                    "installment_premium": 9800,
                    "annual_premium": 9800,
                    "payment_frequency": "annual",
                    "payment_completed": False,
                    "policy_year": 4,
                    "application_date": "2023-08-15",
                    "effective_date": "2023-09-01",
                    "coverage_end_date": None,
                    "payment_end_date": "2042-09-01",
                    "next_due_date": "2026-09-01",
                    "coverage_term": "终身",
                    "beneficiary": "赵平安",
                    "allows_top_up": False,
                    "claim_status": "无理赔记录",
                    "accumulated_claim_count": 0,
                    "accumulated_claim_amount": 0,
                },
                {
                    "policy_id": "EP-00001-004",
                    "policy_number": "PA00001004",
                    "product_name": "平安e生保长期医疗险",
                    "policy_category": "medical",
                    "insurer": "中国平安",
                    "policyholder_member_id": "M001",
                    "insured_member_id": "M002",
                    "policyholder_insured_relationship": "配偶",
                    "status": "active",
                    "is_effective": True,
                    "sum_assured": 3000000,
                    "first_premium": 399,
                    "installment_premium": 399,
                    "annual_premium": 399,
                    "payment_frequency": "annual",
                    "payment_completed": False,
                    "policy_year": 2,
                    "application_date": "2025-02-01",
                    "effective_date": "2025-02-20",
                    "coverage_end_date": "2027-02-19",
                    "payment_end_date": None,
                    "next_due_date": "2027-02-20",
                    "coverage_term": "20年保证续保",
                    "beneficiary": "李慧本人",
                    "allows_top_up": False,
                    "claim_status": "无理赔记录",
                    "accumulated_claim_count": 0,
                    "accumulated_claim_amount": 0,
                },
                {
                    "policy_id": "EP-00001-005",
                    "policy_number": "PA00001005",
                    "product_name": "少儿平安福（2021）",
                    "policy_category": "critical_illness",
                    "insurer": "中国平安",
                    "policyholder_member_id": "M001",
                    "insured_member_id": "M003",
                    "policyholder_insured_relationship": "子女",
                    "status": "active",
                    "is_effective": True,
                    "sum_assured": 500000,
                    "first_premium": 6500,
                    "installment_premium": 6500,
                    "annual_premium": 6500,
                    "payment_frequency": "annual",
                    "payment_completed": False,
                    "policy_year": 4,
                    "application_date": "2022-10-20",
                    "effective_date": "2022-11-10",
                    "coverage_end_date": None,
                    "payment_end_date": "2041-11-10",
                    "next_due_date": "2026-11-10",
                    "coverage_term": "终身",
                    "beneficiary": "赵平安（法定监护人）",
                    "allows_top_up": False,
                    "claim_status": "无理赔记录",
                    "accumulated_claim_count": 0,
                    "accumulated_claim_amount": 0,
                },
                {
                    "policy_id": "EP-00001-006",
                    "policy_number": "PA00001006",
                    "product_name": "少儿医疗险",
                    "policy_category": "medical",
                    "insurer": "中国平安",
                    "policyholder_member_id": "M001",
                    "insured_member_id": "M003",
                    "policyholder_insured_relationship": "子女",
                    "status": "active",
                    "is_effective": True,
                    "sum_assured": 1000000,
                    "first_premium": 888,
                    "installment_premium": 888,
                    "annual_premium": 888,
                    "payment_frequency": "annual",
                    "payment_completed": False,
                    "policy_year": 2,
                    "application_date": "2025-09-01",
                    "effective_date": "2025-09-15",
                    "coverage_end_date": "2026-09-14",
                    "payment_end_date": None,
                    "next_due_date": "2026-09-15",
                    "coverage_term": "一年期",
                    "beneficiary": "赵小宝本人",
                    "allows_top_up": False,
                    "claim_status": "无理赔记录",
                    "accumulated_claim_count": 0,
                    "accumulated_claim_amount": 0,
                },
            ],
        },
    }
}


class CustomerExistingPolicySnapshotHandler(tornado.web.RequestHandler):
    """查询客户在指定 as_of 基准日的存量保单快照。"""

    def _reply(self, body, status=200):
        self.set_status(status)
        self.set_header("Content-Type", "application/json; charset=utf-8")
        self.finish(json.dumps(body, ensure_ascii=False))

    def post(self):
        try:
            request = json.loads(self.request.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._reply({"error": "请求体必须是 JSON"}, 400)
            return

        if not isinstance(request, dict) or set(request) != {"customer_id", "as_of"}:
            self._reply({"error": "请求体只能包含 customer_id 和 as_of"}, 400)
            return

        customer_id = request["customer_id"]
        if not isinstance(customer_id, str) or not customer_id:
            self._reply({"error": "customer_id 不能为空"}, 400)
            return

        as_of = request["as_of"]
        if not isinstance(as_of, str) or not as_of:
            self._reply({"error": "as_of 不能为空"}, 400)
            return
        try:
            date.fromisoformat(as_of)
        except ValueError:
            self._reply({"error": "as_of 必须使用 YYYY-MM-DD 格式"}, 400)
            return

        customer = MOCK_CUSTOMERS.get(customer_id)
        if customer is None:
            self._reply({"error": "客户不存在", "customer_id": customer_id}, 404)
            return

        # 每次请求复制快照外壳，避免修改全局 Mock 数据，并确保 as_of 与请求一致。
        response = {
            **customer,
            "existing_policy_snapshot": {
                **customer["existing_policy_snapshot"],
                "as_of": as_of,
            },
        }
        self._reply(response)


def main():
    # 只注册一个 POST 路由；RequestHandler 使用同步的 def post 方法处理请求。
    application = tornado.web.Application(
        [
            (
                r"/customer-existing-policy-snapshot",
                CustomerExistingPolicySnapshotHandler,
            )
        ]
    )
    application.listen(8080, address="127.0.0.1")
    print("客户存量保单 Mock API 已启动：http://127.0.0.1:8080")
    tornado.ioloop.IOLoop.current().start()


if __name__ == "__main__":
    main()
