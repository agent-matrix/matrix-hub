#!/usr/bin/env python3
"""
scripts/populate_aiven_from_catalog.py

Populate matrix-hub's `entity` table directly from
https://github.com/agent-matrix/catalog without going through the Hub.

Usage
-----
    AIVEN_URL='postgresql://avnadmin:PW@HOST:PORT/defaultdb?sslmode=require' \
      python3 scripts/populate_aiven_from_catalog.py

    # Or read from .env (DATABASE_URL_PRIMARY by default):
    python3 scripts/populate_aiven_from_catalog.py

Knobs
-----
    AIVEN_URL                  full libpq/SQLAlchemy URL  (preferred)
    DATABASE_URL_PRIMARY       same, picked up if AIVEN_URL absent
    DATABASE_URL               final fallback
    CATALOG_INDEX_URL          default agent-matrix/catalog index
    CATALOG_RAW_BASE           default agent-matrix/catalog raw base
    INCLUDE_STATUSES           comma list, default "active"  (try "active,deprecated")
    LIMIT                      cap items processed (default 0 = no cap)
    WORKERS                    parallel manifest fetchers (default 16)
    DRY_RUN=1                  fetch + transform but do not write to DB
    QUIET=1                    only print summary + errors

Freshness (when migration b7e3d1f04a6c has added the columns)
---------
* Items whose uid is not in the database yet are fetched first, so a run
  that hits the workflow timeout still adds the new entries.
* first_seen_at is set once per logical entity (all versions/transports)
  and never changed by re-imports; content_updated_at moves only when the
  manifest content hash changes.
* catalog_sync_state records the run. last_success_at advances only for a
  complete run: no LIMIT, no DRY_RUN, no fetch failures, no failed batch.
Without the columns the script behaves as before.

Credentials policy
------------------
Never embeds secrets. Reads them from env or .env. Refuses to print the
password in any URL.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

INDEX_URL = os.environ.get(
    "CATALOG_INDEX_URL",
    "https://raw.githubusercontent.com/agent-matrix/catalog/main/index.json",
)
RAW_BASE = os.environ.get(
    "CATALOG_RAW_BASE",
    "https://raw.githubusercontent.com/agent-matrix/catalog/main/",
).rstrip("/") + "/"
INCLUDE = {s.strip() for s in os.environ.get("INCLUDE_STATUSES", "active").split(",") if s.strip()}
LIMIT = int(os.environ.get("LIMIT", "0") or "0")
WORKERS = int(os.environ.get("WORKERS", "16") or "16")
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"
QUIET = os.environ.get("QUIET", "0") == "1"
ENV_FILE = os.environ.get("ENV_FILE", ".env")
URL_VAR = os.environ.get("URL_VAR", "DATABASE_URL_PRIMARY")
# Name recorded in catalog_sync_state, when the index is read from a clone.
SOURCE = os.environ.get("CATALOG_SOURCE") or INDEX_URL
# Fill the freshness columns of older rows and stop, without importing.
BACKFILL_ONLY = os.environ.get("BACKFILL_ONLY", "0") == "1"
# The backfill stops when the database has grown by more than this (Aiven makes
# the service read-only when its disk is nearly full). A later run continues.
BACKFILL_MAX_GROWTH_MB = int(os.environ.get("BACKFILL_MAX_GROWTH_MB", "250") or "250")
# More failed manifest downloads than this share makes the run fail.
MAX_FETCH_FAILURE_RATIO = 0.01
BATCH = 200
CHUNK = 2000            # downloads queued at a time
RECONNECTS = 4
RECONNECT_WAIT_S = 5.0  # doubles on every attempt


# Keep equal to src/utils/entity_identity.py (this file is downloaded and run
# on its own, so it cannot import it; tests compare both).
_SUFFIX = re.compile(r"(\.(stdio|sse|http|streamable-?http|websocket))?\.[0-9a-f]{10}$")
_VOLATILE = ("harvest", "_source_synced_at")


def entity_key(entity_type: str, entity_id: str) -> str:
    base = (entity_id or "").strip().lower()
    if ":" in base:
        base = base.split(":", 1)[1]
    base = base.split("@", 1)[0]
    base = _SUFFIX.sub("", base) or base
    return f"{(entity_type or '').strip().lower()}:{base}"


def content_hash(manifest: dict) -> str:
    stable = {k: v for k, v in (manifest or {}).items() if k not in _VOLATILE}
    blob = json.dumps(stable, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def new_first(items: list, existing_uids: set) -> list:
    """Stable order with items missing from the database first."""
    return sorted(items, key=lambda it: _uid(it) in existing_uids)


def _uid(item: dict) -> str:
    uid = item.get("id") or ""
    if "@" not in uid and item.get("version"):
        uid = f"{uid}@{item['version']}"
    return uid


def run_status(*, errors: int, fetch_failures: int, limited: bool) -> str:
    """ok only for a complete run; ok is what advances last_success_at."""
    return "ok" if not (errors or fetch_failures or limited) else "partial"


def _color(code, s): return f"\033[{code}m{s}\033[0m" if sys.stderr.isatty() else s
def info(m):  not QUIET and print(f"  {m}", file=sys.stderr)
def ok(m):    not QUIET and print(f"  {_color('32','✓')} {m}", file=sys.stderr)
def warn(m):  print(f"  {_color('33','!')} {m}", file=sys.stderr)
def bad(m):   print(f"  {_color('31','✗')} {m}", file=sys.stderr)
def step(m):
    if not QUIET:
        print(f"\n\033[1m▶ {m}\033[0m", file=sys.stderr)
        print("-" * 72, file=sys.stderr)


def mask_url(u: str) -> str:
    return re.sub(r"(://[^:]+:)[^@]+(@)", r"\1***\2", u)


def resolve_url() -> str:
    for k in ("AIVEN_URL", URL_VAR, "DATABASE_URL"):
        v = os.environ.get(k)
        if v:
            info(f"using credential from env: {k}")
            return v
    p = Path(ENV_FILE)
    if p.is_file():
        for line in p.read_text(errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() in {URL_VAR, "AIVEN_URL", "DATABASE_URL"} and v:
                info(f"using credential from {ENV_FILE}: {k}")
                return v.strip().strip('"').strip("'")
    bad(f"no DB URL found. Set AIVEN_URL or {URL_VAR} in env or {ENV_FILE}.")
    sys.exit(1)


def to_libpq(u: str) -> str:
    u = re.sub(r"^postgresql\+(psycopg|asyncpg)://", "postgresql://", u)
    u = re.sub(r"^postgres://", "postgresql://", u)
    return u


def http_get_bytes(url: str, timeout: int = 30, attempts: int = 5) -> bytes:
    """GET with back-off on 429 and 5xx, which GitHub answers to large imports."""
    req = urllib.request.Request(url, headers={"User-Agent": "matrix-hub-populator/1.0"})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if attempt == attempts or not (e.code == 429 or e.code >= 500):
                raise
            after = (e.headers or {}).get("Retry-After") or ""
            time.sleep(min(60, int(after) if after.isdigit() else 2 ** attempt))
    raise AssertionError("unreachable")


def http_get_json(url: str, timeout: int = 30) -> Any:
    return json.loads(http_get_bytes(url, timeout))


def load_catalog_index(url: str, timeout: int = 60, retries: int = 3, fetch=http_get_bytes) -> dict:
    """Fetch the catalog index, following shards when it is sharded.

    Since the registry outgrew GitHub's 100 MB file limit, index.json may be
    a header (`"format": "matrixhub-catalog-index/2"`) that lists shard files
    (`index/<type>-<hex>.json`) with their sha256. The shards are fetched
    relative to the index URL and verified; a mismatch (the raw CDN briefly
    serving files from two commits) is retried, then fails the run instead of
    importing a mix. The old single-file format is returned unchanged.
    """
    last = None
    for attempt in range(1, retries + 1):
        top = json.loads(fetch(url, timeout))
        if not isinstance(top.get("shards"), list):
            return top
        base = url.rsplit("/", 1)[0] + "/"
        items: list = []
        manifests: list = []
        try:
            for s in top["shards"]:
                raw = fetch(urllib.parse.urljoin(base, s["path"]), timeout)
                if s.get("sha256") and hashlib.sha256(raw).hexdigest() != s["sha256"]:
                    raise ValueError(f"checksum mismatch for {s['path']}")
                shard = json.loads(raw)
                items.extend(shard.get("items") or [])
                manifests.extend(shard.get("manifests") or [])
        except ValueError as e:
            last = e
            warn(f"{e} (attempt {attempt}/{retries}); retrying")
            time.sleep(min(60, 20 * attempt))
            continue
        idx = {k: v for k, v in top.items() if k not in ("shards", "format")}
        idx["items"], idx["manifests"] = items, manifests
        return idx
    raise RuntimeError(f"catalog index shards stayed inconsistent: {last}")


def transform(item: dict, manifest: dict) -> dict | None:
    try:
        uid = _uid(item)
        if not item.get("id"):
            raise KeyError("id")
        etype = item.get("type") or manifest.get("type") or "mcp_server"
        if etype not in ("agent", "tool", "mcp_server"):
            return None

        name = manifest.get("title") or item.get("name") or item["id"]
        version = item.get("version") or manifest.get("version") or "0.0.0"
        summary = manifest.get("title")
        description = manifest.get("description")

        links = manifest.get("links") or {}
        license_ = links.get("license") or manifest.get("license")
        homepage = links.get("homepage") or manifest.get("homepage")
        source_url = links.get("source") or links.get("repository") or manifest.get("source_url")

        capabilities = manifest.get("capabilities") or []
        frameworks = manifest.get("frameworks") or []
        providers = manifest.get("providers") or []

        mcp_reg = manifest.get("mcp_registration") or {}
        if not mcp_reg and manifest.get("remotes"):
            mcp_reg = {"server": {"remotes": manifest["remotes"]}}

        release_ts_raw = (manifest.get("provenance") or {}).get("published_at")
        try:
            release_ts = (
                datetime.fromisoformat(release_ts_raw.replace("Z", "+00:00"))
                if release_ts_raw else None
            )
        except Exception:
            release_ts = None

        return dict(
            uid=uid,
            type=etype,
            name=name[:200],
            version=str(version)[:64],
            summary=(summary or "")[:1024] or None,
            description=description,
            license=license_,
            homepage=homepage,
            source_url=source_url,
            tenant_id="public",
            capabilities=json.dumps(capabilities),
            frameworks=json.dumps(frameworks),
            providers=json.dumps(providers),
            quality_score=0.0,
            release_ts=release_ts,
            mcp_registration=json.dumps(mcp_reg) if mcp_reg else None,
            entity_key=entity_key(etype, item["id"]),
            content_hash=content_hash(manifest),
        )
    except Exception as e:
        warn(f"transform failed for {item.get('id')!r}: {e}")
        return None


STATE_SQL = """
INSERT INTO catalog_sync_state
  (source, last_attempt_at, last_status, last_error, stats, last_success_at, index_generated_at)
