"""Optional cross-repository replay with the actual LM-016 SQL and LM-015 fixture."""

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.services.catalog_evidence import _LOOKUP, _project


@pytest.mark.skipif(not os.getenv("LM_DB_ROOT"), reason="requires the pinned LM-016 checkout")
def test_approved_projection(tmp_path):
    root = Path(os.environ["LM_DB_ROOT"])
    script = (root / "scripts/reconcile_snapshot.sql").read_text()
    binding = (Path(__file__).parents[1] / "scripts/catalog_evidence_binding.sql").read_text()
    batch = json.loads((root / "tests/fixtures/lm_catalog.json").read_text())
    rows = json.dumps(batch).replace("'", "''")
    # Compile only these fixed, synthetic IDs. Production uses bound parameters.
    query = str(
        _LOOKUP.params(ids=["1.0.0", "2.0.0"]).compile(compile_kwargs={"literal_binds": True})
    )
    statements = [
        "BEGIN;",
        script,
        binding,
        f"""
        SELECT lm_catalog.stage(repeat('a',40), now(), '{rows}'::jsonb,3,3,50000);
        SELECT lm_catalog.publish(repeat('a',40),NULL);
        INSERT INTO lm_catalog.entity_binding
            SELECT revision,version,repeat('b',64),publisher,product_id,version,transport,artifact_digest
            FROM lm_catalog.visible_release WHERE product_id='weather';
        INSERT INTO lm_catalog.proof(ref,release_id,verdict,checked_at,expires_at,
                                    consent_until,runtime,independent,publication_approved)
            SELECT 'proof:1.0.0', id,'pass',now()-interval '2 days',now()+interval '1 day',
                   now()+interval '2 days','python-3.12',true,true
            FROM lm_catalog.release WHERE product_id='weather' AND version='1.0.0';
    """,
    ]
    transitions = [
        ("verified", "SELECT 1;"),
        ("failed", "UPDATE lm_catalog.proof SET verdict='fail';"),
        ("stale", "UPDATE lm_catalog.proof SET expires_at=now()-interval '1 day';"),
        ("untested", "UPDATE lm_catalog.proof SET withdrawn=true;"),
    ]
    for expected, sql in transitions:
        statements.extend(
            [
                sql,
                f"SELECT '{expected}=' || encode(convert_to(json_agg(t ORDER BY version)::text,'UTF8'),'hex') AS replay FROM ({query}) t;",
            ]
        )
    statements.append("ROLLBACK;")
    data = tmp_path / "cluster"
    subprocess.run(
        [
            "initdb",
            "-D",
            str(data),
            "--no-locale",
            "-E",
            "UTF8",
            "--auth-host=reject",
            "--auth-local=reject",
        ],
        check=True,
        timeout=60,
    )
    # Single-user PostgreSQL accepts commands on stdin and opens no sockets.
    commands = (
        "\n\n".join("\n".join(line for line in s.splitlines() if line.strip()) for s in statements)
        + "\n\n"
    )
    result = subprocess.run(
        ["postgres", "--single", "-j", "-D", str(data), "postgres"],
        input=commands,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert "ERROR:" not in result.stderr, result.stderr
    for status, _ in transitions:
        encoded = result.stdout.split(f'replay = "{status}=')[1].split('"')[0]
        old, new = json.loads(bytes.fromhex(encoded))
        now = datetime.now(timezone.utc)
        assert _project(old, now).status == status
        assert _project(new, now).status == "untested"
        assert old["artifact_digest"] != new["artifact_digest"]
