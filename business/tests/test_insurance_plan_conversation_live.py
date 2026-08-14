"""从 ``backend/debug.py`` 入口复现保险方案多轮对话的真实模型测试。

本文件不是使用假模型拼接 Tool Call 的单元测试。它与 ``backend/debug.py`` 一样：

1. 读取仓库根目录的真实 ``config.yaml``；
2. 初始化 MCP 和已安装的 Gateway extensions；
3. 使用 ``make_lead_agent``、``Runtime`` 和 ``InMemorySaver``；
4. 把每一轮用户原话作为 ``HumanMessage`` 交给同一个 thread。

测试会调用真实模型并产生费用，所以默认跳过。请从 ``backend/`` 目录显式运行；命令直接
使用与手工运行 ``debug.py`` 相同的 ``.venv/bin/python``：

    RUN_INSURANCE_PLAN_CONVERSATION_LIVE=1 \
      PYTHONPATH=. .venv/bin/python -m pytest \
      ../business/tests/test_insurance_plan_conversation_live.py -vv -s

逐轮消息会另外保存到仓库根目录的
``.deer-flow/live-tests/insurance-plan-conversation-<thread_id>.json``。这个目录已被
``.gitignore`` 排除，里面只保存本次测试使用的合成客户资料。运行日志与手工调试入口
一样，追加写入 ``backend/debug.log``。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from dotenv import load_dotenv

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKEND_ROOT = _REPO_ROOT / "backend"
_ROOT_CONFIG = _REPO_ROOT / "config.yaml"
_DEBUG_LOG = _BACKEND_ROOT / "debug.log"

_skip_reason: str | None = None
if os.environ.get("CI"):
    _skip_reason = "真实保险方案对话测试不在 CI 中运行"
elif os.environ.get("RUN_INSURANCE_PLAN_CONVERSATION_LIVE") != "1":
    _skip_reason = "设置 RUN_INSURANCE_PLAN_CONVERSATION_LIVE=1 后才会调用真实模型"
elif not _ROOT_CONFIG.exists():
    _skip_reason = "仓库根目录没有 config.yaml，无法使用与 debug.py 相同的模型配置"

if _skip_reason is not None:
    pytest.skip(_skip_reason, allow_module_level=True)


def _setup_debug_file_logging() -> None:
    """复用 ``backend/debug.py`` 的日志入口，并固定写入 ``backend/debug.log``。

    ``debug._setup_logging`` 按调用时的工作目录解析 ``debug.log``。测试虽然要求从
    ``backend/`` 启动，但这里仍在安装 ``FileHandler`` 的短暂过程里主动切到
    ``_BACKEND_ROOT``，避免开发者从其它目录调用测试时把日志写到错误位置。
    ``FileHandler`` 创建后已经保存绝对路径，恢复原工作目录不会改变后续日志目标。

    如果不复用这段初始化，模型、ServiceAgent 和 Workflow 的异常只可能显示在 pytest
    控制台，或者被其它日志配置过滤掉；发生多轮路由错误时，就无法从
    ``backend/debug.log`` 找到第一处异常栈。
    """

    import debug as backend_debug

    loaded_debug_path = Path(backend_debug.__file__).resolve()
    expected_debug_path = _BACKEND_ROOT / "debug.py"
    if loaded_debug_path != expected_debug_path:
        raise RuntimeError(
            "测试导入的不是仓库 backend/debug.py："
            f"expected={expected_debug_path}, actual={loaded_debug_path}"
        )

    previous_cwd = Path.cwd()
    try:
        os.chdir(_BACKEND_ROOT)
        backend_debug._setup_logging()
    finally:
        os.chdir(previous_cwd)


def _message_text(message: object) -> str:
    """把 LangChain 消息内容转换成便于断言和保存的纯文本。"""

    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)


def _message_payload(message: object) -> dict[str, Any]:
    """保存一条消息的可读审计投影，不依赖具体消息子类。"""

    tool_calls = getattr(message, "tool_calls", None)
    return {
        "id": getattr(message, "id", None),
        "type": getattr(message, "type", type(message).__name__),
        "name": getattr(message, "name", None),
        "content": _message_text(message),
        "tool_calls": tool_calls if isinstance(tool_calls, list) else [],
    }


def _last_ai_text(messages: list[object]) -> str:
    """返回本轮最后一条非空 AI 消息，等价于 debug.py 展示给用户的回答。"""

    for message in reversed(messages):
        if getattr(message, "type", None) != "ai":
            continue
        text = _message_text(message).strip()
        if text:
            return text
    raise AssertionError("本轮没有产生可展示的 AIMessage")


class _ConversationTranscript:
    """边运行边保存逐轮记录，确保异常发生时也能看到此前完整证据。"""

    def __init__(self, *, thread_id: str, owner_id: str) -> None:
        output_dir = _REPO_ROOT / ".deer-flow" / "live-tests"
        output_dir.mkdir(parents=True, exist_ok=True)
        self.path = output_dir / f"insurance-plan-conversation-{thread_id}.json"
        self.payload: dict[str, Any] = {
            "thread_id": thread_id,
            "owner_id": owner_id,
            "model_name": "deepseek-v4-flash",
            "python_executable": sys.executable,
            "debug_log": str(_DEBUG_LOG),
            "status": "running",
            "turns": [],
        }
        self._message_count = 0
        self.flush()

    def record_turn(
        self,
        *,
        label: str,
        user_message: str,
        result: dict[str, Any],
    ) -> str:
        """只记录本轮新增消息，并返回最终展示给用户的文本。"""

        messages = list(result.get("messages") or [])
        if len(messages) < self._message_count:
            raise AssertionError("Lead Agent 消息历史长度意外回退")
        new_messages = messages[self._message_count :]
        self._message_count = len(messages)
        assistant_text = _last_ai_text(new_messages)
        tool_names = [
            str(tool_call.get("name") or "")
            for message in new_messages
            for tool_call in (getattr(message, "tool_calls", None) or [])
            if isinstance(tool_call, dict)
        ]
        self.payload["turns"].append(
            {
                "label": label,
                "user": user_message,
                "assistant": assistant_text,
                "tool_names": tool_names,
                "messages": [_message_payload(message) for message in new_messages],
            }
        )
        self.flush()
        return assistant_text

    def finish(self, *, status: str, error: str | None = None) -> None:
        self.payload["status"] = status
        self.payload["error"] = error
        self.flush()

    def flush(self) -> None:
        self.path.write_text(
            json.dumps(self.payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )


@pytest.mark.asyncio
async def test_debug_entry_multiturn_reaches_coverage_allocation_review() -> None:
    """按指定对话顺序运行，直到返回阶段 3 的保额分配 Review。"""

    # 日志必须先于 DeerFlow 配置和 Agent 模块导入完成安装，这与 ``debug.main`` 的顺序
    # 一致。这样导入期警告、模型调用和 Tool 异常都会进入同一个 ``backend/debug.log``。
    _setup_debug_file_logging()
    load_dotenv()

    # 与 debug.py 保持相同的延迟导入顺序：先加载配置，再初始化 MCP、Gateway extension
    # 和 Lead Agent。测试使用唯一 thread/owner，避免与开发者正在运行的会话混在一起；
    # extension 仍采用 session_factory=None，因此业务 Repository 全部是本进程内存实现。
    from deerflow.config import get_app_config
    from deerflow.config.app_config import apply_logging_level

    app_config = get_app_config()
    app_config.memory.enabled = False
    apply_logging_level(app_config.log_level)

    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.runtime import Runtime

    from app.gateway.extensions import initialize_embedded_extensions
    from deerflow.agents import make_lead_agent
    from deerflow.mcp import initialize_mcp_tools

    thread_id = f"live-insurance-plan-{uuid.uuid4().hex}"
    owner_id = f"live-insurance-plan-owner-{uuid.uuid4().hex}"
    transcript = _ConversationTranscript(thread_id=thread_id, owner_id=owner_id)
    extensions_runtime = None

    try:
        try:
            await initialize_mcp_tools()
        except Exception as exc:  # noqa: BLE001 - 与 debug.py 一样允许无关 MCP 启动失败
            transcript.payload["mcp_initialization_warning"] = (
                f"{type(exc).__name__}: {exc}"
            )
            transcript.flush()

        extensions_runtime = await initialize_embedded_extensions()
        config: dict[str, Any] = {
            "configurable": {
                "thread_id": thread_id,
                "thinking_enabled": True,
                "is_plan_mode": True,
                "model_name": "deepseek-v4-flash",
            },
            # 一个用户轮次可能包含 Lead Tool、ServiceAgent 和 WorkflowAgent 三层模型调用；
            # 提高图递归上限只防止宿主提前截断，不改变各层自身的模型轮数预算。
            "recursion_limit": 120,
        }
        runtime = Runtime(context={"thread_id": thread_id, "user_id": owner_id})
        config["configurable"]["__pregel_runtime"] = runtime

        agent = make_lead_agent(config)
        agent.checkpointer = InMemorySaver()

        turns = (
            (
                "start_tutorial_10086",
                "启动一个代码为10086的教学任务。",
            ),
            (
                "provide_tutorial_requirements",
                "主题：人工智能。要求：字数为100-200字。",
            ),
            (
                "create_customer_profile_00003",
                "帮我写入一个客户id为00003的客户的客户档案，客户姓名为孙平安，档案的内容由你自由发挥填写（其中coverage_needs字段必须填上值，不得为空），各个属性字段，都填写得详细些。",
            ),
            (
                "start_insurance_plan_00003",
                "对id为00003的客户进行保险方案推荐。",
            ),
            (
                "revise_profile_draft",
                "请在刚才保险方案推荐展示的客户档案草稿中，把 household_name 修改为“孙平安幸福家庭”，把 marital_status 修改为“已婚”；其它字段保持不变。请重新展示修改后的档案供我审核，不要调用独立客户档案更新服务。",
            ),
            (
                "accept_revised_profile_draft",
                "我接受客户ID 00003刚才修改后的客户档案草稿，请继续保险方案推荐。这里的接受只针对保险方案的客户档案Review，不是教学任务。",
            ),
            (
                "provide_premium_budget",
                "客户ID 00003的年度保费预算为3万元至10万元，这个区间不包含已有保单的年度保费。请继续保险方案推荐。",
            ),
        )

        responses: dict[str, str] = {}
        for label, user_message in turns:
            print(f"\n[用户轮次：{label}]\n{user_message}")
            # 单轮最长十分钟，既覆盖真实模型慢响应，也避免 Provider 或 Tool 永久挂起。
            async with asyncio.timeout(600):
                result = await agent.ainvoke(
                    {"messages": [HumanMessage(content=user_message)]},
                    config=config,
                )
            assistant_text = transcript.record_turn(
                label=label,
                user_message=user_message,
                result=result,
            )
            responses[label] = assistant_text
            print(f"\n[Agent：{label}]\n{assistant_text}")

        all_turns = transcript.payload["turns"]
        all_tool_names = [
            tool_name for turn in all_turns for tool_name in turn.get("tool_names", [])
        ]
        assert "tutorial_guidance_task" in all_tool_names, (
            "前两轮没有调用 tutorial_guidance_task"
        )
        assert "insurance_customer_profile_service" in all_tool_names, (
            "第三轮没有进入客户档案垂直服务"
        )
        assert "insurance_plan_service" in all_tool_names, (
            "保险方案轮次没有进入 insurance_plan_service"
        )

        # 等待类 ServiceResponse 必须用 Command(goto=END) 结束 Lead 当前轮次。这里直接
        # 锁定“每一条用户消息最多调用一次 insurance_plan_service”，防止曾经出现的
        # 一次正确 respond 后又用同一句话 start 新 Workflow。
        for turn in all_turns:
            plan_call_count = turn.get("tool_names", []).count("insurance_plan_service")
            assert plan_call_count <= 1, (
                f"轮次 {turn['label']} 重复调用 insurance_plan_service {plan_call_count} 次"
            )

        combined_responses = "\n".join(responses.values())
        forbidden_errors = (
            "max_model_rounds",
            "respond requires an existing workflow run",
            "service model exceeded",
        )
        for marker in forbidden_errors:
            assert marker not in combined_responses, f"对话中出现已知错误：{marker}"

        final_response = responses["provide_premium_budget"]
        # 这里验证的是业务结果已到达“平衡档保额分配审核”，不是校验
        # Lead Agent 的固定文案。模型可能输出“已经生成了平衡档保额分配表”，
        # 也可能添加 Markdown 强调或改变语序。如果继续要求一段完全连续的句子，
        # Workflow 明明已进入 Review 也会被误报为失败。
        final_response_plain = final_response.replace("**", "").replace("`", "")
        allocation_review_markers = (
            "生成",
            "审核",
            "review",
        )
        assert (
            "平衡档" in final_response_plain
            and "保额分配表" in final_response_plain
            and any(
                marker in final_response_plain.lower()
                for marker in allocation_review_markers
            )
        ), (
            "输入预算后没有返回平衡档保额分配Review；请查看逐轮 transcript"
        )
        transcript.finish(status="passed")
        print(f"\n[测试记录]\n{transcript.path}")
    except BaseException as exc:
        transcript.finish(status="failed", error=f"{type(exc).__name__}: {exc}")
        print(f"\n[失败记录]\n{transcript.path}")
        raise
    finally:
        if extensions_runtime is not None:
            await extensions_runtime.aclose()
