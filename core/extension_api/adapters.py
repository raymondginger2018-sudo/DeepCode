"""Multi-format input adapters (Burp ``apiparser`` model).

Different scanners and specs describe the same HTTP surface differently.
These adapters normalize OpenAPI, Postman collections, HAR, Burp XML, WSDL/
SOAP, MCP server/tool lists, SARIF, CycloneDX and SPDX SBOM documents into one
:class:`ParsedArtifact` of :class:`EndpointSpec` values, and can ingest the
result into an :class:`AnalysisGraph` with deterministic ids.
"""

from __future__ import annotations

import hashlib
import json
import re

try:  # Prefer defusedxml when available (XXE / billion-laughs hardening).
    from defusedxml import ElementTree as ET
except ImportError:  # pragma: no cover - fallback path still blocks DOCTYPE
    import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from core.extension_api.graph import (
    AnalysisGraph,
    EdgeKind,
    GraphEdge,
    GraphNode,
    NodeKind,
)
from core.extension_api.registration import Registration

_HTTP_METHODS = frozenset(
    {"get", "post", "put", "patch", "delete", "options", "head", "trace"}
)


class AdapterError(ValueError):
    """The input could not be parsed as the requested format."""


@dataclass(frozen=True, slots=True)
class EndpointSpec:
    method: str
    path: str
    base_url: str = ""
    operation_id: str = ""
    params: tuple[str, ...] = ()
    auth: tuple[str, ...] = ()
    source: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "path": self.path,
            "base_url": self.base_url,
            "operation_id": self.operation_id,
            "params": list(self.params),
            "auth": list(self.auth),
            "source": self.source,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True, slots=True)
class ParsedArtifact:
    format: str
    title: str
    endpoints: tuple[EndpointSpec, ...]
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "title": self.title,
            "endpoints": [endpoint.to_dict() for endpoint in self.endpoints],
            "metadata": dict(self.metadata),
        }


