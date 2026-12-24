"""``deepcode import-api`` — normalize API/scanner artifacts to an analysis graph.

Adapters cover OpenAPI, Postman, HAR, Burp XML, WSDL/SOAP, MCP server/tool
lists, SARIF, CycloneDX and SPDX SBOM documents. The command is offline and
read-only except for the optional ``--output`` graph file.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from core.extension_api.adapters import (
    AdapterError,
    available_formats,
    ingest_into_graph,
    parse_artifact,
)
from core.extension_api.graph import GraphError

_MAX_INPUT_BYTES = 10 * 1024 * 1024


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deepcode import-api",
        description=(
            "Normalize an API spec, traffic export or SBOM into typed endpoint "
            "records and optionally save an AnalysisGraph JSON file."
        ),
    )
    parser.add_argument("path", nargs="?", help="Artifact file to parse.")
    parser.add_argument("--format", default=None, help="Explicit input format.")
    parser.add_argument(
        "--list-formats",
        action="store_true",
        help="Print supported formats and exit.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="",
        help="Save the ingested AnalysisGraph to this JSON path.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON.")
    return parser


def run(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    formats = list(available_formats())
    if args.list_formats:
        if args.json:
            print(json.dumps({"formats": formats}, indent=2))
        else:
            print("\n".join(formats))
        return 0
    if not args.path:
        print("error: provide an artifact path or --list-formats", file=sys.stderr)
        return 2
    target = Path(args.path).expanduser()
    try:
        if not target.is_file():
            raise AdapterError(f"artifact not found: {target}")
        size = target.stat().st_size
        if size > _MAX_INPUT_BYTES:
            raise AdapterError(
                f"artifact is too large ({size} bytes > {_MAX_INPUT_BYTES})"
            )
        raw = target.read_bytes()
        parsed = parse_artifact(raw, fmt=args.format)
        graph = ingest_into_graph(parsed)
        validation = graph.validate()
        if not validation.ok:
            raise GraphError("; ".join(validation.errors[:5]))
        output_path = ""
        if args.output:
            output_path = str(graph.save(args.output))
    except (AdapterError, GraphError, OSError, ValueError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2
    payload = {
        "ok": True,
        "source": str(target),
        "format": parsed.format,
        "title": parsed.title,
        "endpoint_count": len(parsed.endpoints),
        "endpoints": [ep.to_dict() for ep in parsed.endpoints],
        "graph": graph.summary(),
        "graph_path": output_path,
        "formats": formats,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"{parsed.format}: {parsed.title} — {len(parsed.endpoints)} entries "
            f"({graph.summary()['nodes']} nodes, {graph.summary()['edges']} edges)"
        )
        for endpoint in parsed.endpoints[:40]:
            print(f"  {endpoint.method:<12} {endpoint.path}")
        if len(parsed.endpoints) > 40:
            print(f"  … {len(parsed.endpoints) - 40} more")
        if output_path:
            print(f"graph saved: {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
