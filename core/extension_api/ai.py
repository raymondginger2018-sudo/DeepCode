"""Minimal AI prompt surface (Burp ``Ai`` / ``Prompt`` model).

Extensions get one narrow, provider-agnostic contract — roles + content in,
text out — and the host wires the actual model behind a ``PromptExecutor``.
Access is capability-gated: the facade only hands out ``AiService`` when the
extension declared ``EnhancedCapability.AI_FEATURES`` and the host is
entitled to it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable


class PromptError(RuntimeError):
    """AI prompting is disabled or the executor failed."""


class PromptRole(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


@dataclass(frozen=True, slots=True)
class Message:
    role: PromptRole
    content: str

    def to_dict(self) -> dict[str, str]:
        return {"role": self.role.value, "content": self.content}

    @classmethod
    def system_message(cls, content: str) -> Message:
        return cls(PromptRole.SYSTEM, content)

    @classmethod
    def user_message(cls, content: str) -> Message:
        return cls(PromptRole.USER, content)

    @classmethod
    def assistant_message(cls, content: str) -> Message:
        return cls(PromptRole.ASSISTANT, content)


@dataclass(frozen=True, slots=True)
class PromptOptions:
    temperature: float | None = None

    def __post_init__(self) -> None:
        if self.temperature is not None and not 0 <= self.temperature <= 2:
            raise ValueError("temperature must be between 0 and 2")


@dataclass(frozen=True, slots=True)
class PromptResponse:
    content: str


@runtime_checkable
class PromptExecutor(Protocol):
    def __call__(
        self, messages: tuple[Message, ...], options: PromptOptions | None
    ) -> PromptResponse: ...


class Prompt:
    """Accept Burp-style overloads: (str...) / (Messages...) / (options, ...)."""

    def __init__(self, executor: Callable[..., Any], *, enabled: bool = True) -> None:
        self._executor = executor
        self._enabled = enabled

    def execute(
        self, *args: Any, options: PromptOptions | None = None
    ) -> PromptResponse:
        if not self._enabled:
            raise PromptError("AI features are not enabled on this host")
        if not args:
            raise ValueError("prompt requires at least one message")
        if isinstance(args[0], PromptOptions):
            if options is not None:
                raise ValueError("PromptOptions passed twice")
            options = args[0]
            args = args[1:]
        if not args:
            raise ValueError("prompt requires at least one message")
        messages: list[Message] = []
        for item in args:
            if isinstance(item, Message):
                messages.append(item)
            elif isinstance(item, str):
                messages.append(Message(PromptRole.USER, item))
            else:
                raise TypeError(
                    f"prompt messages must be str or Message, got {type(item).__name__}"
                )
        try:
            response = self._executor(tuple(messages), options)
        except PromptError:
            raise
        except Exception as exc:
            raise PromptError(
                f"prompt execution failed: {type(exc).__name__}: {exc}"
            ) from exc
        if isinstance(response, PromptResponse):
            return response
        return PromptResponse(str(response))


class AiService:
    """Host-owned AI entry point; ``enabled=False`` is an explicit off switch."""

    def __init__(
        self,
        executor: Callable[..., Any] | None = None,
        *,
        enabled: bool = True,
    ) -> None:
        self._executor = executor
        self._enabled = enabled and executor is not None

    def is_enabled(self) -> bool:
        return self._enabled

    @property
    def prompt(self) -> Prompt:
        def _run(messages: tuple[Message, ...], options: PromptOptions | None) -> Any:
            assert self._executor is not None
            return self._executor(messages, options)

        return Prompt(_run, enabled=self._enabled)


__all__ = [
    "AiService",
    "Message",
    "Prompt",
    "PromptError",
    "PromptExecutor",
    "PromptOptions",
    "PromptResponse",
    "PromptRole",
]
