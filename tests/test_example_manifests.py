import json
from pathlib import Path

from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text())


def test_example_indexes_reference_existing_manifests() -> None:
    for index_name in ("index.json", "local_index.json"):
        index = _load_json(EXAMPLES / index_name)
        manifests = index.get("manifests")
        assert isinstance(manifests, list)
        assert manifests
        assert len(manifests) == len(set(manifests))
        for manifest_ref in manifests:
            assert isinstance(manifest_ref, str)
            assert (ROOT / manifest_ref).is_file()


def test_xquik_manifest_matches_mcp_schema() -> None:
    schema = _load_json(ROOT / "schemas" / "mcp-server.manifest.schema.json")
    manifest = _load_json(EXAMPLES / "manifests" / "xquik.mcp-server.manifest.json")
    Draft202012Validator(schema).validate(manifest)
    assert manifest["version"] == "2.5.4"
    assert manifest["mcp_registration"]["server"]["transport"] == "HTTP"
    assert manifest["endpoints"]["mcp"] == "https://xquik.com/mcp"
    assert any("x-api-key" in example for example in manifest["examples"])