VALUES (%(source)s::varchar, now(), %(status)s::varchar, %(error)s::text, %(stats)s::json,
        CASE WHEN %(status)s::varchar = 'ok' THEN now() END,
        CASE WHEN %(status)s::varchar = 'ok' THEN %(generated)s::varchar END)
ON CONFLICT (source) DO UPDATE SET
  last_attempt_at    = EXCLUDED.last_attempt_at,
  last_status        = EXCLUDED.last_status,
  last_error         = EXCLUDED.last_error,
  stats              = EXCLUDED.stats,
  last_success_at    = COALESCE(EXCLUDED.last_success_at, catalog_sync_state.last_success_at),
  index_generated_at = COALESCE(EXCLUDED.index_generated_at, catalog_sync_state.index_generated_at);
"""


def record_state(conn, status: str, generated, stats: dict) -> None:
    """Record this run; only status 'ok' moves last_success_at."""
    error = None if status == "ok" else (
        f"{stats.get('fetch_failures', 0)} fetch failure(s), {stats.get('errors', 0)} row error(s)"
        + (f", LIMIT={LIMIT}" if LIMIT > 0 else ""))
    try:
        with conn.cursor() as cur:
            cur.execute(STATE_SQL, dict(source=f"populator:{SOURCE}", status=status, error=error,
                                        stats=json.dumps(stats), generated=generated))
        conn.commit()
    except Exception as e:
        conn.rollback()
        warn(f"could not record catalog_sync_state: {e}")


class Database:
    """The import connection, reopened when the server drops it."""

    def __init__(self, url: str):
        self.url = url
        self.conn = None

    def connect(self):
        import psycopg

        self.close()
        self.conn = psycopg.connect(self.url, connect_timeout=15)
        return self.conn

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def run(self, work):
        """work(conn), again on a new connection if this one was lost.

        `work` must be safe to repeat; every caller commits as its last step.
        """
        import psycopg

        for attempt in range(RECONNECTS + 1):
            try:
                return work(self.conn or self.connect())
            except psycopg.OperationalError as e:
                self.close()
                if attempt == RECONNECTS:
                    raise
                wait = RECONNECT_WAIT_S * 2 ** attempt
                warn(f"database connection lost ({str(e).strip()[:120]}); retrying in {wait:.0f}s")
                time.sleep(wait)


# Same rules as entity_key(): strip a "type:" prefix and "@version", then an
# optional ".<transport>" and the 10-hex-digit suffix.
KEY_SQL = r"""lower(type) || ':' || regexp_replace(
    split_part(regexp_replace(lower(uid), '^[a-z_]+:', ''), '@', 1),
    '(\.(stdio|sse|http|streamable-?http|websocket))?\.[0-9a-f]{10}$', '')"""


def backfill_freshness(db: Database, batch: int = 5000, vacuum_every: int = 5) -> tuple[int, bool]:
    """Fill entity_key, first_seen_at, content_updated_at and origin of rows
    that predate those columns. Returns (rows filled, finished).

    Each batch is one UPDATE and one commit, so readers are never blocked and
    an interrupted run continues where it stopped. VACUUM between batches lets
    the next ones reuse the space of the old row versions.
    """
    def prepare(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT EXISTS (SELECT 1 FROM entity WHERE entity_key IS NULL)")
            todo = cur.fetchone()[0]
            if todo:
                # The earliest import of any version, computed once.
                cur.execute("DROP TABLE IF EXISTS pg_temp.first_seen")
                cur.execute(f"""CREATE TEMP TABLE first_seen AS
                    SELECT key, min(seen) AS seen FROM (
                      SELECT {KEY_SQL} AS key, COALESCE(first_seen_at, created_at) AS seen FROM entity) e
                    GROUP BY key""")
                cur.execute("ALTER TABLE first_seen ADD PRIMARY KEY (key)")
            cur.execute("SELECT pg_database_size(current_database())")
            size = cur.fetchone()[0]
        conn.commit()
        return todo, size

    todo, start_size = db.run(prepare)
    if not todo:
        return 0, True
    info("filling first-seen data of rows imported before it was tracked")
    state = {"last": "", "conn": db.conn}

    def one_batch(conn):
        if conn is not state["conn"]:  # reconnected: the temporary table is gone
            prepare(conn)
            state["conn"] = conn
        with conn.cursor() as cur:
            cur.execute(f"""
                WITH part AS (
                  SELECT uid, {KEY_SQL} AS key FROM entity
                  WHERE uid > %s AND entity_key IS NULL ORDER BY uid LIMIT %s),
                filled AS (
                  UPDATE entity e SET entity_key = part.key,
                    first_seen_at = COALESCE(e.first_seen_at, f.seen, e.created_at),
                    content_updated_at = COALESCE(e.content_updated_at, e.created_at),
                    origin = COALESCE(e.origin, CASE WHEN e.uid NOT LIKE '%%:%%' OR e.source_url LIKE
                      '%%raw.githubusercontent.com/agent-matrix/catalog/%%' THEN 'catalog' END)
                  FROM part LEFT JOIN first_seen f ON f.key = part.key
                  WHERE e.uid = part.uid RETURNING e.uid)
                SELECT count(*), max(uid) FROM filled""", (state["last"], batch))
            n, last = cur.fetchone()
        conn.commit()
        return n, last

    def vacuum(conn):
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute("VACUUM entity")
                cur.execute("SELECT pg_database_size(current_database())")
                return cur.fetchone()[0]
        finally:
            if not conn.closed:
                conn.autocommit = False

    total = batches = 0
    while True:
        n, last = db.run(one_batch)
        if not n:
            break
        total += n
        batches += 1
        state["last"] = last
        if batches % vacuum_every == 0:
            size = db.run(vacuum)
            grown = (size - start_size) / 1e6
            info(f"  first-seen data: {total} rows, database {size / 1e6:.0f} MB ({grown:+.0f} MB)")
            if grown > BACKFILL_MAX_GROWTH_MB:
                bad(f"stopped: the database grew by {grown:.0f} MB "
                    f"(BACKFILL_MAX_GROWTH_MB={BACKFILL_MAX_GROWTH_MB}). Run again to continue.")
                return total, False
    db.run(vacuum)
    ok(f"first-seen data filled for {total} rows")
    return total, True


def main() -> int:
    step("0. Preflight")
    try:
        import psycopg
    except ImportError:
        bad("psycopg not installed. Install with:  pip install 'psycopg[binary]'")
        return 1

    if DRY_RUN:
        info("DRY_RUN=1 — no DB writes will be performed")
        if BACKFILL_ONLY:
            bad("BACKFILL_ONLY and DRY_RUN cannot be combined")
            return 1

    raw_url = resolve_url()
    libpq_url = to_libpq(raw_url)
    ok(f"target: {mask_url(libpq_url)}")

    step("1. Fetch catalog index")
    info(f"GET {INDEX_URL}")
    t0 = time.monotonic()
    idx = load_catalog_index(INDEX_URL, timeout=60)
    items = idx.get("items", [])
    counts = idx.get("counts", {})
    ok(f"index loaded in {time.monotonic() - t0:.1f}s — {counts}")

    selected = [it for it in items if it.get("status", "active") in INCLUDE]
    if LIMIT > 0:
        selected = selected[:LIMIT]
    ok(f"selected {len(selected)} items (statuses {sorted(INCLUDE)})")
    if not selected:
        warn("nothing to do — exiting")
        return 0

    step("2. Open DB")
    db = Database(libpq_url)
    if not DRY_RUN:
        def look(conn):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name = 'entity' AND column_name IN "
                    "('entity_key','first_seen_at','content_hash','content_updated_at','origin')"
                )
                fresh = cur.fetchone()[0] == 5
                cur.execute("SELECT to_regclass('catalog_sync_state') IS NOT NULL")
                has_state = bool(cur.fetchone()[0])
                cur.execute("SELECT uid FROM entity")
                uids = {row[0] for row in cur.fetchall()}
            conn.commit()
            return fresh, has_state, uids

        try:
            fresh, has_state, existing_uids = db.run(look)
        except psycopg.OperationalError as e:
            bad(f"could not connect: {e}")
            return 1
        ok("connected")
        if fresh:
            # Before the import: a new version of an old entry takes its
            # first-seen time from the rows filled here.
            _, finished = backfill_freshness(db)
            if BACKFILL_ONLY or not finished:
                return 0 if finished else 1
        elif BACKFILL_ONLY:
            bad("the freshness columns do not exist yet; deploy the Hub first")
            return 1
        selected = new_first(selected, existing_uids)
        missing = sum(1 for it in selected if _uid(it) not in existing_uids)
        ok(f"{missing} new item(s) first; freshness columns={'yes' if fresh else 'no'}")
    else:
        fresh = has_state = False

    step(f"3. Fetch manifests + UPSERT (workers={WORKERS})")
    UPSERT_SQL = """
