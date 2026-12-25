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
# Cloudflare answers urllib's default "Python-urllib/3.x" with 403 (error 1010).
USER_AGENT = "matrixhub-search-smoke/1.0"
# The first search after a start reads the indexes from disk, so a server error
# or a slow answer is tried again; one that persists fails. An answer must also
# be fast: in December 2026 the broken Hub scanned the whole table and answered
# just inside or just outside its 3 s limit, so half of its searches "passed".
# Wrong content is never retried.
ATTEMPTS = 4
MAX_SECONDS = 2.5
RETRY_PAUSE = 2.0
TYPES = ("mcp_server", "agent", "tool")
CASES = (
    ("watsonx", "mcp_server", False, False),
    ("watsonx", "any", False, False),
    ("watsonx", None, False, False),  # the website leaves the type out for "any"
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
    expected = TYPES if entity_type in (None, "any") else (entity_type,)
    if any(not isinstance(item, dict) or item.get("type") not in expected
           or not isinstance(item.get("id"), str) or not item["id"] for item in items):
        return "wrong or missing result type/id"
    if positive and not items:
        return f"known positive {query!r} returned no hits"
    if empty and (total != 0 or items):
        return "nonexistent query returned hits"
    return None


def _search_once(opener, url, case, *, proxy, timeout):
    """One request: (result fields, whether another attempt could help)."""
    req = Request(url, headers={"Origin": ORIGIN, "Cache-Control": "no-cache", "User-Agent": USER_AGENT})
    started = time.monotonic()
    result, transient = {}, False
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
            result.update(total=body.get("total") if isinstance(body, dict) else None, error=problem)
    except HTTPError as exc:
        with exc:
            result.update(status=exc.code, request_id=exc.headers.get("X-Request-ID"),
                          error=f"HTTP {exc.code}")
        transient = exc.code >= 500
    except ValueError as exc:
        result.update(error=exc.__class__.__name__)
    except (URLError, TimeoutError, OSError) as exc:
        result.update(error=exc.__class__.__name__)
        transient = True
    result["seconds"] = round(time.monotonic() - started, 3)
    if not result.get("error") and result["seconds"] > MAX_SECONDS:
        result["error"] = f"slower than {MAX_SECONDS} s"
        transient = True
    return result, transient


def check_page(opener, base_url, timeout):
    """The rendered search page: it answers 200 even when its search failed."""
    url = base_url.rstrip("/") + "/?" + urlencode(
        {"q": "watsonx", "type": "mcp_server", "probe": uuid.uuid4().hex})
    try:
        with opener.open(Request(url, headers={"User-Agent": USER_AGENT}), timeout=timeout) as response:
            html = response.read(5_000_000).decode("utf-8", "replace")
            if response.status != 200:
                return f"HTTP {response.status}"
            return "page shows 'Search unavailable'" if "Search unavailable" in html else None
    except HTTPError as exc:
        with exc:
            return f"HTTP {exc.code}"
    except (URLError, TimeoutError, OSError) as exc:
        return exc.__class__.__name__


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
                          headers={"Cache-Control": "no-cache", "User-Agent": USER_AGENT})
        for attempt in range(1, ATTEMPTS + 1):
            try:
                with opener.open(version, timeout=timeout) as response:
                    actual = json.loads(response.read(4096)).get("build_commit")
                    if response.status != 200 or actual != expected_revision:
                        print(json.dumps({"error": "version mismatch", "expected": expected_revision,
                                          "actual": actual}))
                        return 1
                break
            except (HTTPError, URLError, TimeoutError, ValueError, OSError, AttributeError) as exc:
                code = getattr(exc, "code", None)
                print(json.dumps({"error": "version unavailable", "attempt": attempt,
                                  "reason": f"HTTP {code}" if code else exc.__class__.__name__}), flush=True)
                if attempt == ATTEMPTS or (code and code < 500):
                    return 1
                time.sleep(RETRY_PAUSE)
    endpoint = "/api/search" if proxy else "/catalog/search"
    failed = False
    for case in CASES:
        query, entity_type, _, _ = case
        params = dict(q=query, limit=10, page=1,
                      with_rag="false", include_pending="true", mode="keyword", probe=uuid.uuid4().hex)
        if entity_type:
            params["type"] = entity_type
        url = base_url.rstrip("/") + endpoint + "?" + urlencode(params)
        for attempt in range(1, ATTEMPTS + 1):
            result, transient = _search_once(opener, url, case, proxy=proxy, timeout=timeout)
            print(json.dumps({"query": query, "type": entity_type, "attempt": attempt, **result}), flush=True)
            if not (result.get("error") and transient and attempt < ATTEMPTS):
                break
            time.sleep(RETRY_PAUSE)
        if result.get("error"):
            failed = True
    if proxy:
        problem = check_page(opener, base_url, timeout)
        print(json.dumps({"page": "/?q=watsonx&type=mcp_server", "error": problem}), flush=True)
        failed = failed or problem is not None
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
