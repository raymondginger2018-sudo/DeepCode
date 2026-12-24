"""Shared constants/types for bounty_plus and its split modules."""

from __future__ import annotations

from __future__ import annotations
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit


def latest_dedupe(conn: sqlite3.Connection, finding_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM dedupe_checks WHERE finding_id = ? ORDER BY id DESC LIMIT 1",
        (finding_id,),
    ).fetchone()


def latest_verifications(conn: sqlite3.Connection, finding_id: int) -> dict[str, str]:
    rows = conn.execute(
        "SELECT lens, verdict FROM verifications WHERE finding_id = ? ORDER BY id DESC",
        (finding_id,),
    ).fetchall()
    latest: dict[str, str] = {}
    for r in rows:
        latest.setdefault(r["lens"], r["verdict"])
    return latest
