"""Regression tests for the actual OCI deploy shell, with a stateful fake docker.

No Docker daemon, SSH connection, or production database is used.
"""
from pathlib import Path
import json
import subprocess
import sys
import textwrap

import pytest


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/deploy.yml"

FAKE_DOCKER = r"""
import json
import os
from pathlib import Path
import sys

state_file = Path(os.environ["FAKE_DOCKER_STATE"])
scenario = os.environ["FAKE_DOCKER_SCENARIO"]
state = json.loads(state_file.read_text())
op, *args = sys.argv[1:]


def save():
    state_file.write_text(json.dumps(state))


def resolve(value):
    for cid, item in state.items():
        if value in (cid, item["name"]):
            return cid
    sys.exit(12)


if op == "ps":
    if scenario == "list_failure":
        sys.exit(6)
    print("\n".join(item["name"] for item in state.values()))
elif op == "inspect":
    cid = resolve(args[-1])
    fmt = args[args.index("--format") + 1]
    print(cid if fmt == "{{.Id}}" else "/" + state[cid]["name"])
elif op == "rm":
    cid = resolve(args[-1])
    if scenario == "stale_removal_failure" and cid == "stale":
        sys.exit(7)
    del state[cid]
    save()
elif op == "stop":
    cid = resolve(args[-1])
    state[cid]["running"] = False
    save()
    if scenario == "stop_failure":
        sys.exit(11)
elif op == "rename":
    cid = resolve(args[-2])
    if scenario == "rename_failure" and args[-1] == "matrix-hub-previous":
        sys.exit(8)
    if any(item["name"] == args[-1] for item in state.values()):
        sys.exit(9)
    state[cid]["name"] = args[-1]
    save()
elif op == "create":
    if scenario == "create_failure":
        sys.exit(10)
    name = args[args.index("--name") + 1]
    if scenario == "unexpected_replacement":
        state["operator"] = {"name": name, "running": True}
        save()
        sys.exit(10)
    if any(item["name"] == name for item in state.values()):
        sys.exit(10)
    state["new"] = {"name": name, "running": False}
    save()
    print("new")
elif op == "start":
    cid = resolve(args[-1])
    if cid == "new" and scenario == "start_failure":
        sys.exit(13)
    state[cid]["running"] = True
    save()
elif op == "run":
    if "/app/scripts/check_gateway_compat.py" in args and scenario.startswith("foreign_revision"):
        sys.exit(3)
    if "/app/scripts/check_gateway_compat.py" in args and scenario == "gateway_refused":
        sys.exit(2)
elif op == "logs":
    print("sqlalchemy.exc.QueryCanceled postgresql://user:secret@db/x sqlstate=57014")
    print("Authorization: Bearer secretCredentialError query=secretQueryException")
    print("https://fixture.invalid/secretUrlError sqlstate=AB123 sqlstate=570149")
    print("exited: secret-name (exit status 1)")
    print("exited: gateway (exit status 126; not expected)")
elif op == "exec":
    if any(":4444" in a for a in args):
        if scenario == "gateway_slow_then_broken" and args[0] == "original":
            state["original"]["probes"] = state["original"].get("probes", 0) + 1
            save()
            sys.exit(28 if state["original"]["probes"] < 3 else 0)
        if scenario == "gateway_slow_then_broken":
            sys.exit(28)
        sys.exit(1 if scenario in ("gateway_always_down", "foreign_revision_down") or (scenario == "gateway_broken" and args[0] == "new") else 0)
    if scenario == "local_search_failure" and "--insecure-loopback" in args:
        sys.exit(14)
    if scenario == "public_search_failure" and "--insecure-loopback" not in args:
        sys.exit(15)
else:
    raise AssertionError((op, args))
"""


def _deploy_fragments():
    source = WORKFLOW.read_text()
    rollback_start = source.index('          PREVIOUS="${CONTAINER}-previous"')
    rollback_end = source.index('          for name in "${LEGACY_NAMES[@]}";', rollback_start)
    create_start = source.index('          echo "=== Starting ${CONTAINER}', rollback_end)
    create_end = source.index('          echo "=== Waiting for HTTPS /health ==="', create_start)
    canary_start = source.index('          echo "=== Search canaries (local origin) ==="')
    canary_end = source.index('          docker stats', canary_start)
    return (
        textwrap.dedent(source[rollback_start:rollback_end]),
        textwrap.dedent(source[create_start:create_end]),
        textwrap.dedent(source[canary_start:canary_end]),
    )


