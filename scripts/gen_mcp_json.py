#!/usr/bin/env python3
"""Generate .mcp.json from mcp_servers_canonical.json (resolve placeholders)."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sync_mcp_config import MCP_JSON_PATH, load_canonical  # noqa: E402

if __name__ == "__main__":
    servers = load_canonical()
    with open(MCP_JSON_PATH, "w", encoding="utf-8", newline="
") as f:
        json.dump({"mcpServers": servers}, f, ensure_ascii=False, indent=2)
    print(f"[OK] Generated .mcp.json with {len(servers)} servers")
