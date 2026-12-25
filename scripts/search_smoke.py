#!/usr/bin/env python3
"""Bounded read-only HTTP canaries for the MatrixHub search release."""
from __future__ import annotations

import argparse
import json
import ssl
import sys
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import build_opener, HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


ORIGIN = "https://www.matrixhub.io"
CASES = (
    ("watsonx", "mcp_server", False, False),
    ("github mcp", "mcp_server", False, False),
    ("docling mcp", "mcp_server", False, False),
    ("github", "mcp_server", True, False),
    ("zzqx-no-such-entry-7731", "mcp_server", False, True),
)


def validate(body, case):
    query, entity_type, positive, empty = case
    if not isinstance(body, dict) or type(body.get("total")) is not int:
        return "missing numeric total"
    total, items = body["total"], body.get("items")
    if total < 0 or not isinstance(items, list) or not 0 <= len(items) <= 5:
        return "invalid total/items"
    if len(items) > total or (total > 0 and not items):
        return "inconsistent result count"
    if any(not isinstance(item, dict) or item.get("type") != entity_type
           or not isinstance(item.get("id"), str) or not item["id"] for item in items):
        return "wrong or missing result type/id"
    if positive and not items:
        return f"known positive {query!r} returned no hits"
    if empty and (total != 0 or items):
        return "nonexistent query returned hits"
    return None


def run(base_url, *, insecure_loopback=False, proxy=False, timeout=15, expected_revision=None):
    base = urlsplit(base_url)
    if base.scheme != "https" or not base.hostname or base.username or base.password or base.query or base.fragment or base.path not in ('', '/'):
        raise ValueError("base URL must be an HTTPS origin")
    if insecure_loopback and base.hostname not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("TLS bypass permitted only for local origin")
    if proxy and insecure_loopback:
        raise ValueError("public site proxy must verify TLS")
    context = ssl._create_unverified_context() if insecure_loopback else ssl.create_default_context()
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), NoRedirect())
    if expected_revision:
        if proxy:
            raise ValueError("version is only exposed by the Hub, not the site proxy")
        version = Request(base_url.rstrip("/") + "/version?probe=" + uuid.uuid4().hex,
                          headers={"Cache-Control": "no-cache"})
        try:
            with opener.open(version, timeout=timeout) as response:
                actual = json.loads(response.read(4096)).get("build_commit")
                if response.status != 200 or actual != expected_revision:
                    print(json.dumps({"error": "version mismatch", "expected": expected_revision,
                                      "actual": actual}))
                    return 1
        except (HTTPError, URLError, TimeoutError, ValueError, OSError, AttributeError) as exc:
            print(json.dumps({"error": "version unavailable", "reason": exc.__class__.__name__}))
            return 1
    endpoint = "/api/search" if proxy else "/catalog/search"
    failed = False
    for case in CASES:
        query, entity_type, _, _ = case
        params = dict(q=query, type=entity_type, limit=10, page=1,
                      with_rag="false", include_pending="true", mode="keyword", probe=uuid.uuid4().hex)
        url = base_url.rstrip("/") + endpoint + "?" + urlencode(params)
        req = Request(url, headers={"Origin": ORIGIN, "Cache-Control": "no-cache"})
        started = time.monotonic()
        result = {"query": query, "type": entity_type}
        try:
            with opener.open(req, timeout=timeout) as response:
                result.update(status=response.status, request_id=response.headers.get("X-Request-ID"))
                raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise ValueError("oversized response")
                body = json.loads(raw)
                problem = validate(body, case)
                if response.status != 200:
                    problem = f"HTTP {response.status}"
                if not proxy and response.headers.get("Access-Control-Allow-Origin") not in ("*", ORIGIN):
                    problem = "missing CORS"
                result.update(total=body.get("total") if isinstance(body, dict) else None,
                              error=problem)
        except HTTPError as exc:
            with exc:
                result.update(status=exc.code, request_id=exc.headers.get("X-Request-ID"),
                              error=f"HTTP {exc.code}")
        except (URLError, TimeoutError, ValueError, OSError) as exc:
            result.update(error=exc.__class__.__name__)
        result["seconds"] = round(time.monotonic() - started, 3)
        print(json.dumps(result), flush=True)
        if result.get("error"):
            failed = True
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--insecure-loopback", action="store_true")
    parser.add_argument("--proxy", action="store_true")
    parser.add_argument("--expected-revision")
    args = parser.parse_args()
    return run(args.base_url, insecure_loopback=args.insecure_loopback, proxy=args.proxy,
               expected_revision=args.expected_revision)


if __name__ == "__main__":
    sys.exit(main())