@pytest.mark.parametrize(
    ("scenario", "exit_code"),
    [
        ("health_failure", 3),
        ("local_search_failure", 14),
        ("public_search_failure", 15),
        ("rename_failure", 8),
        ("stale_removal_failure", 7),
        ("listing_failure", 6),
        ("stop_failure", 11),
        ("create_failure", 10),
        ("start_failure", 13),
        ("healthy", 0),
        ("gateway_broken", 1),
        ("gateway_always_down", 0),
        ("gateway_slow_then_broken", 1),
        ("foreign_revision_down", 0),
        ("foreign_revision_up", 1),
        ("gateway_refused", 2),
        ("unexpected_replacement", 10),
        ("first_deploy", 0),
    ],
)
def test_deploy_rollback_preserves_identity(tmp_path, scenario, exit_code):
    rollback, create, canaries = _deploy_fragments()
    state = {} if scenario == "first_deploy" else {
        "original": {"name": "matrix-hub", "running": True}
    }
    if scenario == "stale_removal_failure":
        state["stale"] = {"name": "matrix-hub-previous", "running": False}
    state_file = tmp_path / "docker-state.json"
    state_file.write_text(json.dumps(state))
    fake = tmp_path / "docker"
    fake.write_text(f"#!{sys.executable}\n" + FAKE_DOCKER.lstrip())
    fake.chmod(0o755)
    # Execute the real stop/rename and create/start fragments. The intervening
    # volume/TLS setup is not part of this test, and the health result is
    # injected explicitly. The fake docker cannot call a real daemon.
    script = (
        "set -euo pipefail\n"
        "CONTAINER=matrix-hub MEM=900m CPUS=0.9 ENV_FILE=/fake TLS_DIR=/fake\n"
        "IMAGE=fixture TAG=test IMAGE_ID=fixture-image EXPECTED_REVISION=fixture-sha\n"
        + rollback + "\n" + create + "\n"
        + (canaries if scenario in ("healthy", "first_deploy", "gateway_broken", "gateway_always_down",
                                    "gateway_slow_then_broken", "foreign_revision_down",
                                    "local_search_failure",
                                    "public_search_failure") else "exit 3\n")
    )
    env = {
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "FAKE_DOCKER_STATE": str(state_file),
        "GATEWAY_TRIES": "2",
        "GATEWAY_PAUSE": "0",
        "FAKE_DOCKER_SCENARIO": "list_failure" if scenario == "listing_failure" else scenario,
    }
    result = subprocess.run(
        ["bash", "-c", script],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == exit_code, (result.stdout, result.stderr)
    final = json.loads(state_file.read_text())
    for private in ("secret", "AB123", "570149", "fixture.invalid"):
        assert private not in result.stdout
    if scenario in ("healthy", "first_deploy", "gateway_always_down", "foreign_revision_down"):
        assert final["new"] == {"name": "matrix-hub", "running": True}
        if scenario == "healthy":
            assert final["original"] == {"name": "matrix-hub-previous", "running": False}
    elif scenario == "unexpected_replacement":
        # Do not delete something a concurrent operator created. Report the
        # manual recovery requirement and leave the known original intact.
        assert "unexpected canonical container" in result.stdout
        assert final["operator"] == {"name": "matrix-hub", "running": True}
        assert final["original"] == {"name": "matrix-hub-previous", "running": False}
    else:
        final["original"].pop("probes", None)
        assert final["original"] == {"name": "matrix-hub", "running": True}
        assert "new" not in final
        if scenario in ("local_search_failure", "public_search_failure"):
            # the failed replacement's log is gone afterwards: its reason is kept
            kinds = result.stdout.split("failed replacement's log")[1]
            assert "sqlstate=57014" in kinds and "QueryCanceled" in kinds and "exited: gateway" in kinds
        if scenario == "stale_removal_failure":
            assert final["stale"] == {"name": "matrix-hub-previous", "running": False}
