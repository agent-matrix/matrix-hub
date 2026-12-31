# Release evidence on catalog reads

`CATALOG_EVIDENCE_ENABLED` defaults to false. With the switch off, the Hub
does no projection queries, keeps its old response fields and uses the
existing search cache. An enabled Hub adds `evidence` to each search, catalog
list and entity detail result. These responses use `Cache-Control: no-store`.
Clients should discard previous badges on a failed or missing read.

The evidence object has a `status`, an optional `release` (publisher, product_id,
version, transport, artifact_digest), and optional checked_at, expires_at,
runtime and proof_ref. The proof reference is an opaque public identifier.
Only `verified` within the time window describes a passing test for that
specific release and runtime. It grants no permission to install or execute.

- `failed` records a failed test. `uncertain` records an inconclusive one.
- `stale` covers an out-of-window observation.
- `untested` includes unbound rows and cases where approval or consent is absent.
- `unavailable` means the evidence lookup failed or was ambiguous or malformed.
  Catalog results remain usable. A failed search itself returns a structured
  error. A successful search with no matches returns 200 with an empty list.

## Trust boundary

For disposable integration only, prepare the LM-016 schema and then
`scripts/catalog_evidence_binding.sql`. A separate trusted importer must
check each public, catalog-origin MCP server's manifest hash against the Hub
populator and its artifact digest against the reviewed release before inserting
one binding per Hub UID and snapshot. These hashes cover different inputs.
An unpopulated table is safe. The reader needs SELECT on the binding table and
`lm_catalog.visible_release` only. Do not grant the reader write privileges or
populate from search hits, client input or names.

Search collapses aliases only for complete matching release keys, keeping
the highest ranked hit. List pagination still counts Hub rows. No release
approval, migration, production importer or deployment runs on startup.

## Reproduce

Run `python -m pytest -q tests/test_catalog_evidence_projection.py` with
the development dependencies. For the SQL replay put unprivileged PostgreSQL
16 binaries on PATH, point `LM_DB_ROOT` at a reviewed matrixhub-db checkout
(`ee084992653f422590ecba3312047233d60d4ded`) and run
`python -m pytest -q tests/test_catalog_evidence_postgres.py`. The latter
uses a temporary single-user database and the checkout's three synthetic
releases. It executes SQL from that checkout. No network service is needed.
Disable the flag and restart to remove projections. No search reindex is needed.
