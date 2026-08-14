"""垂直领域接入 DeerFlow 时共用的运行时装配组件。

该模块解决三个与具体业务无关的问题：

* ``build_workflow_persistence`` 根据 Gateway 是否提供 ``session_factory`` 成组创建
  Workflow、Vertical Service 与 Subject Memory 的内存或 SQL Repository；
* ``ServiceHandle`` 管理一个由 Gateway 生命周期显式安装、读取和清理的类型化服务；
* ``create_deerflow_workflow_model`` 把可移植 Workflow 核心连接到 DeerFlow 模型配置。

如果每个垂直领域分别实现这些逻辑，某个领域很容易把 SQL 任务仓储与内存焦点仓储
混装，或者在 Gateway 启动前悄悄创建临时服务。使用本模块后，垂直 runtime 只负责
选择记忆模块、Workflow 注册项和具体领域服务；领域核心仍不会反向导入 DeerFlow。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Generic, TypeVar

from langchain_core.language_models.chat_models import BaseChatModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from deerflow.models.factory import create_chat_model

from business_platform.subject_memory import (
    InMemorySubjectMemoryRepository,
    MemoryWritePolicy,
    SqlSubjectMemoryRepository,
    SubjectMemoryRepository,
)
from business_platform.services import (
    InMemoryServiceRepository,
    ServiceAgentDefinition,
    ServiceRepository,
    SqlServiceRepository,
)
from business_platform.workflows import (
    ExternalEffectLedger,
    InMemoryExternalEffectLedger,
    InMemoryTaskFocusRepository,
    InMemoryTaskRepository,
    SqlExternalEffectLedger,
    SqlTaskFocusRepository,
    SqlTaskRepository,
    TaskFocusRepository,
    TaskRepository,
)
from business_platform.workflows.models import WorkflowAgentDefinition

ServiceT = TypeVar("ServiceT")


@dataclass(frozen=True, slots=True)
class WorkflowPersistenceBundle:
    """一次垂直服务启动使用的完整 Repository 组合。

    五个 Repository 必须来自同一种运行模式。SQL 模式让任务、任务焦点、服务实例、
    服务焦点、外部副作用和主体记忆共同跨进程恢复；内存模式则让它们共同受限于当前
    进程。若调用方分别创建这些对象，可能出现 Workflow 已持久化但服务能力关联或焦点
    在重启后丢失的不一致部署。
    """

    task_repository: TaskRepository
    task_focus_repository: TaskFocusRepository
    effect_ledger: ExternalEffectLedger
    memory_repository: SubjectMemoryRepository
    service_repository: ServiceRepository


def build_workflow_persistence(
    session_factory: async_sessionmaker[AsyncSession] | None,
    *,
    memory_write_policy: MemoryWritePolicy,
) -> WorkflowPersistenceBundle:
    """根据 DeerFlow Gateway 的存储模式创建一致的 Repository 组合。"""

    if session_factory is None:
        return WorkflowPersistenceBundle(
            task_repository=InMemoryTaskRepository(),
            task_focus_repository=InMemoryTaskFocusRepository(),
            effect_ledger=InMemoryExternalEffectLedger(),
            memory_repository=InMemorySubjectMemoryRepository(
                write_policy=memory_write_policy
            ),
            service_repository=InMemoryServiceRepository(),
        )
    return WorkflowPersistenceBundle(
        task_repository=SqlTaskRepository(session_factory),
        task_focus_repository=SqlTaskFocusRepository(session_factory),
        effect_ledger=SqlExternalEffectLedger(session_factory),
        memory_repository=SqlSubjectMemoryRepository(
            session_factory,
            write_policy=memory_write_policy,
        ),
        service_repository=SqlServiceRepository(session_factory),
    )


class ServiceHandle(Generic[ServiceT]):
    """由宿主生命周期控制的类型化进程服务句柄。

    ``install``、``get`` 和 ``reset`` 由同一把锁保护，避免热重载、测试清理和并发启动
    观察到半更新引用。``get`` 不会在服务缺失时隐式构造内存实现，因为生产请求若在
    Gateway startup 前到达，显式失败比静默连接临时 Repository 更安全。每个垂直领域
    应创建独立 ``ServiceHandle`` 实例，而不是使用字符串键的全局服务字典。
    """

    def __init__(self, service_name: str) -> None:
        if not service_name.strip():
            raise ValueError("service_name must not be empty")
        self._service_name = service_name
        self._value: ServiceT | None = None
        self._lock = threading.Lock()

    def install(self, service: ServiceT) -> ServiceT:
        """原子替换当前服务，并返回已安装的同一实例。"""

        with self._lock:
            self._value = service
            return service

    def get(self) -> ServiceT:
        """返回已安装服务；生命周期尚未初始化时明确失败。"""

        with self._lock:
            service = self._value
        if service is None:
            raise RuntimeError(
                f"{self._service_name} is unavailable before runtime initialization"
            )
        return service

    def reset(self) -> None:
        """解除服务引用；Repository 或数据库引擎仍由宿主负责关闭。"""

        with self._lock:
            self._value = None


def create_deerflow_workflow_model(
    agent: WorkflowAgentDefinition,
) -> BaseChatModel:
    """从 DeerFlow 配置为一个 ``WorkflowAgentDefinition`` 创建 Chat Model。

    每张 ``TaskDefinition`` 都会调用本函数得到独立的逻辑模型对象；底层 provider
    连接仍可由 DeerFlow 复用。把该适配器放在 integration 层，可以让
    ``business_platform.workflows`` 只依赖 LangChain 抽象，并继续被 CLI、测试替身或
    其它 ASGI 宿主复用。
    """

    return create_chat_model(
        name=agent.model_name,
        thinking_enabled=False,
        attach_tracing=True,
    )


def create_deerflow_service_model(
    agent: ServiceAgentDefinition,
) -> BaseChatModel:
    """从 DeerFlow 配置为一个 ``ServiceAgentDefinition`` 创建独立 Chat Model。

    ServiceAgent 与 WorkflowAgent 可以继承同一个宿主默认模型，但两者会分别创建逻辑
    模型并绑定完全不同的 Tool scope。不能复用已经绑定 Workflow Step Tool 的 Runnable，
    否则服务路由模型可能绕过 DAG 直接看到 Node 能力。
    """

    return create_chat_model(
        name=agent.model_name,
        thinking_enabled=False,
        attach_tracing=True,
    )


__all__ = [
    "ServiceHandle",
    "WorkflowPersistenceBundle",
    "build_workflow_persistence",
    "create_deerflow_service_model",
    "create_deerflow_workflow_model",
]
