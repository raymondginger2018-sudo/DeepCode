"""OpenAI 兼容 API 层（E2，additive）。

对标：nanobot 的 ``api/server.py`` 暴露 ``/v1/chat/completions`` + ``/v1/models``，
让任何 OpenAI SDK 客户端能零改造驱动 DeepCode（规格来源
``docs/hkuds-study/05-agent-ecosystem-scan.md`` §2.3 "[P1] OpenAI 兼容 API 面"）。

现状与边界
----------
DeepCode 的 ``app_server`` 目前是 **stdio JSON-RPC 单客户端协议**（``server.py``
的 ``AppServer.serve``），本身没有 HTTP 服务器层。因此本模块：

1. 把"OpenAI 请求体解析 / 响应构造"做成**纯函数**（可单测、可复用）；
2. 提供一个 :class:`OpenAICompatHandler`，内部桥接到 DEEPCODE 现有 provider
   调用（``core.config.make_llm_provider`` → ``LLMProvider.chat``）；
3. 提供 :func:`register_openai_compat` 作为**未来的 HTTP 网关挂载点**（TODO：
   当 app_server 引入 HTTP 宿主时，把 ``/v1/*`` 路由注册到该宿主即可）。

本模块不启动任何服务、不修改现有 JSON-RPC 行为 —— 纯 additive。

支持的请求参数（当前版本）：
- ``model``、``messages``（OpenAI 消息格式，role/content 直通 provider）
- ``max_tokens``、``temperature``（映射到 ``GenerationSettings``/chat 参数）
- ``stream``：仅接受 ``False``；``True`` 返回 400 并提示（流式留 TODO）
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

# ---------------------------------------------------------------------------
# 异常与请求模型
# ---------------------------------------------------------------------------


class OpenAICompatError(Exception):
    """OpenAI 兼容层错误：携带 HTTP 状态码与 OpenAI 风格 error 载荷。"""

    def __init__(self, status: int, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code

    def to_payload(self) -> dict[str, Any]:
        return build_chat_completion_error(self.status, self.message, self.code)


@dataclass
class ChatCompletionRequest:
    """解析后的 OpenAI ``/v1/chat/completions`` 请求（纯数据）。"""

    model: str
    messages: list[dict[str, Any]]
    max_tokens: int | None = None
    temperature: float | None = None
    stream: bool = False
    # 以下字段当前不参与映射，保留以便兼容 OpenAI 客户端默认携带的参数。
    extra: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 纯函数：OpenAI 请求体解析
# ---------------------------------------------------------------------------


def parse_chat_completion_request(body: Any) -> ChatCompletionRequest:
    """把 OpenAI ``/v1/chat/completions`` 请求体解析为 :class:`ChatCompletionRequest`。

    纯函数：不做任何 IO，只做类型收口与校验；非法输入抛
    :class:`OpenAICompatError`（带 HTTP 状态码）。
    """
    if not isinstance(body, dict):
        raise OpenAICompatError(
            400, "request body must be a JSON object", "invalid_request"
        )

    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        raise OpenAICompatError(
            400, "missing required field 'model'", "invalid_request"
        )

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise OpenAICompatError(
            400,
            "missing required field 'messages' (non-empty array)",
            "invalid_request",
        )

    stream = body.get("stream", False)
    if stream not in (False, True):
        raise OpenAICompatError(
            400, "field 'stream' must be a boolean", "invalid_request"
        )
    if stream:
        # 流式（SSE chunk）留作 TODO：实现时需要逐 chunk 构造
        # ``chat.completion.chunk`` 对象并经 HTTP 流式写出。
        raise OpenAICompatError(
            400,
            "stream=true is not implemented yet; pass stream=false (TODO: SSE chunks)",
            "stream_not_supported",
        )

    max_tokens = body.get("max_tokens")
    if max_tokens is not None and (
        not isinstance(max_tokens, int)
        or isinstance(max_tokens, bool)
        or max_tokens <= 0
    ):
        raise OpenAICompatError(
            400, "field 'max_tokens' must be a positive integer", "invalid_request"
        )

    temperature = body.get("temperature")
    if temperature is not None and not isinstance(temperature, (int, float)):
        raise OpenAICompatError(
            400, "field 'temperature' must be a number", "invalid_request"
        )

    return ChatCompletionRequest(
        model=model.strip(),
        messages=[_normalize_message(m) for m in messages],
        max_tokens=max_tokens,
        temperature=temperature,
        stream=False,
        extra={k: v for k, v in body.items() if k not in _KNOWN_FIELDS},
    )


_KNOWN_FIELDS = frozenset(
    {"model", "messages", "max_tokens", "temperature", "stream", "n", "user"}
)


def _normalize_message(message: Any) -> dict[str, Any]:
    """单条 OpenAI 消息规范化：收口为 ``{role, content, ...}`` 字典。"""
    if not isinstance(message, dict):
        raise OpenAICompatError(
            400, "each message must be an object with a 'role'", "invalid_request"
        )
    role = message.get("role")
    if role not in ("system", "user", "assistant", "tool"):
        raise OpenAICompatError(
            400, f"unsupported message role: {role!r}", "invalid_request"
        )
    if "content" not in message:
        raise OpenAICompatError(
            400, f"message with role '{role}' is missing 'content'", "invalid_request"
        )
    # 允许 ``content`` 为字符串或 OpenAI 内容块数组（text/image_url 等）；
    # provider 层（core.providers.base）自会做 ``_sanitize_empty_content`` 等收口。
    return dict(message)


def to_provider_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI 消息 → DEEPCODE provider 消息。

    两者本就同构（role/content 直通），这里做防御性拷贝并补全缺失字段，
    保持纯函数、无副作用。
    """
    result: list[dict[str, Any]] = []
    for message in messages:
        clean = dict(message)
        if clean.get("role") == "assistant" and "content" not in clean:
            clean["content"] = None
        result.append(clean)
    return result