def _require_mapping(value: Any, what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise AdapterError(f"{what} must be a JSON object")
    return value


def _url_path(url: str) -> tuple[str, str, tuple[str, ...]]:
    parts = urlsplit(url)
    base = f"{parts.scheme}://{parts.netloc}" if parts.scheme or parts.netloc else ""
    path = parts.path or "/"
    params = tuple(name for name, _ in parse_qsl(parts.query, keep_blank_values=True))
    return base, path, params


def parse_openapi(raw: Any) -> ParsedArtifact:
    doc = _require_mapping(raw, "OpenAPI document")
    if "openapi" not in doc and "swagger" not in doc:
        raise AdapterError("not an OpenAPI/Swagger document")
    info = doc.get("info") if isinstance(doc.get("info"), Mapping) else {}
    title = str(info.get("title", "OpenAPI"))
    servers = doc.get("servers") if isinstance(doc.get("servers"), list) else []
    base_url = ""
    if servers and isinstance(servers[0], Mapping):
        base_url = str(servers[0].get("url", ""))
    root_security = doc.get("security") if isinstance(doc.get("security"), list) else []
    paths = doc.get("paths")
    if not isinstance(paths, Mapping):
        raise AdapterError("OpenAPI document has no paths object")
    endpoints: list[EndpointSpec] = []
    for path, raw_item in paths.items():
        if not isinstance(raw_item, Mapping):
            continue
        path_params = [
            str(p.get("name"))
            for p in raw_item.get("parameters", [])
            if isinstance(p, Mapping) and p.get("name")
        ]
        for method, raw_op in raw_item.items():
            if method.lower() not in _HTTP_METHODS or not isinstance(raw_op, Mapping):
                continue
            op = raw_op
            params = list(path_params)
            for p in op.get("parameters", []):
                if isinstance(p, Mapping) and p.get("name"):
                    params.append(str(p["name"]))
            security = op.get("security", root_security)
            auth: list[str] = []
            if isinstance(security, list):
                for requirement in security:
                    if isinstance(requirement, Mapping):
                        auth.extend(str(key) for key in requirement)
            metadata: dict[str, Any] = {}
            if op.get("summary"):
                metadata["summary"] = str(op["summary"])
            if op.get("tags"):
                metadata["tags"] = [str(t) for t in op["tags"]]
            endpoints.append(
                EndpointSpec(
                    method=method.upper(),
                    path=str(path),
                    base_url=base_url,
                    operation_id=str(op.get("operationId", "")),
                    params=tuple(dict.fromkeys(params)),
                    auth=tuple(dict.fromkeys(auth)),
                    source="openapi",
                    metadata=metadata,
                )
            )
    return ParsedArtifact(
        format="openapi",
        title=title,
        endpoints=tuple(endpoints),
        metadata={"version": str(doc.get("openapi") or doc.get("swagger"))},
    )


def parse_postman(raw: Any) -> ParsedArtifact:
    doc = _require_mapping(raw, "Postman collection")
    info = doc.get("info") if isinstance(doc.get("info"), Mapping) else {}
    schema = str(info.get("schema", ""))
    if "item" not in doc and "postman" not in schema.lower():
        raise AdapterError("not a Postman collection")
    endpoints: list[EndpointSpec] = []

    def walk(items: Any) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if isinstance(item.get("item"), list):
                walk(item["item"])
                continue
            request = item.get("request")
            if not isinstance(request, Mapping):
                continue
            method = str(request.get("method", "GET")).upper()
            url = request.get("url")
            if isinstance(url, str):
                base, path, params = _url_path(url)
            elif isinstance(url, Mapping):
                raw_url = str(url.get("raw", ""))
                base, path, params = _url_path(raw_url)
                if not raw_url and isinstance(url.get("path"), list):
                    path = "/" + "/".join(str(p) for p in url["path"])
                if isinstance(url.get("query"), list):
                    extra = [
                        str(q.get("key"))
                        for q in url["query"]
                        if isinstance(q, Mapping) and q.get("key")
                    ]
                    params = tuple(dict.fromkeys((*params, *extra)))
            else:
                continue
            auth: list[str] = []
            auth_obj = request.get("auth")
            if isinstance(auth_obj, Mapping) and auth_obj.get("type"):
                auth.append(str(auth_obj["type"]))
            for header in request.get("header", []) or []:
                if isinstance(header, Mapping):
                    name = str(header.get("key", "")).lower()
                    if name in {"authorization", "cookie"}:
                        auth.append(name)
            endpoints.append(
                EndpointSpec(
                    method=method,
                    path=path,
                    base_url=base,
                    operation_id=str(item.get("name", "")),
                    params=params,
                    auth=tuple(dict.fromkeys(auth)),
                    source="postman",
                )
            )

    walk(doc.get("item"))
    return ParsedArtifact(
        format="postman",
        title=str(info.get("name", "Postman")),
        endpoints=tuple(endpoints),
    )


def parse_har(raw: Any) -> ParsedArtifact:
    doc = _require_mapping(raw, "HAR document")
    log = doc.get("log")
    if not isinstance(log, Mapping):
        raise AdapterError("HAR document has no log object")
    creator = log.get("creator") if isinstance(log.get("creator"), Mapping) else {}
    entries = log.get("entries")
    if not isinstance(entries, list):
        raise AdapterError("HAR log.entries must be a list")
    endpoints: list[EndpointSpec] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        request = entry.get("request")
        if not isinstance(request, Mapping):
            continue
        method = str(request.get("method", "GET")).upper()
        base, path, params = _url_path(str(request.get("url", "")))
        auth: list[str] = []
        for header in request.get("headers", []) or []:
            if isinstance(header, Mapping):
                name = str(header.get("name", "")).lower()
                if name in {"authorization", "cookie", "x-api-key"}:
                    auth.append(name)
        for cookie in request.get("cookies", []) or []:
            if isinstance(cookie, Mapping):
                auth.append("cookie")
                break
        response = (
            entry.get("response") if isinstance(entry.get("response"), Mapping) else {}
        )
        endpoints.append(
            EndpointSpec(
                method=method,
                path=path,
                base_url=base,
                params=params,
                auth=tuple(dict.fromkeys(auth)),
                source="har",
                metadata={
                    "status": response.get("status"),
                    "url": str(request.get("url", "")),
                },
            )
        )
    title = str(creator.get("name", "HAR"))
    return ParsedArtifact(format="har", title=title, endpoints=tuple(endpoints))


def parse_burp_xml(raw: str) -> ParsedArtifact:
    text = raw.lstrip("\ufeff \t\r\n")
    upper = text[:2048].upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        raise AdapterError("Burp XML with DOCTYPE/ENTITY declarations is refused")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise AdapterError(f"invalid XML: {exc}") from exc
    endpoints: list[EndpointSpec] = []
    for item in root.iter("item"):
        url = (item.findtext("url") or "").strip()
        method = (item.findtext("method") or "GET").strip().upper()
        path_text = (item.findtext("path") or "").strip()
        host = (item.findtext("host") or "").strip()
        if url:
            base, path, params = _url_path(url)
        else:
            path = path_text or "/"
            base = f"https://{host}" if host else ""
            params = tuple(
                name
                for name, _ in parse_qsl(
                    path_text.split("?", 1)[1] if "?" in path_text else "",
                    keep_blank_values=True,
                )
            )
            path = path.split("?", 1)[0] or "/"
        auth: list[str] = []
        for header in item.findall("request/headers/item"):
            name = (header.findtext("name") or "").strip().lower()
            if name in {"authorization", "cookie", "x-api-key"}:
                auth.append(name)
        endpoints.append(
            EndpointSpec(
                method=method,
                path=path,
                base_url=base,
                params=params,
                auth=tuple(dict.fromkeys(auth)),
                source="burp_xml",
                metadata={
                    "status": (item.findtext("status") or "").strip() or None,
                    "url": url,
                },
            )
        )
    return ParsedArtifact(
        format="burp_xml", title="Burp XML export", endpoints=tuple(endpoints)
    )


def _local_tag(tag: Any) -> str:
    text = str(tag or "")
    return text.rsplit("}", 1)[-1].lower()


def _refuse_xml_doctype(text: str) -> str:
    stripped = text.lstrip("\ufeff \t\r\n")
    upper = stripped[:4096].upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        raise AdapterError("XML with DOCTYPE/ENTITY declarations is refused")
    return stripped


def parse_soap(raw: str) -> ParsedArtifact:
    """Parse a WSDL 1.1 / 2.0 definition into SOAP operation endpoints."""
    text = _refuse_xml_doctype(raw)
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise AdapterError(f"invalid SOAP/WSDL XML: {exc}") from exc
    root_name = _local_tag(root.tag)
    if root_name not in {"definitions", "envelope"}:
        raise AdapterError("not a SOAP/WSDL document")
    base_url = ""
    endpoints: list[EndpointSpec] = []
    service_ns = ""
    if root_name == "definitions":
        for element in root.iter():
            if _local_tag(element.tag) == "address":
                for key, value in element.attrib.items():
                    if _local_tag(key) == "location" and str(value).strip():
                        base_url = str(value).strip()
                        break
                if base_url:
                    break
        if not base_url:
            for element in root.iter():
                if _local_tag(element.tag) == "endpoint":
                    address = element.attrib.get("address") or ""
                    if address.strip():
                        base_url = address.strip()
                        break
        operations: list[tuple[str, str]] = []
        seen: set[str] = set()
        for element in root.iter():
            if _local_tag(element.tag) != "operation":
                continue
            op_name = element.attrib.get("name", "").strip()
            if not op_name or op_name in seen:
                continue
            seen.add(op_name)
            soap_action = ""
            for child in element.iter():
                if _local_tag(child.tag) == "operation":
                    for key, value in child.attrib.items():
                        if _local_tag(key) == "soapaction" and str(value).strip():
                            soap_action = str(value).strip()
            operations.append((op_name, soap_action))
        # Binding/portType operations repeat the same names; seen de-dupes.
        if not operations:
            operations = [("call", "")]
        for op_name, soap_action in operations:
            metadata: dict[str, Any] = {"operation": op_name}
            if soap_action:
                metadata["soap_action"] = soap_action
            if service_ns:
                metadata["service"] = service_ns
            endpoints.append(
                EndpointSpec(
                    method="POST",
                    path=f"/soap/{op_name}",
                    base_url=base_url,
                    operation_id=op_name,
                    source="soap",
                    metadata=metadata,
                )
            )
        service_ns = ""
    else:
        # A SOAP envelope itself: expose the first Body child as one call.
        for element in root.iter():
            if _local_tag(element.tag) == "body":
                for child in list(element):
                    operation = _local_tag(child.tag) or "call"
                    endpoints.append(
                        EndpointSpec(
                            method="POST",
                            path=f"/soap/{operation}",
                            operation_id=operation,
                            source="soap",
                            metadata={"operation": operation, "envelope": True},
                        )
                    )
                    break
                break
        if not endpoints:
            raise AdapterError("SOAP envelope has no Body operation")
    return ParsedArtifact(
        format="soap",
        title="SOAP/WSDL definition",
        endpoints=tuple(endpoints),
        metadata={"kind": "wsdl" if root_name == "definitions" else "envelope"},
    )


def parse_mcp(raw: Any) -> ParsedArtifact:
    """Normalize MCP server configs or a tools/list JSON-RPC payload."""
    doc = _require_mapping(raw, "MCP document")
    endpoints: list[EndpointSpec] = []
    metadata: dict[str, Any] = {}
    servers = doc.get("mcpServers")
    if isinstance(servers, Mapping):
        for name, raw_server in servers.items():
            if not isinstance(raw_server, Mapping):
                continue
            transport = str(raw_server.get("type") or raw_server.get("transport") or "stdio")
            url = str(raw_server.get("url") or "")
            endpoint_meta: dict[str, Any] = {
                "server": str(name),
                "transport": transport,
            }
            command = raw_server.get("command")
            if isinstance(command, str) and command:
                endpoint_meta["command"] = command
            endpoints.append(
                EndpointSpec(
                    method="MCP_SERVER",
                    path=f"/mcp/{name}",
                    base_url=url,
                    operation_id=str(name),
                    source="mcp",
                    metadata=endpoint_meta,
                )
            )
        metadata["kind"] = "server_config"
    else:
        tools: list[Any] = []
        result = doc.get("result") if isinstance(doc.get("result"), Mapping) else None
        if result is not None and isinstance(result.get("tools"), list):
            tools = list(result["tools"])
        elif isinstance(doc.get("tools"), list):
            tools = list(doc["tools"])
        if tools:
            for index, tool in enumerate(tools):
                if not isinstance(tool, Mapping):
                    continue
                name = str(tool.get("name") or "").strip()
                if not name:
                    continue
                endpoints.append(
                    EndpointSpec(
                        method="MCP_TOOL",
                        path=f"/mcp/tool/{name}",
                        operation_id=name,
                        source="mcp",
                        metadata={
                            "description": str(tool.get("description") or "")[:2000],
                            "input_schema": tool.get("inputSchema")
                            or tool.get("input_schema")
                            or {},
                        },
                    )
                )
            metadata["kind"] = "tools_list"
        elif isinstance(doc.get("method"), str):
            method = str(doc["method"])
            endpoints.append(
                EndpointSpec(
                    method="MCP_RPC",
                    path=f"/mcp/rpc/{method}",
                    operation_id=method,
                    source="mcp",
                    metadata={"params": doc.get("params") or {}},
                )
            )
            metadata["kind"] = "jsonrpc"
        else:
            raise AdapterError("not an MCP server config, tools/list result or JSON-RPC call")
    return ParsedArtifact(
        format="mcp",
        title="MCP tools",
        endpoints=tuple(endpoints),
        metadata=metadata,
    )


def parse_sarif(raw: Any) -> ParsedArtifact:
    doc = _require_mapping(raw, "SARIF document")
    runs = doc.get("runs")
    if not isinstance(runs, list):
        raise AdapterError("SARIF document has no runs array")
    endpoints: list[EndpointSpec] = []
    level_severity = {"error": "high", "warning": "medium", "note": "low"}
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        driver = (
            run.get("tool", {}).get("driver", {})
            if isinstance(run.get("tool"), Mapping)
            else {}
        )
        tool_name = str(driver.get("name") or "sarif") if isinstance(driver, Mapping) else "sarif"
        for result in run.get("results") or []:
            if not isinstance(result, Mapping):
                continue
            message_obj = result.get("message") if isinstance(result.get("message"), Mapping) else {}
            message = str(message_obj.get("text") or "")
            locations = result.get("locations") or []
            uri = ""
            line = 0
            if locations and isinstance(locations[0], Mapping):
                physical = locations[0].get("physicalLocation") or {}
                if isinstance(physical, Mapping):
                    artifact = physical.get("artifactLocation") or {}
                    region = physical.get("region") or {}
                    if isinstance(artifact, Mapping):
                        uri = str(artifact.get("uri") or "").removeprefix("file:///")
                    if isinstance(region, Mapping):
                        try:
                            line = int(region.get("startLine") or 0)
                        except (TypeError, ValueError):
                            line = 0
            rule_id = str(result.get("ruleId") or "")
            level = str(result.get("level") or "warning").lower()
            endpoints.append(
                EndpointSpec(
                    method="FINDING",
                    path=uri or rule_id or "sarif",
                    operation_id=rule_id,
                    source="sarif",
                    metadata={
                        "tool": tool_name,
                        "rule_id": rule_id,
                        "severity": level_severity.get(level, "medium"),
                        "level": level,
                        "message": message[:2000],
                        "line": line,
                    },
                )
            )
    return ParsedArtifact(
        format="sarif",
        title="SARIF 2.1",
        endpoints=tuple(endpoints),
        metadata={"version": str(doc.get("version") or "")},
    )


def _component_license(value: Any) -> tuple[str, ...]:
    out: list[str] = []
    if isinstance(value, Mapping):
        value = [value]
    if isinstance(value, list):
        for item in value:
            if isinstance(item, Mapping):
                text = item.get("id") or item.get("name") or item.get("expression")
                if text:
                    out.append(str(text))
            elif isinstance(item, str) and item:
                out.append(item)
    return tuple(dict.fromkeys(out))


def parse_cyclonedx(raw: Any) -> ParsedArtifact:
    if isinstance(raw, str):
        text = _refuse_xml_doctype(raw)
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise AdapterError(f"invalid CycloneDX XML: {exc}") from exc
        if _local_tag(root.tag) != "bom":
            raise AdapterError("not a CycloneDX XML BOM")
        endpoints: list[EndpointSpec] = []
        for component in root.iter():
            if _local_tag(component.tag) != "component":
                continue
            name = component.attrib.get("name", "").strip()
            if not name:
                name = (component.findtext("name") or "").strip()
            version = (component.findtext("version") or "").strip()
            if not name:
                continue
            purl = (component.findtext("purl") or "").strip()
            endpoints.append(
                EndpointSpec(
                    method="COMPONENT",
                    path=f"{name}@{version}" if version else name,
                    operation_id=component.attrib.get("bom-ref", ""),
                    source="cyclonedx",
                    metadata={
                        "component_type": component.attrib.get("type", ""),
                        "purl": purl,
                        "version": version,
                    },
                )
            )
        return ParsedArtifact(
            format="cyclonedx",
            title=f"CycloneDX {root.attrib.get('specVersion', '')}".strip(),
            endpoints=tuple(endpoints),
            metadata={"kind": "xml"},
        )
    doc = _require_mapping(raw, "CycloneDX document")
    if str(doc.get("bomFormat", "")).lower() != "cyclonedx" and "components" not in doc:
        raise AdapterError("not a CycloneDX BOM")
    endpoints = []
    for component in doc.get("components") or []:
        if not isinstance(component, Mapping):
            continue
        name = str(component.get("name") or "").strip()
        if not name:
            continue
        version = str(component.get("version") or "").strip()
        licenses = component.get("licenses")
        if isinstance(licenses, Mapping):
            licenses = licenses.get("licenses") or licenses
        endpoints.append(
            EndpointSpec(
                method="COMPONENT",
                path=f"{name}@{version}" if version else name,
                operation_id=str(component.get("bom-ref") or ""),
                source="cyclonedx",
                metadata={
                    "component_type": str(component.get("type") or ""),
                    "purl": str(component.get("purl") or ""),
                    "version": version,
                    "licenses": list(_component_license(licenses)),
                    "hashes": component.get("hashes") or [],
                },
            )
        )
    return ParsedArtifact(
        format="cyclonedx",
        title="CycloneDX BOM",
        endpoints=tuple(endpoints),
        metadata={"version": str(doc.get("specVersion") or "")},
    )


def _parse_spdx_tag_value(text: str) -> ParsedArtifact:
    packages: list[EndpointSpec] = []
    current: dict[str, str] = {}
    in_package = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if key == "PackageName":
            if current.get("PackageName"):
                packages.append(_spdx_package_endpoint(current, "tag-value"))
            current = {}
            in_package = True
        if key in {"PackageName", "SPDXID", "PackageVersion", "PackageSupplier", "PackageDownloadLocation", "PackageCopyrightText"}:
            current[key] = value
        elif key == "FileName" and not in_package:
            packages.append(
                EndpointSpec(
                    method="FILE",
                    path=value,
                    operation_id=value,
                    source="sbom",
                    metadata={"kind": "spdx-file"},
                )
            )
    if current.get("PackageName"):
        packages.append(_spdx_package_endpoint(current, "tag-value"))
    return ParsedArtifact(
        format="sbom",
        title="SPDX SBOM",
        endpoints=tuple(packages),
        metadata={"kind": "tag-value"},
    )


def _spdx_package_endpoint(package: Mapping[str, str], kind: str) -> EndpointSpec:
    name = str(package.get("PackageName") or "").strip()
    version = str(package.get("PackageVersion") or "").strip()
    return EndpointSpec(
        method="PACKAGE",
        path=f"{name}@{version}" if version else name,
        operation_id=str(package.get("SPDXID") or name),
        source="sbom",
        metadata={
            "kind": f"spdx-{kind}",
            "version": version,
            "supplier": str(package.get("PackageSupplier") or ""),
            "download_location": str(package.get("PackageDownloadLocation") or ""),
            "license": str(package.get("PackageLicenseConcluded") or package.get("PackageLicenseDeclared") or ""),
        },
    )


def parse_sbom(raw: Any) -> ParsedArtifact:
    if isinstance(raw, str):
        stripped = raw.lstrip("\ufeff \t\r\n")
        if stripped.startswith("{"):
            try:
                doc = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise AdapterError(f"invalid SPDX JSON: {exc}") from exc
            return parse_sbom(doc)
        if "SPDXVersion" in stripped or "PackageName:" in stripped:
            return _parse_spdx_tag_value(stripped)
        raise AdapterError("not an SPDX JSON or tag-value document")
    doc = _require_mapping(raw, "SPDX document")
    if "spdxVersion" not in doc and "packages" not in doc and "files" not in doc:
        raise AdapterError("not an SPDX document")
    endpoints: list[EndpointSpec] = []
    for package in doc.get("packages") or []:
        if not isinstance(package, Mapping):
            continue
        name = str(package.get("name") or "").strip()
        if not name:
            continue
        version = str(package.get("versionInfo") or "").strip()
        endpoints.append(
            EndpointSpec(
                method="PACKAGE",
                path=f"{name}@{version}" if version else name,
                operation_id=str(package.get("SPDXID") or ""),
                source="sbom",
                metadata={
                    "kind": "spdx-json",
                    "version": version,
                    "supplier": str(package.get("supplier") or ""),
                    "download_location": str(package.get("downloadLocation") or ""),
                    "license": str(
                        package.get("licenseConcluded")
                        or package.get("licenseDeclared")
                        or ""
                    ),
                    "external_refs": package.get("externalRefs") or [],
                },
            )
        )
    for file_item in doc.get("files") or []:
        if not isinstance(file_item, Mapping):
            continue
        name = str(file_item.get("fileName") or "").strip()
        if name:
            endpoints.append(
                EndpointSpec(
                    method="FILE",
                    path=name,
                    operation_id=str(file_item.get("SPDXID") or ""),
                    source="sbom",
                    metadata={"kind": "spdx-file"},
                )
            )
    return ParsedArtifact(
        format="sbom",
        title="SPDX SBOM",
        endpoints=tuple(endpoints),
        metadata={"kind": "json", "version": str(doc.get("spdxVersion") or "")},
    )


_ADAPTERS: dict[str, Callable[[Any], ParsedArtifact]] = {
    "openapi": parse_openapi,
    "postman": parse_postman,
    "har": parse_har,
    "burp_xml": parse_burp_xml,
    "soap": parse_soap,
    "mcp": parse_mcp,
    "sarif": parse_sarif,
    "cyclonedx": parse_cyclonedx,
    "sbom": parse_sbom,
}


def register_adapter(
    name: str, parser: Callable[[Any], ParsedArtifact]
) -> Registration:
    if not name or not callable(parser):
        raise AdapterError("adapter needs a non-empty name and a callable parser")
    _ADAPTERS[name] = parser

    def _revoke() -> None:
        if _ADAPTERS.get(name) is parser:
            _ADAPTERS.pop(name, None)

    return Registration(_revoke=_revoke, name=f"adapter:{name}")


def available_formats() -> tuple[str, ...]:
    return tuple(sorted(_ADAPTERS))


def _detect_from_json(doc: Any) -> str:
    if isinstance(doc, Mapping):
        if "openapi" in doc or "swagger" in doc:
            return "openapi"
        if isinstance(doc.get("log"), Mapping) and "entries" in doc["log"]:
            return "har"
        if (
            "item" in doc
            or "postman"
            in str(
                (doc.get("info") or {}).get("schema", "")
                if isinstance(doc.get("info"), Mapping)
                else ""
            ).lower()
        ):
            return "postman"
        if "runs" in doc and ("version" in doc or "$schema" in doc):
            return "sarif"
        if "mcpServers" in doc or isinstance(doc.get("tools"), list) or (
            isinstance(doc.get("result"), Mapping)
            and isinstance(doc["result"].get("tools"), list)
        ):
            return "mcp"
        if str(doc.get("bomFormat", "")).lower() == "cyclonedx" or (
            "components" in doc and ("specVersion" in doc or "metadata" in doc)
        ):
            return "cyclonedx"
        if "spdxVersion" in doc or "packages" in doc:
            return "sbom"
        if isinstance(doc.get("method"), str):
            return "mcp"
    raise AdapterError("cannot auto-detect format; pass fmt= explicitly")


_JSON_FORMATS = frozenset(
    {"openapi", "postman", "har", "sarif", "mcp", "cyclonedx", "sbom"}
)
_XML_FORMATS = frozenset({"burp_xml", "soap", "cyclonedx"})


def parse_artifact(
    content: str | bytes | Mapping[str, Any], fmt: str | None = None
) -> ParsedArtifact:
    if isinstance(content, Mapping):
        doc: Any = content
        fmt = fmt or _detect_from_json(doc)
        parser = _ADAPTERS.get(fmt)
        if parser is None:
            raise AdapterError(
                f"unknown format {fmt!r}; available: {', '.join(available_formats())}"
            )
        if fmt not in _JSON_FORMATS:
            raise AdapterError(f"format {fmt!r} does not accept an in-memory mapping")
        return parser(doc)
    text = (
        content.decode("utf-8", errors="replace")
        if isinstance(content, bytes)
        else content
    )
    if fmt is None:
        stripped = text.lstrip("\ufeff \t\r\n")
        if stripped.startswith("<"):
            _refuse_xml_doctype(stripped)
            head = stripped[:4096]
            if re.search(r"<(?:[A-Za-z0-9_.-]+:)?(?:bom)\b", head) and (
                "cyclonedx" in head.lower() or "specVersion" in head
            ):
                fmt = "cyclonedx"
            elif re.search(r"<(?:[A-Za-z0-9_.-]+:)?(?:definitions|Envelope)\b", head):
                fmt = "soap"
            else:
                fmt = "burp_xml"
        else:
            if stripped.startswith("SPDXVersion:") or (
                "SPDXVersion:" in stripped[:2000] and "PackageName:" in stripped
            ):
                return parse_sbom(stripped)
            try:
                doc = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise AdapterError(
                    f"input is neither XML nor JSON nor SPDX tag-value: {exc}"
                ) from exc
            fmt = _detect_from_json(doc)
            return _ADAPTERS[fmt](doc)
    parser = _ADAPTERS.get(fmt)
    if parser is None:
        raise AdapterError(
            f"unknown format {fmt!r}; available: {', '.join(available_formats())}"
        )
    if fmt in _XML_FORMATS:
        return parser(text)
    if fmt not in _JSON_FORMATS:
        return parser(text)
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AdapterError(f"invalid JSON for format {fmt!r}: {exc}") from exc
    return parser(doc)


def ingest_into_graph(
    parsed: ParsedArtifact, graph: AnalysisGraph | None = None
) -> AnalysisGraph:
    """Add deterministic endpoint nodes (and asset nodes) to ``graph``."""
    target = (
        graph
        if graph is not None
        else AnalysisGraph(meta={"source_format": parsed.format})
    )
    asset_ids: dict[str, str] = {}
    for endpoint in parsed.endpoints:
        key = f"{endpoint.method} {endpoint.base_url}{endpoint.path}"
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
        node_id = f"ep_{digest}"
        attrs = {
            "method": endpoint.method,
            "path": endpoint.path,
            "base_url": endpoint.base_url,
            "operation_id": endpoint.operation_id,
            "params": list(endpoint.params),
            "auth": list(endpoint.auth),
            "source": endpoint.source,
            **dict(endpoint.metadata),
        }
        target.add_node(
            GraphNode(
                id=node_id,
                kind=NodeKind.ENDPOINT,
                label=f"{endpoint.method} {endpoint.path}",
                attributes=attrs,
            )
        )
        if endpoint.base_url:
            asset_id = asset_ids.get(endpoint.base_url)
            if asset_id is None:
                asset_digest = hashlib.sha1(
                    endpoint.base_url.encode("utf-8")
                ).hexdigest()[:16]
                asset_id = f"asset_{asset_digest}"
                asset_ids[endpoint.base_url] = asset_id
                target.add_node(
                    GraphNode(
                        id=asset_id,
                        kind=NodeKind.ASSET,
                        label=endpoint.base_url,
                        attributes={"base_url": endpoint.base_url},
                    )
                )
            edge_id = f"e_{asset_id}_{node_id}"
            target.add_edge(
                GraphEdge(
                    id=edge_id, source=asset_id, target=node_id, kind=EdgeKind.CONTAINS
                )
            )
    return target


__all__ = [
    "AdapterError",
    "EndpointSpec",
    "ParsedArtifact",
    "available_formats",
    "ingest_into_graph",
    "parse_artifact",
    "parse_burp_xml",
    "parse_cyclonedx",
    "parse_har",
    "parse_mcp",
    "parse_openapi",
    "parse_postman",
    "parse_sarif",
    "parse_sbom",
    "parse_soap",
    "register_adapter",
]
