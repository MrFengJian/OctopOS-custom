"""Offline tests for scripts/ci/seed_mobile_prototype.py (self-contained, no prototype HTML)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import httpx
import pytest


def _load_script() -> ModuleType:
    repo_root = Path(__file__).resolve().parents[3]
    script_path = repo_root / "scripts" / "ci" / "seed_mobile_prototype.py"
    spec = importlib.util.spec_from_file_location("seed_mobile_prototype", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def mod() -> ModuleType:
    return _load_script()


def test_embedded_data_and_avatars_complete(mod: ModuleType) -> None:
    assert not hasattr(mod, "parse_js_assignment")
    assert len(mod.PROTOTYPE_ROLES) == 9
    assert len(mod.PROTOTYPE_MARKET) == 5

    avatars = mod.decode_avatars()
    assert len(avatars) == 10
    for key, (blob, mime, filename) in avatars.items():
        assert blob.startswith(b"\xff\xd8\xff"), f"{key} not JPEG"
        assert mime == "image/jpeg"
        assert filename == f"{key}.jpg"


def test_roster_and_market_mappings_and_prompts(mod: ModuleType) -> None:
    roster, market = mod.build_plan()
    avatars = mod.decode_avatars()
    for item in [*roster, *market]:
        assert item["img_key"] in avatars

    assert sum(1 for r in roster if r["role_type"] == "expert") == 4
    assert sum(1 for r in roster if r["role_type"] == "assistant") == 5
    assert [r["name"] for r in roster if r["role_type"] == "expert"] == [
        "战略专家",
        "品牌专家",
        "拓客专家",
        "法律专家",
    ]
    for r in roster:
        assert len(r["tags"]) == 3
        assert r["description"]
        assert r["name"] in r["system_prompt"]
        assert r["description"] in r["system_prompt"]
        assert len(r["quick_prompts"]) == 6
        for qp in r["quick_prompts"]:
            assert qp["title"]["zh"]
            assert qp["prompt"]["zh"]
            assert qp["description"]["zh"]
        assert r["soul_md"] and r["agents_md"]
        assert r["scene"] in ("finance", "pr", "sales", "ai", None)
    by_id = {r["prototype_id"]: r for r in roster}
    assert by_id["legal"]["scene"] is None
    assert by_id["audio"]["person"] == ""
    assert by_id["music"]["person"] == "许先生"

    assert {m["prototype_id"]: m["scene"] for m in market} == {
        "finance": "finance",
        "pr": "pr",
        "keyaccount": "sales",
        "opinion": "ai",
        "board": "ai",
    }
    m_by_id = {m["prototype_id"]: m for m in market}
    assert m_by_id["finance"]["role_type"] == "expert"
    assert m_by_id["opinion"]["role_type"] == "assistant"
    assert m_by_id["board"]["role_type"] == "assistant"
    for m in market:
        assert m["published_slug"].startswith("mob-market-")
        assert len(m["tags"]) == 3
        assert len(m["quick_prompts"]) == 6
        assert m["system_prompt"] and m["description"]


def test_dry_run_cli_needs_no_prototype_file(
    mod: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Run inside an isolated empty directory with no Mock-index.html anywhere nearby.
    work_dir = tmp_path / "isolated-cwd"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)
    plan_file = tmp_path / "out-plan.json"

    rc = mod.main(["--dry-run", "--dump-plan", str(plan_file)])
    assert rc == 0
    saved = json.loads(plan_file.read_text(encoding="utf-8"))
    assert len(saved["roster"]) == 9
    assert len(saved["market"]) == 5
    assert len(saved["avatar_keys"]) == 10
    assert saved["avatar_dir"] is None
    # No avatar images written to disk by default.
    assert list(work_dir.iterdir()) == []
    assert not (tmp_path / "mobile_avatars").exists()
    out = capsys.readouterr().out
    assert "dry-run" in out and "战略专家" in out and "embedded portraits" in out


def test_dry_run_cli_optional_avatar_export(
    mod: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    avatar_dir = tmp_path / "exported-avatars"
    rc = mod.main(["--dry-run", "--avatar-dir", str(avatar_dir)])
    assert rc == 0
    exported = sorted(avatar_dir.glob("*.jpg"))
    assert len(exported) == 10
    for p in exported:
        assert p.read_bytes().startswith(b"\xff\xd8\xff")
    assert "exported 10 embedded images" in capsys.readouterr().out


def test_upload_avatar_retries_only_on_agent_busy(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/agents/mob-src-finance/avatar"
        calls["n"] += 1
        if calls["n"] <= 2:
            return httpx.Response(
                409,
                json={"error": {"code": "AGENT_BUSY", "message": "Agent 正忙。"}},
            )
        return httpx.Response(201, json={"icon_url": "/api/agents/mob-src-finance/avatar"})

    client = mod.SeedClient("http://127.0.0.1:9", busy_timeout=5.0)
    client.http.close()
    client.http = httpx.Client(
        base_url="http://127.0.0.1:9", transport=httpx.MockTransport(handler)
    )
    avatar = mod.decode_avatars()["finance"]
    client.upload_avatar("mob-src-finance", avatar)
    assert calls["n"] == 3
    client.http.close()


def test_upload_avatar_does_not_retry_name_conflict_409(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(409, json={"error": {"code": "AGENT_NAME_TAKEN", "message": "dup"}})

    client = mod.SeedClient("http://127.0.0.1:9", busy_timeout=30.0)
    client.http.close()
    client.http = httpx.Client(
        base_url="http://127.0.0.1:9", transport=httpx.MockTransport(handler)
    )
    avatar = mod.decode_avatars()["finance"]
    with pytest.raises(RuntimeError, match="AGENT_NAME_TAKEN"):
        client.upload_avatar("mob-src-finance", avatar)
    assert calls["n"] == 1
    client.http.close()


def test_upload_avatar_gives_up_after_busy_timeout(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error": {"code": "AGENT_BUSY", "message": "busy"}})

    client = mod.SeedClient("http://127.0.0.1:9", busy_timeout=0.0)
    client.http.close()
    client.http = httpx.Client(
        base_url="http://127.0.0.1:9", transport=httpx.MockTransport(handler)
    )
    avatar = mod.decode_avatars()["finance"]
    with pytest.raises(RuntimeError, match="HTTP 409.*AGENT_BUSY"):
        client.upload_avatar("mob-src-finance", avatar)
    client.http.close()
