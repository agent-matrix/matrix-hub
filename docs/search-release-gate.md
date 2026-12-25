# Search-aware OCI release gate

## What happened in December 2026

The Oracle deploy of 25 December (run 51795352680) was green, but it had pulled `latest`, which was still the image of 9 May, and skipped the database migration. That Hub searches with `lower(column) LIKE`, which cannot use the trigram indexes. On about 445,000 entries it reads the whole table for a rare or multi-word search, and the API's 3 s statement timeout then cancels the query.

Evidence for the timeout (SQLSTATE 57014) rather than a missing column (42703):

- The same request (`watsonx`, `mcp_server`) returned 500 and, seconds later, 200 with results, both after about 3.5 s. A missing column fails every time.
- The database check of the same morning lists every column that the May image reads, including `manifest_blob_ref`.
- The May image, run against a local database of the same shape and size with the limit scaled to that machine, gives production's pattern: `github` works, while `watsonx`, `github mcp`, `docling mcp` and a search without matches return 500 without CORS headers, all with `QueryCanceled` in the log.

The SQL error in the production log itself has not been read. The deploy prints its kind before it stops the old Hub. Deploy logs are public, so they show only kinds of error, never log lines.

## Deploying a release

1. **Merge to `master`.**
2. **Make sure the database can be restored** (next section).
3. **Deploy.** Actions → "Deploy to Oracle Cloud" → Run workflow → Run workflow. There is nothing to fill in: it deploys the newest commit of `master` and builds its Docker image first if that does not exist yet, which takes about five minutes.

Publishing a GitHub release builds and deploys that release. The search backend comes from the repository variable `SEARCH_LEXICAL_BACKEND` (default `none`).

While the old Hub keeps serving, the deploy verifies the image's commit, checks the bundled gateway, migrates the Hub's tables and checks the schema and the search indexes. Any failure ends the deploy there. It then starts the new container and searches through the origin and the public API. Each search must be correct and answer within 2.5 s, with up to four attempts for a cold cache. The MCP gateway must answer on port 4444 if it did before the deploy. If any of these fails, the old container is started again. The website's search API and its rendered search page are checked last; a failure there marks the run as failed but leaves a healthy Hub in place.

## Database recovery

The Hub's migration only adds: five nullable columns, two indexes and the tables `mcp_endpoint`, `catalog_sync_state` and `alembic_version_hub`. It rewrites and deletes no row, and it took 1.4 s on 445,665 rows locally. The May image kept working on the migrated database, so going back to it needs no database change.

- **Before:** in the Aiven console, open the service's Backups page and note the time of the newest backup, and check that the disk has room. The service switches to read-only when the disk is nearly full; the migration then fails and the old Hub keeps running.
- **If a query is slow or an index is missing:** `scripts/repair_db.py --dry-run` shows what it would do. Build indexes concurrently, one at a time.
- **If data is damaged:** restore the Aiven backup into a new service, compare it, then change the `AIVEN_DATABASE_URL` secret and deploy again. The catalog's rows can also be imported again from agent-matrix/catalog.
- **Never** mark the schema as migrated (`alembic stamp`) instead of migrating it.

## The MCP gateway

The gateway shares this database and migrates its own tables when it starts, so the image carries the gateway that already runs in production, copied from that image by digest. Do not delete the tag `sha-d3ccb80` from Docker Hub while the Dockerfile refers to it.

**In production the gateway cannot start (found on 25 December 2026).** The shared table `alembic_version` holds the Hub's old revision `9c4a1f7b3d2e`, written before the Hub had a version table of its own. The gateway stops with `Can't locate revision`, and supervisor kept restarting it. The deploy now leaves it switched off and deploys the Hub; it refuses only if the running gateway does work. To bring it back: take a backup, set a strong admin password and secrets (port 4444 would otherwise open with the defaults), check that the gateway's tables match its revision `w7x8y9z0a1b2`, and only then correct the marker.

Upgrade the gateway in a release of its own. v1.0.7 refuses secrets shorter than 32 characters, and supervisor would restart it over and over on this small server. With longer secrets it migrates its tables, after which the previous gateway cannot start (`Can't locate revision`). So first replace the short secrets, taking into account that credentials already stored with the old encryption secret can no longer be read, then take a backup, then deploy with `allow_gateway_migration` on.

## The server

The Oracle VM has 952 MB of memory and no swap, and about 180 MB were free during the last deploy. The checks before the switch run one after another and need less than 90 MB each. Do not run an import or another container during a deploy.

## Reading a failure

Database errors are answered with 503, a request ID and a reason: `QueryTimeout` (57014), `SchemaNotReady` (42703) or `DatabaseError`. The log line `catalog.search db failure` carries the same ID and the SQLSTATE. Do not raise the timeout to hide a slow query, and do not turn a failure into an empty result.
