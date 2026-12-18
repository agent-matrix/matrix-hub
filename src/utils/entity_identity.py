"""Logical identity and content fingerprint of catalog entities.

The catalog publishes one manifest per version, and its ids carry a version
specific hash suffix, for example

    mcp.io-github-acme-notes.stdio.124b84421f   (1.2.0)
    mcp.io-github-acme-notes.sse.4c1dc3fe8b     (1.1.0)

`entity_key` maps every version and transport of one server to the same key
("mcp_server:mcp.io-github-acme-notes") so "recently added" can use the first
time any version was seen and list the server once.

scripts/populate_aiven_from_catalog.py keeps a copy of these two functions
because it is downloaded and run as a single file; tests keep them equal.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict

_SUFFIX = re.compile(r"(\.(stdio|sse|http|streamable-?http|websocket))?\.[0-9a-f]{10}$")
# Fields that change on every harvest without any change to the entry.
_VOLATILE = ("harvest", "_source_synced_at")


def entity_key(entity_type: str, entity_id: str) -> str:
    """Return "<type>:<id without transport and hash suffix>", lowercased."""
    base = (entity_id or "").strip().lower()
    # Hub-style uids ("tool:tool.x@1.0") are accepted as well as bare ids.
    if ":" in base:
        base = base.split(":", 1)[1]
    base = base.split("@", 1)[0]
    base = _SUFFIX.sub("", base) or base
    return f"{(entity_type or '').strip().lower()}:{base}"


def content_hash(manifest: Dict[str, Any]) -> str:
    """sha256 of the manifest without harvest bookkeeping fields."""
    stable = {k: v for k, v in (manifest or {}).items() if k not in _VOLATILE}
    blob = json.dumps(stable, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