# ---------------------------------------------------------------------------
# 纯函数：OpenAI 响应构造
# ---------------------------------------------------------------------------


def build_models_response(models: list[str]) -> dict[str, Any]:
    """构造 OpenAI ``GET /v1/models`` 响应（``{"object": "list", "data": [...]}``）。"""
    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": model,
                "object": "model",
                "created": now,
                "owned_by": "deepcode",
            }
            for model in models
        ],
    }


def build_chat_completion_response(
    *,
    model: str,
    content: str | None,
    usage: dict[str, int] | None = None,
    finish_reason: str = "stop",
) -> dict[str, Any]:
    """构造 OpenAI ``/v1/chat/completions`` 响应（非流式）。

    纯函数：给定模型、内容与用量即得 OpenAI 格式；``usage`` 取
    ``LLMResponse.usage``（provider 已按 prompt/completion/total 给出）。
    """
    usage = usage or {}
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": int(usage.get("prompt_tokens", 0)),
            "completion_tokens": int(usage.get("completion_tokens", 0)),
            "total_tokens": int(usage.get("total_tokens", 0)),
        },
    }


def build_chat_completion_error(
    status: int,
    message: str,
    code: str | None = None,
) -> dict[str, Any]:
    """构造 OpenAI 错误响应（``{"error": {"message", "type", "param", "code"}}``）。"""
    return {
        "error": {
            "message": message,
            "type": "invalid_request_error" if 400 <= status < 500 else "api_error",
            "param": None,
            "code": code,
        }
    }


# ---------------------------------------------------------------------------
# 处理器：桥接到 DEEPCODE provider
# ---------------------------------------------------------------------------

ProviderFactory = Callable[[str], Any]  # model -> LLMProvider


def _default_provider_factory(model: str) -> Any:
    """默认 provider 工厂：按 ``model`` 用 DEEPCODE 配置实例化 LLMProvider。

    桥接点：``core.config.load_config()`` → ``make_llm_provider``。
    配置缺失/模型不匹配时抛出的 ``ConfigError``/``ValueError`` 会被上层
    转为 OpenAI 400/404 错误。
    """
    from core.config import load_config, make_llm_provider

    config = load_config()
    return make_llm_provider(config, model=model)


