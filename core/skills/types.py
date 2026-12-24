"""Shared Skill provider request/result dataclasses."""

from __future__ import annotations

from __future__ import annotations
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from core.skills.models import (
    LOCAL_SKILL_AUTHORITY,
    SkillAuthority,
    SkillPackageId,
    SkillProviderKind,
    SkillReference,
    SkillResolutionError,
    SkillResourceId,
)


from dataclasses import dataclass
from typing import Any



MAX_PROVIDER_RESOURCE_BYTES = 1024 * 1024
MAX_PROVIDER_SEARCH_TEXT_CHARS = 2_000
MAX_PROVIDER_SEARCH_QUERY_CHARS = 1_000

@dataclass(frozen=True, slots=True)
class SkillListQuery:
    """Options for producing one catalog snapshot."""

    force: bool = False


@dataclass(frozen=True, slots=True)
class SkillReadRequest:
    """Read one resource through the authority that listed its package."""

    authority: SkillAuthority
    package: SkillPackageId
    resource: SkillResourceId

    @classmethod
    def from_reference(cls, reference: SkillReference) -> SkillReadRequest:
        return cls(
            authority=reference.authority,
            package=reference.package,
            resource=reference.resource,
        )

    @property
    def reference(self) -> SkillReference:
        return SkillReference(self.authority, self.package, self.resource)


@dataclass(frozen=True, slots=True)
class SkillReadResult:
    """Revision-pinned text returned by the package-owning Provider."""

    reference: SkillReference
    contents: str
    package_revision: str
    resource_revision: str

    def __post_init__(self) -> None:
        if len(self.contents.encode("utf-8")) > MAX_PROVIDER_RESOURCE_BYTES:
            raise ValueError(
                f"Skill resource exceeds {MAX_PROVIDER_RESOURCE_BYTES} bytes"
            )
        if not self.package_revision or not self.resource_revision:
            raise ValueError("Skill read revisions must not be empty")


@dataclass(frozen=True, slots=True)
class SkillSearchMatch:
    """One bounded provider-owned metadata or resource search match."""

    reference: SkillReference
    title: str
    snippet: str

    def __post_init__(self) -> None:
        if not self.title or len(self.title) > MAX_PROVIDER_SEARCH_TEXT_CHARS:
            raise ValueError("Skill search title is empty or too long")
        if len(self.snippet) > MAX_PROVIDER_SEARCH_TEXT_CHARS:
            raise ValueError("Skill search snippet is too long")


@dataclass(frozen=True, slots=True)
class SkillSearchRequest:
    """Bounded metadata search over one provider's catalog."""

    authority: SkillAuthority
    query: str
    package: SkillPackageId | None = None
    limit: int = 20

    def __post_init__(self) -> None:
        if not 1 <= self.limit <= 100:
            raise ValueError("Skill search limit must be between 1 and 100")
        if len(self.query) > MAX_PROVIDER_SEARCH_QUERY_CHARS:
            raise ValueError(
                f"Skill search query exceeds {MAX_PROVIDER_SEARCH_QUERY_CHARS} "
                "characters"
            )


@dataclass(frozen=True, slots=True)
class SkillSearchResult:
    """Deterministically ordered matches owned by one provider."""

    matches: tuple[SkillSearchMatch, ...] = ()
