"""源码捕获式动态工具注册（E10 探索项 · AutoAgent 对标，additive）。

对标：AutoAgent ``autoagent/registry.py:48-120`` —— 注册时用
``inspect.getsource`` 抓函数源码 + ``inspect.signature`` 抓参数 + docstring，
存成可序列化的 :class:`FunctionInfo`（"代码即注册"），这是"LLM 生成的工具
函数能被运行时注册并执行"的关键（规格来源 ``docs/hkuds-study/05-agent-ecosystem-scan.md``
§1.2 / §7 AutoAgent "[P2] 源码捕获式动态工具注册"）。

本模块只做**捕获 + 建模 + 物化**三件事，全部 additive、无副作用：

1. :func:`capture_function` —— 把任意（同步/异步）函数捕获为 :class:`FunctionInfo`
   （源码、签名、docstring、返回类型、文件路径）；
2. :class:`SourceToolRegistry` —— 进程内注册表，可序列化、可查询；
3. :meth:`SourceToolRegistry.materialize` —— 把 :class:`FunctionInfo` 物化为
   DEEPCODE 原生 :class:`~core.agent_runtime.tools.base.Tool`，可注册进
   ``ToolRegistry`` 供 agent 调用。

安全边界（重要）：LLM 生成的工具函数 = 任意代码执行。真实落地时必须在
物化/注册前经过 :mod:`core.harness.sandbox`（沙箱校验）与审批流
（:mod:`core.application.approval_service`）——本模块刻意不绕过任何策略，
只提供机制；默认只在显式调用 ``materialize`` 时才把函数包装成可执行 Tool。
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# 注解 → JSON Schema 类型
_ANNOTATION_TYPE_MAP: dict[Any, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}


@dataclass
class FunctionInfo:
    """一个函数捕获结果的静态描述（对标 AutoAgent FunctionInfo）。

    ``func`` 保留可调用对象用于运行时执行；其余字段均可序列化
    （:meth:`to_dict` 会剔除 ``func``）。
    """

    name: str
    func_name: str
    func: Callable[..., Any]
    args: list[str]
    docstring: str | None
    body: str
    return_type: str | None
    file_path: str | None
    source: str = ""
    parameters_schema: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """序列化为可存储/可传输的字典（不含 ``func``）。"""
        return {
            "name": self.name,
            "func_name": self.func_name,
            "args": self.args,
            "docstring": self.docstring,
            "body": self.body,
            "return_type": self.return_type,
            "file_path": self.file_path,
            "source": self.source,
            "parameters_schema": self.parameters_schema,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FunctionInfo":
        """反序列化（``func`` 置空，仅用于展示/审计，不可直接执行）。"""
        return cls(
            name=data["name"],
            func_name=data["func_name"],
            func=None,  # type: ignore[assignment]
            args=list(data.get("args", [])),
            docstring=data.get("docstring"),
            body=data.get("body", ""),
            return_type=data.get("return_type"),
            file_path=data.get("file_path"),
            source=data.get("source", ""),
            parameters_schema=dict(data.get("parameters_schema", {})),
        )


def _resolve_annotation(annotation: Any) -> str | None:
    """把类型注解解析为 JSON Schema 类型名；无法识别时返回 ``None``。"""
    if annotation is inspect.Signature.empty or annotation is None:
        return None
    # 处理 typing.Optional[X] / Union[X, None] → X
    origin = getattr(annotation, "__origin__", None)
    if origin in (list, dict) or (
        origin is not None and getattr(origin, "_name", None) in ("List", "Dict")
    ):
        return _ANNOTATION_TYPE_MAP.get(origin, "string")
    if origin is not None and origin is not type(None):  # Union[...]
        args = getattr(annotation, "__args__", ())
        for arg in args:
            if arg is not type(None):
                return _resolve_annotation(arg)
        return None
    if isinstance(annotation, type):
        return _ANNOTATION_TYPE_MAP.get(annotation)
    # from __future__ import annotations 下注解是字符串
    if isinstance(annotation, str):
        bare = annotation.replace("Optional[", "").replace("]", "").strip()
        return _ANNOTATION_TYPE_MAP.get(
            {
                "str": str,
                "int": int,
                "float": float,
                "bool": bool,
                "list": list,
                "dict": dict,
            }.get(bare, bare)
        )
    return None


def signature_to_json_schema(func: Callable[..., Any]) -> dict[str, Any]:
    """由函数签名构造 JSON Schema（``{"type": "object", "properties": ...}``）。

    参数名 → 类型 + 必填标记 + 默认值；``*args/**kwargs/self`` 自动跳过。
    """
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return {"type": "object", "properties": {}, "required": []}

    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, param in signature.parameters.items():
        if name in ("self", "cls"):
            continue
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        schema: dict[str, Any] = {}
        type_name = _resolve_annotation(param.annotation)
        if type_name is not None:
            schema["type"] = type_name
        else:
            schema["type"] = "string"  # 无注解时按字符串兜底
        if param.default is not inspect.Parameter.empty:
            schema["default"] = param.default
        else:
            required.append(name)
        properties[name] = schema
    return {"type": "object", "properties": properties, "required": required}


def capture_function(
    func: Callable[..., Any], *, name: str | None = None
) -> FunctionInfo:
    """捕获一个函数为 :class:`FunctionInfo`（源码 + 签名 + docstring）。

    对标 AutoAgent ``registry.py`` 的注册装饰器逻辑；纯只读操作，
    不注册、不执行、不产生副作用。
    """
    func_name = getattr(func, "__name__", "anonymous")
    display_name = name or func_name
    try:
        source = inspect.getsource(func)
    except (OSError, TypeError):
        source = ""
    try:
        file_path = str(Path(inspect.getfile(func)).resolve())
    except (OSError, TypeError):
        file_path = None
    signature = inspect.signature(func)
    args = [p.name for p in signature.parameters.values()]
    docstring = inspect.getdoc(func)
    return_type = (
        str(signature.return_annotation)
        if signature.return_annotation is not inspect.Signature.empty
        else None
    )
    # 函数体：去掉装饰器行与 def 定义行（与 AutoAgent 一致）
    body_lines = source.splitlines()
    while body_lines and (
        body_lines[0].strip().startswith("@")
        or body_lines[0].strip().startswith("def ")
    ):
        body_lines = body_lines[1:]
    return FunctionInfo(
        name=display_name,
        func_name=func_name,
        func=func,
        args=args,
        docstring=docstring,
        body="\n".join(body_lines),
        return_type=return_type,
        file_path=file_path,
        source=source,
        parameters_schema=signature_to_json_schema(func),
    )


class SourceToolRegistry:
    """进程内源码工具注册表（additive，不碰现有插件装载路径）。"""

    def __init__(self) -> None:
        self._infos: dict[str, FunctionInfo] = {}

    def register(
        self, func: Callable[..., Any], *, name: str | None = None
    ) -> FunctionInfo:
        """捕获并登记一个函数；重名覆盖。"""
        info = capture_function(func, name=name)
        self._infos[info.name] = info
        return info

    def unregister(self, name: str) -> None:
        self._infos.pop(name, None)

    def get(self, name: str) -> FunctionInfo | None:
        return self._infos.get(name)

    def names(self) -> list[str]:
        return sorted(self._infos)

    def __len__(self) -> int:
        return len(self._infos)

    def materialize(self, name: str) -> Any:
        """把已登记的函数物化为 DEEPCODE 原生 ``Tool``（可注册进 ``ToolRegistry``）。

        惰性导入 ``core.agent_runtime.tools.base``，避免本模块引入 MCP 等
        重依赖；函数为协程时 ``execute`` 直接 await，否则线程池包装同步调用。
        """
        info = self.get(name)
        if info is None or info.func is None:
            raise KeyError(f"source tool not registered (or unserialized): {name}")

        from core.agent_runtime.tools.base import Tool

        func = info.func
        description = info.docstring or f"{info.name} tool (captured from source)"
        parameters = dict(info.parameters_schema)

        class _SourceFunctionTool(Tool):
            @property
            def name(self) -> str:
                return info.name

            @property
            def description(self) -> str:
                return description

            @property
            def parameters(self) -> dict[str, Any]:
                return dict(parameters)

            async def execute(self, **kwargs: Any) -> Any:
                if inspect.iscoroutinefunction(func):
                    return await func(**kwargs)
                # 同步函数在线程池中执行，避免阻塞事件循环
                import asyncio

                return await asyncio.to_thread(func, **kwargs)

        return _SourceFunctionTool()


def register_source_tools(registry: Any, tools: list[Callable[..., Any]]) -> list[str]:
    """批量注册：把一批函数捕获登记进 ``SourceToolRegistry``。

    ``registry`` 为 :class:`SourceToolRegistry` 实例；返回登记名列表。
    （工具的实际可用还需要调用方把 ``materialize`` 结果注册进 agent 的
    ``ToolRegistry`` —— 本函数不越权。）
    """
    names: list[str] = []
    for tool in tools:
        info = registry.register(tool)
        names.append(info.name)
    return names


__all__ = [
    "FunctionInfo",
    "SourceToolRegistry",
    "capture_function",
    "register_source_tools",
    "signature_to_json_schema",
]