class OpenAICompatHandler:
    """OpenAI 兼容路由处理器（additive）。

    用法（未来 HTTP 网关）：

        handler = OpenAICompatHandler()
        # GET  /v1/models           -> handler.handle_models()
        # POST /v1/chat/completions -> await handler.handle_chat_completions(body)

    当前 app_server 无 HTTP 宿主，本类通过 :meth:`route` 暴露纯路由入口，
    便于单测与后续挂载。所有桥接调用均使用 ``asyncio``，同步调用方可用
    :meth:`handle_chat_completions_sync`。
    """

    def __init__(
        self,
        *,
        provider_factory: ProviderFactory | None = None,
        models: list[str] | None = None,
    ) -> None:
        self._provider_factory = provider_factory or _default_provider_factory
        # 显式模型清单优先；为 None 时 /v1/models 用 provider 默认模型兜底。
        self._models = models

    # -- 路由入口 ----------------------------------------------------------

    def route(self, method: str, path: str, body: Any = None) -> Any:
        """同步路由：``(method, path, body) -> OpenAI 格式响应 dict``。

        ``/v1/chat/completions`` 会内部 ``asyncio.run`` 完成一次 provider 调用；
        仅用于无事件循环的同步宿主/单测场景。
        """
        if method.upper() == "GET" and path.rstrip("/") == "/v1/models":
            return self.handle_models()
        if method.upper() == "POST" and path.rstrip("/") == "/v1/chat/completions":
            return self.handle_chat_completions_sync(body)
        raise OpenAICompatError(
            404, f"unknown OpenAI route: {method} {path}", "not_found"
        )

    # -- /v1/models ---------------------------------------------------------

    def handle_models(self) -> dict[str, Any]:
        """``GET /v1/models``：返回可用模型清单。"""
        if self._models is not None:
            return build_models_response(self._models)
        try:
            provider = self._provider_factory("")
        except Exception:
            provider = None
        default_model = (
            getattr(provider, "get_default_model", lambda: "deepseek-chat")()
            if provider is not None
            else "deepseek-chat"
        )
        return build_models_response([default_model])

    # -- /v1/chat/completions ----------------------------------------------

    def handle_chat_completions_sync(self, body: Any) -> dict[str, Any]:
        """同步包装：内部 ``asyncio.run`` 跑一次异步桥接。"""
        return asyncio.run(self.handle_chat_completions(body))

    async def handle_chat_completions(self, body: Any) -> dict[str, Any]:
        """``POST /v1/chat/completions``：解析 → 桥接 provider → OpenAI 响应。"""
        request = parse_chat_completion_request(body)
        try:
            provider = self._provider_factory(request.model)
        except Exception as exc:  # ConfigError / ValueError -> OpenAI 4xx
            raise OpenAICompatError(
                404,
                f"model '{request.model}' is not configured: {exc}",
                "model_not_found",
            ) from exc

        response = await provider.chat(
            messages=to_provider_messages(request.messages),
            model=request.model,
            max_tokens=request.max_tokens or 4096,
            temperature=request.temperature if request.temperature is not None else 0.7,
        )
        if response.finish_reason == "error":
            raise OpenAICompatError(
                502,
                response.content or "upstream provider error",
                "upstream_error",
            )
        return build_chat_completion_response(
            model=request.model,
            content=response.content,
            usage=response.usage,
            finish_reason=response.finish_reason or "stop",
        )


# ---------------------------------------------------------------------------
# 挂载点（未来 HTTP 网关）
# ---------------------------------------------------------------------------


def register_openai_compat(
    app_server: Any, **handler_kwargs: Any
) -> OpenAICompatHandler:
    """注册 OpenAI 兼容层到宿主（additive 挂载点）。

    TODO(流式/HTTP 宿主)：当 app_server 引入 HTTP 服务器（如 aiohttp/uvicorn）
    时，在宿主初始化处调用本函数，并把 ``/v1/models``、
    ``/v1/chat/completions`` 两个路径映射到返回的 handler 上。当前 app_server
    是 stdio JSON-RPC 协议，本函数仅保留接口形状，不改变任何现有行为。
    """
    handler = OpenAICompatHandler(**handler_kwargs)
    # 附加到宿主对象便于未来接入；无 HTTP 层时此处不做任何注册。
    app_server.openai_compat = handler  # type: ignore[attr-defined]
    return handler


__all__ = [
    "ChatCompletionRequest",
    "OpenAICompatError",
    "OpenAICompatHandler",
    "build_chat_completion_error",
    "build_chat_completion_response",
    "build_models_response",
    "parse_chat_completion_request",
    "register_openai_compat",
    "to_provider_messages",
]
