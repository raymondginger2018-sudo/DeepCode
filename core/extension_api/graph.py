"""Typed, validatable analysis graph (Burp ``crawlgraph`` pattern).

Instead of an unstructured pile of tool output, an analysis session is a
graph of typed nodes (files, functions, endpoints, findings, evidence),
typed edges between them, and the raw evidence exchanges that justify the
links. The graph validates its own referential integrity and round-trips
through JSON so a session can be saved, diffed and reloaded.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1


class GraphError(ValueError):
    """Base error for graph construction and loading."""


class GraphValidationError(GraphError):
    def __init__(self, errors: list[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("invalid analysis graph: " + "; ".join(errors[:5]))


class GraphConflictError(GraphError):
    """Two graphs contain the same id with different content."""


class NodeKind(StrEnum):
    FILE = "file"
    FUNCTION = "function"
    CLASS = "class"
    ENDPOINT = "endpoint"
    ASSET = "asset"
    PRINCIPAL = "principal"
    FINDING = "finding"
    EVIDENCE = "evidence"
    OTHER = "other"


class EdgeKind(StrEnum):
    CALLS = "calls"
    IMPORTS = "imports"
    CONTAINS = "contains"
    REACHES = "reaches"
    EVIDENCE_FOR = "evidence_for"
    AFFECTS = "affects"
    PARAMETER_OF = "parameter_of"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class GraphNode:
    id: str
    kind: NodeKind
    label: str = ""
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind.value,
            "label": self.label,
            "attributes": dict(self.attributes),
        }

    def same_content(self, other: GraphNode) -> bool:
        return self.to_dict() == other.to_dict()


@dataclass(frozen=True, slots=True)
class GraphEdge:
    id: str
    source: str
    target: str
    kind: EdgeKind
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "target": self.target,
            "kind": self.kind.value,
            "attributes": dict(self.attributes),
        }

    def same_content(self, other: GraphEdge) -> bool:
        return self.to_dict() == other.to_dict()


@dataclass(frozen=True, slots=True)
class EvidenceExchange:
    """A raw request/response pair backing one or more graph nodes."""

    id: str
    request: str = ""
    response: str = ""
    status: str = ""
    node_id: str | None = None
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "request": self.request,
            "response": self.response,
            "status": self.status,
            "attributes": dict(self.attributes),
        }
        if self.node_id is not None:
            out["node_id"] = self.node_id
        return out

    def same_content(self, other: EvidenceExchange) -> bool:
        return self.to_dict() == other.to_dict()


@dataclass(frozen=True, slots=True)
class ValidationResult:
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _json_safe(value: Any) -> bool:
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
        return True
    except (TypeError, ValueError):
        return False


class AnalysisGraph:
    """Mutable container of nodes, edges and evidence with validation."""

    def __init__(self, meta: Mapping[str, Any] | None = None) -> None:
        self.meta: dict[str, Any] = dict(meta or {})
        self.nodes: dict[str, GraphNode] = {}
        self.edges: dict[str, GraphEdge] = {}
        self.evidence: dict[str, EvidenceExchange] = {}

    # -- mutation --------------------------------------------------------
    def add_node(self, node: GraphNode) -> GraphNode:
        if not node.id or not isinstance(node.id, str):
            raise GraphError("node id must be a non-empty string")
        existing = self.nodes.get(node.id)
        if existing is not None and not existing.same_content(node):
            raise GraphConflictError(
                f"node {node.id!r} already exists with different content"
            )
        self.nodes[node.id] = node
        return node

    def add_edge(self, edge: GraphEdge) -> GraphEdge:
        if not edge.id:
            raise GraphError("edge id must be a non-empty string")
        existing = self.edges.get(edge.id)
        if existing is not None and not existing.same_content(edge):
            raise GraphConflictError(
                f"edge {edge.id!r} already exists with different content"
            )
        if edge.source not in self.nodes:
            raise GraphError(
                f"edge {edge.id!r} source node {edge.source!r} does not exist"
            )
        if edge.target not in self.nodes:
            raise GraphError(
                f"edge {edge.id!r} target node {edge.target!r} does not exist"
            )
        self.edges[edge.id] = edge
        return edge

    def add_evidence(self, exchange: EvidenceExchange) -> EvidenceExchange:
        if not exchange.id:
            raise GraphError("evidence id must be a non-empty string")
        existing = self.evidence.get(exchange.id)
        if existing is not None and not existing.same_content(exchange):
            raise GraphConflictError(
                f"evidence {exchange.id!r} already exists with different content"
            )
        self.evidence[exchange.id] = exchange
        return exchange

    def remove_node(self, node_id: str) -> None:
        self.nodes.pop(node_id, None)
        self.edges = {
            eid: e
            for eid, e in self.edges.items()
            if e.source != node_id and e.target != node_id
        }

    # -- queries ---------------------------------------------------------
    def neighbors(self, node_id: str) -> list[GraphNode]:
        found: list[GraphNode] = []
        seen: set[str] = set()
        for edge in self.edges.values():
            other = None
            if edge.source == node_id:
                other = edge.target
            elif edge.target == node_id:
                other = edge.source
            if other and other not in seen and other in self.nodes:
                seen.add(other)
                found.append(self.nodes[other])
        return sorted(found, key=lambda n: n.id)

    def summary(self) -> dict[str, Any]:
        nodes_by_kind: dict[str, int] = {}
        for node in self.nodes.values():
            nodes_by_kind[node.kind.value] = nodes_by_kind.get(node.kind.value, 0) + 1
        return {
            "nodes": len(self.nodes),
            "edges": len(self.edges),
            "evidence": len(self.evidence),
            "nodes_by_kind": dict(sorted(nodes_by_kind.items())),
        }

    # -- validation ------------------------------------------------------
    def validate(self) -> ValidationResult:
        errors: list[str] = []
        warnings: list[str] = []
        for node in self.nodes.values():
            if not node.id.strip():
                errors.append("empty node id")
            if not _json_safe(dict(node.attributes)):
                errors.append(f"node {node.id!r} has non-JSON attributes")
        for edge in self.edges.values():
            if edge.source not in self.nodes:
                errors.append(
                    f"edge {edge.id!r} references missing source {edge.source!r}"
                )
            if edge.target not in self.nodes:
                errors.append(
                    f"edge {edge.id!r} references missing target {edge.target!r}"
                )
            if edge.source == edge.target:
                warnings.append(f"edge {edge.id!r} is a self-loop on {edge.source!r}")
            if not _json_safe(dict(edge.attributes)):
                errors.append(f"edge {edge.id!r} has non-JSON attributes")
        connected: set[str] = set()
        for edge in self.edges.values():
            connected.add(edge.source)
            connected.add(edge.target)
        for exchange in self.evidence.values():
            if exchange.node_id is not None and exchange.node_id not in self.nodes:
                errors.append(
                    f"evidence {exchange.id!r} references missing node {exchange.node_id!r}"
                )
            if not _json_safe(dict(exchange.attributes)):
                errors.append(f"evidence {exchange.id!r} has non-JSON attributes")
        for node in self.nodes.values():
            if node.id not in connected:
                warnings.append(f"node {node.id!r} is isolated")
        return ValidationResult(errors=tuple(errors), warnings=tuple(warnings))

    def require_valid(self) -> None:
        result = self.validate()
        if not result.ok:
            raise GraphValidationError(list(result.errors))

    # -- serialization ---------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "meta": dict(self.meta),
            "nodes": [self.nodes[key].to_dict() for key in sorted(self.nodes)],
            "edges": [self.edges[key].to_dict() for key in sorted(self.edges)],
            "evidence": [self.evidence[key].to_dict() for key in sorted(self.evidence)],
        }

    @classmethod
    def from_dict(
        cls, raw: Mapping[str, Any], *, validate: bool = True
    ) -> AnalysisGraph:
        if not isinstance(raw, Mapping):
            raise GraphError("graph payload must be an object")
        if raw.get("schema_version") != SCHEMA_VERSION:
            raise GraphError(
                f"unsupported graph schema_version {raw.get('schema_version')!r}"
            )
        graph = cls(meta=raw.get("meta") or {})
        try:
            for item in raw.get("nodes", []):
                node = GraphNode(
                    id=str(item["id"]),
                    kind=NodeKind(item["kind"]),
                    label=str(item.get("label", "")),
                    attributes=dict(item.get("attributes") or {}),
                )
                graph.nodes[node.id] = node
            for item in raw.get("edges", []):
                edge = GraphEdge(
                    id=str(item["id"]),
                    source=str(item["source"]),
                    target=str(item["target"]),
                    kind=EdgeKind(item["kind"]),
                    attributes=dict(item.get("attributes") or {}),
                )
                graph.edges[edge.id] = edge
            for item in raw.get("evidence", []):
                exchange = EvidenceExchange(
                    id=str(item["id"]),
                    request=str(item.get("request", "")),
                    response=str(item.get("response", "")),
                    status=str(item.get("status", "")),
                    node_id=item.get("node_id"),
                    attributes=dict(item.get("attributes") or {}),
                )
                graph.evidence[exchange.id] = exchange
        except (KeyError, TypeError, ValueError) as exc:
            raise GraphError(f"malformed graph entry: {exc}") from exc
        if validate:
            graph.require_valid()
        return graph

    def save(self, path: str | Path) -> Path:
        target = Path(path).expanduser()
        self.require_valid()
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            with tmp.open("w", encoding="utf-8", newline="\n") as stream:
                json.dump(
                    self.to_dict(), stream, ensure_ascii=False, indent=2, sort_keys=True
                )
                stream.write("\n")
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return target

    @classmethod
    def load(cls, path: str | Path, *, validate: bool = True) -> AnalysisGraph:
        target = Path(path).expanduser()
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise GraphError(f"cannot load graph {target}: {exc}") from exc
        return cls.from_dict(raw, validate=validate)

    # -- merge -----------------------------------------------------------
    def merge(self, other: AnalysisGraph) -> AnalysisGraph:
        """Return a new graph with ``other`` merged in (conflicts raise)."""
        merged = AnalysisGraph(meta={**self.meta, **other.meta})
        merged.nodes = dict(self.nodes)
        merged.edges = dict(self.edges)
        merged.evidence = dict(self.evidence)
        for node in other.nodes.values():
            merged.add_node(node)
        for edge in other.edges.values():
            merged.add_edge(edge)
        for exchange in other.evidence.values():
            merged.add_evidence(exchange)
        return merged


def make_node(
    kind: NodeKind,
    label: str = "",
    *,
    node_id: str | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> GraphNode:
    return GraphNode(
        id=node_id or new_id(kind.value),
        kind=kind,
        label=label,
        attributes=dict(attributes or {}),
    )


def make_edge(
    source: str,
    target: str,
    kind: EdgeKind,
    *,
    edge_id: str | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> GraphEdge:
    return GraphEdge(
        id=edge_id or new_id("e"),
        source=source,
        target=target,
        kind=kind,
        attributes=dict(attributes or {}),
    )


__all__ = [
    "SCHEMA_VERSION",
    "AnalysisGraph",
    "EdgeKind",
    "EvidenceExchange",
    "GraphConflictError",
    "GraphEdge",
    "GraphError",
    "GraphNode",
    "GraphValidationError",
    "NodeKind",
    "ValidationResult",
    "make_edge",
    "make_node",
    "new_id",
]
