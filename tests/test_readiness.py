"""/readyz is the platform health check (ADR 0005): ready only while the idempotency store
can commit a write, and it reports revision, provider mode and caller-auth configuration."""

import os
import sqlite3
import stat
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from api.idempotency import SqliteIdempotencyStore
from api.main import create_app
from caller_keys import TEST_KEY, TEST_KEY_SHA256


@pytest.fixture
def store(tmp_path):
    return SqliteIdempotencyStore(str(tmp_path / "ready.sqlite"))


def test_ready_with_a_writable_store(store, monkeypatch):
    monkeypatch.setenv("EXTRACT_API_REVISION", "a" * 40)
    monkeypatch.setenv("LLM_PROVIDER_MODE", "fixture")
    resp = TestClient(create_app(idempotency_store=store)).get("/readyz")
    assert resp.status_code == 200
    assert resp.json() == {
        "status": "ready",
        "revision": "a" * 40,
        "idempotency_store_id": store.store_id,
        "provider_mode": "fixture",
        "caller_auth_configured": True,
        "budget_configured": True,
        "budget_uncapped_opt_out": False,
    }


@pytest.mark.parametrize("key_hashes", [None, "", "   ", TEST_KEY_SHA256])
def test_public_readiness_reports_caller_auth_without_secrets(store, monkeypatch, key_hashes):
    if key_hashes is None:
        monkeypatch.delenv("EXTRACT_API_KEY_SHA256S", raising=False)
    else:
        monkeypatch.setenv("EXTRACT_API_KEY_SHA256S", key_hashes)
    monkeypatch.setenv("LLM_PROVIDER_MODE", "live")
    client = TestClient(create_app(idempotency_store=store))
    resp = client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json()["caller_auth_configured"] is bool(key_hashes and key_hashes.strip())
    assert TEST_KEY not in resp.text
    assert TEST_KEY_SHA256 not in resp.text
    assert client.get("/healthz").status_code == 200


@pytest.mark.parametrize("key_hashes", ["", TEST_KEY_SHA256])
def test_readiness_and_auth_share_the_startup_configuration(store, monkeypatch, key_hashes):
    monkeypatch.setenv("EXTRACT_API_KEY_SHA256S", key_hashes)
    app = create_app(idempotency_store=store)
    monkeypatch.setenv("EXTRACT_API_KEY_SHA256S", "" if key_hashes else TEST_KEY_SHA256)
    client = TestClient(app)
    assert client.get("/readyz").json()["caller_auth_configured"] is bool(key_hashes)
    # An invalid payload cannot reach a provider even if authentication regresses.
    resp = client.post("/v1/extract", json={})
    assert resp.status_code == (401 if key_hashes else 500)
    assert resp.json()["error"] == ("unauthorized" if key_hashes else "internal_error")


def test_unset_revision_and_live_mode_are_reported_not_guessed(store, monkeypatch):
    monkeypatch.delenv("EXTRACT_API_REVISION", raising=False)
    monkeypatch.delenv("LLM_PROVIDER_MODE", raising=False)
    body = TestClient(create_app(idempotency_store=store)).get("/readyz").json()
    assert body["revision"] == "unknown"
    assert body["provider_mode"] == "live"


def test_probe_commits_one_fixed_row(store, tmp_path):
    store.probe()
    store.probe()
    with closing(sqlite3.connect(tmp_path / "ready.sqlite")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM readiness_probe").fetchone() == (1,)


def test_read_only_store_is_not_ready(store, tmp_path, monkeypatch):
    # The failure a root-owned or read-only disk produces: reads work, writes do not.
    db = tmp_path / "ready.sqlite"
    os.chmod(db, stat.S_IREAD)
    if os.access(db, os.W_OK):
        # Root ignores the mode bits, so ask SQLite for the same refusal.
        monkeypatch.setattr(
            store, "_connect", lambda: sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
        )
    try:
        assert store.get("absent") is None
        client = TestClient(create_app(idempotency_store=store), raise_server_exceptions=False)
        resp = client.get("/readyz")
    finally:
        os.chmod(db, stat.S_IREAD | stat.S_IWRITE)
    assert resp.status_code == 500
    assert resp.json()["error"] == "internal_error"
    assert "not ready" in resp.json()["detail"]


def test_unopenable_store_path_is_not_ready(tmp_path, monkeypatch):
    # The default store is built lazily from env; a path whose directory does not exist (a
    # missing disk mount) must fail readiness, not crash the app at import.
    monkeypatch.setenv("IDEMPOTENCY_DB_PATH", str(tmp_path / "no-such-dir" / "i.sqlite"))
    client = TestClient(create_app(), raise_server_exceptions=False)
    assert client.get("/healthz").status_code == 200
    resp = client.get("/readyz")
    assert resp.status_code == 500
    assert resp.json()["error"] == "internal_error"


def test_live_mode_without_a_cap_is_not_ready(store, monkeypatch):
    # The paid-spend hole: a live deploy with EXTRACT_BUDGET_USD unset must not take traffic.
    monkeypatch.setenv("LLM_PROVIDER_MODE", "live")
    monkeypatch.delenv("EXTRACT_BUDGET_USD", raising=False)
    client = TestClient(create_app(idempotency_store=store), raise_server_exceptions=False)
    assert client.get("/healthz").status_code == 200
    resp = client.get("/readyz")
    assert resp.status_code == 500
    assert resp.json()["error"] == "internal_error"
    assert "spend cap" in resp.json()["detail"]


def test_live_mode_with_a_cap_is_ready(store, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER_MODE", "live")
    monkeypatch.setenv("EXTRACT_BUDGET_USD", "2.00")
    body = TestClient(create_app(idempotency_store=store)).get("/readyz").json()
    assert body["budget_configured"] is True
    assert body["budget_uncapped_opt_out"] is False


@pytest.mark.parametrize("cap", [None, "0"])
def test_the_opt_out_never_makes_live_mode_ready(store, monkeypatch, cap):
    # The opt-out is for a local /v1/extract; a platform gating on /readyz must never take an
    # uncapped instance live, even when someone sets the opt-out on a deploy.
    monkeypatch.setenv("LLM_PROVIDER_MODE", "live")
    monkeypatch.setenv("EXTRACT_BUDGET_UNCAPPED", "1")
    if cap is None:
        monkeypatch.delenv("EXTRACT_BUDGET_USD", raising=False)
    else:
        monkeypatch.setenv("EXTRACT_BUDGET_USD", cap)
    client = TestClient(create_app(idempotency_store=store), raise_server_exceptions=False)
    resp = client.get("/readyz")
    assert resp.status_code == 500
    assert "spend cap" in resp.json()["detail"]


def test_fixture_mode_needs_no_cap(store, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER_MODE", "fixture")
    monkeypatch.delenv("EXTRACT_BUDGET_USD", raising=False)
    resp = TestClient(create_app(idempotency_store=store)).get("/readyz")
    assert resp.status_code == 200
    assert resp.json()["budget_configured"] is False


def test_live_mode_with_an_explicit_zero_cap_is_not_ready(store, monkeypatch):
    # 0 means no cap; it is not an implicit opt-out.
    monkeypatch.setenv("LLM_PROVIDER_MODE", "live")
    monkeypatch.delenv("EXTRACT_BUDGET_UNCAPPED", raising=False)
    monkeypatch.setenv("EXTRACT_BUDGET_USD", "0")
    client = TestClient(create_app(idempotency_store=store), raise_server_exceptions=False)
    assert client.get("/readyz").status_code == 500
