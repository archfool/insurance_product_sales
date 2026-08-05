"""业务领域包与可选宿主框架之间的适配层。

:mod:`business_platform.verticals.insurance`、:mod:`business_platform.workflows`
和 :mod:`business_platform.subject_memory` 中的领域核心不得导入任何特定宿主应用。
本包只存放将领域能力接入 Gateway、CLI 或其他运行框架所需的适配代码；不使用
这些集成时，调用方可以完全不导入本包。
"""
