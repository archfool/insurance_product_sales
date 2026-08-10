"""将业务包拥有的全部 ORM Row 注册到自有 ``Base`` 元数据。

Alembic 自动生成和运行时引导会导入本模块，以确保主体记忆、带 Supervisor/Run 血缘的
工作流任务、任务焦点和带 iteration 身份的外部副作用表均已挂载到 ``Base.metadata``。
此处只做导入注册，不应放入查询、DDL 或业务逻辑。
"""

from business_platform.subject_memory.repository import (
    SubjectMemoryCandidateRow,
    SubjectMemoryRevisionRow,
    SubjectMemoryRow,
)
from business_platform.workflows.persistence import (
    WorkflowTaskEventRow,
    WorkflowTaskFocusRow,
    WorkflowTaskRow,
)
from business_platform.workflows.effects import WorkflowExternalEffectRow

__all__ = [
    "SubjectMemoryCandidateRow",
    "SubjectMemoryRevisionRow",
    "SubjectMemoryRow",
    "WorkflowTaskEventRow",
    "WorkflowTaskFocusRow",
    "WorkflowTaskRow",
    "WorkflowExternalEffectRow",
]
