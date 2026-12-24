"""技能两阶段评测（gdpval 式 cold→warm）。

度量技能驱动的 token 节省率 + 完成率；用法与设计见
:mod:`eval.skill_eval.gdpval_runner` 与同目录 ``README.md``。

注意：为避免 ``python -m eval.skill_eval.gdpval_runner`` 时 runpy 的双重
导入告警，本包采用 PEP 562 惰性导出（``__getattr__``），``__init__`` 本身
不 eager 导入子模块。
"""

from typing import Any

__all__ = [
    "FakeRunner",
    "GdpvalReport",
    "ProviderTaskRunner",
    "Task",
    "TaskOutcome",
    "TaskRunner",
    "load_skill_text",
    "load_tasks",
    "render_markdown",
    "run_two_phase",
]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from eval.skill_eval import gdpval_runner

        return getattr(gdpval_runner, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)
