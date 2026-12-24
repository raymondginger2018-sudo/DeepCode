"""Typed JSON-RPC request parameter accessors."""

from __future__ import annotations

from typing import Any

from app_server.errors import InvalidParams


class Params:
    def __init__(self, values: dict[str, Any]) -> None:
        self.values = values

    def only(self, *allowed: str) -> Params:
        unknown = set(self.values) - set(allowed)
        if unknown:
            raise InvalidParams(f"unknown parameter(s): {', '.join(sorted(unknown))}")
        return self

    def string(
        self, name: str, *, required: bool = True, allow_empty: bool = False
    ) -> str | None:
        value = self.values.get(name)
        if value is None and not required:
            return None
        if not isinstance(value, str) or (not allow_empty and not value.strip()):
            requirement = "a string" if allow_empty else "a non-empty string"
            raise InvalidParams(f"{name} must be {requirement}")
        return value

    def integer(
        self,
        name: str,
        *,
        default: int,
        minimum: int = 0,
        maximum: int | None = 1000,
    ) -> int:
        value = self.values.get(name, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidParams(f"{name} must be an integer")
        if value < minimum or (maximum is not None and value > maximum):
            if maximum is None:
                raise InvalidParams(f"{name} must be at least {minimum}")
            raise InvalidParams(f"{name} must be between {minimum} and {maximum}")
        return value

    def optional_integer(
        self,
        name: str,
        *,
        minimum: int = 0,
        maximum: int = 1000,
    ) -> int | None:
        if name not in self.values or self.values[name] is None:
            return None
        value = self.values[name]
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidParams(f"{name} must be an integer")
        if not minimum <= value <= maximum:
            raise InvalidParams(f"{name} must be between {minimum} and {maximum}")
        return value

    def boolean(self, name: str, *, default: bool = False) -> bool:
        value = self.values.get(name, default)
        if not isinstance(value, bool):
            raise InvalidParams(f"{name} must be a boolean")
        return value

    def required_boolean(self, name: str) -> bool:
        if name not in self.values:
            raise InvalidParams(f"{name} is required")
        return self.boolean(name)

    def object(self, name: str, *, required: bool = True) -> dict[str, Any] | None:
        value = self.values.get(name)
        if value is None and not required:
            return None
        if not isinstance(value, dict):
            raise InvalidParams(f"{name} must be an object")
        return value

    def string_array(
        self,
        name: str,
        *,
        default: tuple[str, ...] = (),
        maximum: int = 100,
    ) -> tuple[str, ...]:
        value = self.values.get(name, list(default))
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item.strip() for item in value
        ):
            raise InvalidParams(f"{name} must be an array of non-empty strings")
        if len(value) > maximum:
            raise InvalidParams(f"{name} may contain at most {maximum} entries")
        return tuple(value)

    def nullable_string(self, name: str) -> str | None:
        if name not in self.values:
            raise InvalidParams(f"{name} is required")
        value = self.values[name]
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise InvalidParams(f"{name} must be a non-empty string or null")
        return value

    def nullable_integer(
        self,
        name: str,
        *,
        minimum: int = 0,
        maximum: int | None = None,
    ) -> int | None:
        if name not in self.values:
            raise InvalidParams(f"{name} is required")
        value = self.values[name]
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidParams(f"{name} must be an integer or null")
        if value < minimum or (maximum is not None and value > maximum):
            if maximum is None:
                raise InvalidParams(f"{name} must be at least {minimum} or null")
            raise InvalidParams(
                f"{name} must be between {minimum} and {maximum}, or null"
            )
        return value