INSERT INTO entity (
  uid, type, name, version, summary, description,
  license, homepage, source_url, tenant_id,
  capabilities, frameworks, providers,
  quality_score, release_ts, mcp_registration
)
VALUES (
  %(uid)s, %(type)s, %(name)s, %(version)s, %(summary)s, %(description)s,
  %(license)s, %(homepage)s, %(source_url)s, %(tenant_id)s,
  %(capabilities)s::jsonb, %(frameworks)s::jsonb, %(providers)s::jsonb,
  %(quality_score)s, %(release_ts)s, %(mcp_registration)s::jsonb
)
ON CONFLICT (uid) DO UPDATE SET
  type             = EXCLUDED.type,
  name             = EXCLUDED.name,
  version          = EXCLUDED.version,
  summary          = EXCLUDED.summary,
  description      = EXCLUDED.description,
  license          = EXCLUDED.license,
  homepage         = EXCLUDED.homepage,
  source_url       = EXCLUDED.source_url,
  capabilities     = EXCLUDED.capabilities,
  frameworks       = EXCLUDED.frameworks,
  providers        = EXCLUDED.providers,
  release_ts       = EXCLUDED.release_ts,
  mcp_registration = EXCLUDED.mcp_registration;
"""
    if fresh:
        # first_seen_at: earliest of any version of the same logical entity,
        # set on insert and kept on conflict. content_updated_at: moves only
        # when the content hash changes (a row without a hash predates
        # tracking and gets one without a bump).
        UPSERT_SQL = UPSERT_SQL.replace(
            "  quality_score, release_ts, mcp_registration\n)",
            "  quality_score, release_ts, mcp_registration,\n"
            "  entity_key, first_seen_at, content_hash, content_updated_at, origin\n)",
        ).replace(
            "  %(quality_score)s, %(release_ts)s, %(mcp_registration)s::jsonb\n)",
            "  %(quality_score)s, %(release_ts)s, %(mcp_registration)s::jsonb,\n"
            "  %(entity_key)s::varchar,\n"
            "  COALESCE((SELECT MIN(e.first_seen_at) FROM entity e\n"
            "            WHERE e.entity_key = %(entity_key)s::varchar), now()),\n"
            "  %(content_hash)s, now(), 'catalog'\n)",
        ).replace(
            "  mcp_registration = EXCLUDED.mcp_registration;",
            "  mcp_registration = EXCLUDED.mcp_registration,\n"
            "  entity_key       = EXCLUDED.entity_key,\n"
            "  first_seen_at    = COALESCE(entity.first_seen_at, EXCLUDED.first_seen_at),\n"
            "  content_updated_at = CASE\n"
            "    WHEN entity.content_hash IS NOT NULL AND entity.content_hash <> EXCLUDED.content_hash THEN now()\n"
            "    ELSE COALESCE(entity.content_updated_at, EXCLUDED.content_updated_at) END,\n"
            "  content_hash     = EXCLUDED.content_hash,\n"
            "  origin           = COALESCE(entity.origin, 'catalog')\n"
            # An unchanged entry is not written again: rewriting every row on
            # every import doubled the table until the disk filled up.
            "WHERE entity.first_seen_at IS NULL OR entity.entity_key IS NULL OR\n"
            "  (entity.content_hash, entity.type, entity.name, entity.version, entity.summary,\n"
            "   entity.description, entity.license, entity.homepage, entity.source_url)\n"
            "  IS DISTINCT FROM\n"
            "  (EXCLUDED.content_hash, EXCLUDED.type, EXCLUDED.name, EXCLUDED.version, EXCLUDED.summary,\n"
            "   EXCLUDED.description, EXCLUDED.license, EXCLUDED.homepage, EXCLUDED.source_url);",
        )
        for marker in ("entity_key, first_seen_at", "SELECT MIN(e.first_seen_at)",
                       "first_seen_at    = COALESCE(entity.first_seen_at", "IS DISTINCT FROM"):
            assert marker in UPSERT_SQL, "freshness upsert template drifted"

    inserts = updates = unchanged = skipped = errors = fetch_failures = 0
    started = time.monotonic()

    def fetch_one(it):
        path = it.get("manifest_path")
        if not path:
            return it, None, "no manifest_path"
        url = urllib.parse.urljoin(RAW_BASE, path)
        try:
            return it, http_get_json(url, timeout=30), None
        except Exception as e:
            return it, None, f"{type(e).__name__}: {e}"

    pending: list[dict] = []

    def write(conn):
        """One committed batch: (inserted, updated)."""
        with conn.cursor() as cur:
            uids = [row["uid"] for row in pending]
            cur.execute("SELECT uid FROM entity WHERE uid = ANY(%s);", (uids,))
            existing = {row[0] for row in cur.fetchall()}
            cur.executemany(UPSERT_SQL, pending)
            written = cur.rowcount
        conn.commit()
        new = len(set(uids) - existing)
        return new, max(0, written - new)

    def flush():
        nonlocal inserts, updates, unchanged, errors
        if not pending or DRY_RUN:
            pending.clear()
            return
        try:
            new, changed = db.run(write)
            inserts += new
            updates += changed
            unchanged += len(pending) - new - changed
        except (psycopg.OperationalError, psycopg.errors.ReadOnlySqlTransaction):
            raise  # nothing more can be written; see the handler below
        except Exception as e:
            db.conn.rollback()
            errors += len(pending)
            bad(f"batch UPSERT failed ({len(pending)} rows): {e}")
        finally:
            pending.clear()

    def results(pool):
        # Queue the downloads in chunks: with all of them queued, a run that
        # lost the database kept downloading for another 90 minutes.
        for i in range(0, len(selected), CHUNK):
            yield from as_completed([pool.submit(fetch_one, it) for it in selected[i:i + CHUNK]])

    fatal = None
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        done = 0
        for fut in results(pool):
            it, manifest, err = fut.result()
            done += 1
            if err:
                skipped += 1
                fetch_failures += 1
                if not QUIET and skipped <= 5:
                    warn(f"fetch failed {it.get('id')}: {err}")
            elif manifest is None:
                skipped += 1
            else:
                row = transform(it, manifest)
                if row is None:
                    skipped += 1
                else:
                    pending.append(row)
                    if len(pending) >= BATCH:
                        try:
                            flush()
                        except (psycopg.OperationalError, psycopg.errors.ReadOnlySqlTransaction) as e:
                            fatal = e
                            pool.shutdown(wait=False, cancel_futures=True)
                            break
            if done % 500 == 0:
                rate = done / (time.monotonic() - started)
                info(f"  progress: {done}/{len(selected)}  rate={rate:.0f}/s  inserts={inserts}  updates={updates}  unchanged={unchanged}  skipped={skipped}  errors={errors}")

    if fatal is None:
        try:
            flush()
        except (psycopg.OperationalError, psycopg.errors.ReadOnlySqlTransaction) as e:
            fatal = e
    if fatal is not None:
        bad(f"stopped: the database no longer accepts writes: {fatal}")
        bad(f"written before that: inserts={inserts} updates={updates}. Run again to continue.")
        db.close()
        return 1
    too_many_failures = fetch_failures > MAX_FETCH_FAILURE_RATIO * len(selected)

    step("4. Sanity")
    if not DRY_RUN:
        conn = db.conn or db.connect()
        # Bulk upserts leave the planner's statistics stale; with a large
        # import the API's catalog queries then pick slow plans and hit the
        # Hub's 3 s statement_timeout (HTTP 500 on 2026-12-21).
        if inserts or updates:
            try:
                with conn.cursor() as cur:
                    t0 = time.monotonic()
                    cur.execute("ANALYZE entity")
                conn.commit()
                ok(f"ANALYZE entity in {time.monotonic() - t0:.1f}s")
            except Exception as e:  # never fail an import over statistics
                conn.rollback()
                warn(f"ANALYZE entity failed: {e}")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 'entity='||(SELECT count(*) FROM entity)"
                "||', remote='||(SELECT count(*) FROM remote)"
                "||', embedding_chunk='||(SELECT count(*) FROM embedding_chunk);"
            )
            ok(f"row counts: {cur.fetchone()[0]}")
            cur.execute("SELECT type, count(*) FROM entity GROUP BY type ORDER BY 2 DESC;")
            for t, n in cur.fetchall():
                info(f"  {t}: {n}")
        status = run_status(errors=errors, fetch_failures=fetch_failures, limited=LIMIT > 0)
        if has_state:
            record_state(conn, status, idx.get("generated_at"), dict(
                selected=len(selected), inserts=inserts, updates=updates, unchanged=unchanged,
                skipped=skipped, fetch_failures=fetch_failures, errors=errors))
            ok(f"catalog_sync_state: {status}")
        conn.close()

    step("Summary")
    duration = time.monotonic() - started
    print(
        f"  selected = {len(selected)}\n"
        f"  inserts  = {inserts}\n"
        f"  updates  = {updates}\n"
        f"  unchanged= {unchanged}\n"
        f"  skipped  = {skipped}\n"
        f"  errors   = {errors}\n"
        f"  duration = {duration:.1f}s",
        file=sys.stderr,
    )
    if too_many_failures:
        bad(f"{fetch_failures} of {len(selected)} manifests could not be read; the import is incomplete")
    return 1 if errors or too_many_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
