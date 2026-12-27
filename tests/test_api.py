"""App boots: /healthz is live; /v1/extract is wired (happy + error paths in
test_extract_endpoint.py; provider routing in test_provider_routing.py). Here:
liveness and the request boundary."""

import json
import logging

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from api.idempotency import SqliteIdempotencyStore
from api.main import create_app
from api.models import ExtractRequest
from caller_keys import AUTH


def test_healthz_ok():
    client = TestClient(create_app(), headers=AUTH)
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_unknown_route_renders_not_found():
    # Framework routing 404 carries a taxonomy code too (issue #28), not the default body.
    client = TestClient(create_app(), raise_server_exceptions=False, headers=AUTH)
    resp = client.get("/no-such-route")
    assert resp.status_code == 404
    assert resp.json()["error"] == "not_found"


def test_wrong_method_renders_method_not_allowed():
    # GET on the POST-only extract route: a routing 405 carries the taxonomy code AND the
    # RFC-required Allow header (which the taxonomy handler must forward, not drop).
    client = TestClient(create_app(), raise_server_exceptions=False, headers=AUTH)
    resp = client.get("/v1/extract")
    assert resp.status_code == 405
    assert resp.json()["error"] == "method_not_allowed"
    assert "POST" in resp.headers.get("allow", "")


def test_extract_rejects_unknown_doc_type_at_boundary():
    client = TestClient(create_app(), raise_server_exceptions=False, headers=AUTH)
    resp = client.post(
        "/v1/extract",
        json={"doc_type": "passport", "schema_version": "v1", "content": "x"},
    )
    # An out-of-Literal doc_type is a RequestValidationError; the T05 handler renders it
    # as the taxonomy's unsupported_doc_type, not FastAPI's default 422 body.
    assert resp.status_code == 422
    assert resp.json()["error"] == "unsupported_doc_type"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b'{"doc_type":"invoice","content":"caf\xe9"}', id="not_utf8"),
        pytest.param(b"[" * 200_000, id="nested_past_recursion_limit"),
        pytest.param(b'{"doc_type":"invoice","content":' + b"9" * 5000 + b"}", id="huge_integer"),
    ],
)
def test_a_body_that_cannot_be_parsed_is_validation_failed(body, caplog):
    # FastAPI reports these as an HTTPException(400), not a RequestValidationError. They are
    # the caller's malformed request, so they must not read as a fault of this service (500).
    caplog.set_level(logging.WARNING, logger="extract.api")
    client = TestClient(create_app(), raise_server_exceptions=False)
    r = client.post(
        "/v1/extract", content=body, headers={**AUTH, "Content-Type": "application/json"}
    )
    assert r.status_code == 422
    assert r.json() == {"error": "validation_failed", "detail": "request validation failed"}
    logged = [rec for rec in caplog.records if "unreadable request body" in rec.getMessage()]
    assert len(logged) == 1
    assert logged[0].exc_info is None  # the class name only: a decode error quotes the body


@pytest.mark.parametrize("fault", [MemoryError(), ValueError("I/O operation on closed file")])
def test_a_fault_while_reading_the_body_is_not_blamed_on_the_caller(fault, monkeypatch):
    # FastAPI wraps any exception from the body read in the same HTTPException(400).
    async def broken(_self):
        raise fault

    monkeypatch.setattr(Request, "body", broken)
    client = TestClient(create_app(), raise_server_exceptions=False)
    r = client.post("/v1/extract", json={"doc_type": "invoice", "content": "doc"}, headers=AUTH)
    assert r.status_code == 500
    assert r.json() == {"error": "internal_error", "detail": "internal error"}


@pytest.mark.parametrize("field", ["content", "schema_version"])
@pytest.mark.parametrize("headers", [{}, {"Idempotency-Key": "surrogate"}], ids=["no_key", "key"])
def test_a_lone_surrogate_is_validation_failed(field, headers, tmp_path):
    # Valid JSON, but the string has no UTF-8 encoding: hashing it for the idempotency key or
    # sending it to a provider raises, which would read as a fault of this service (500).
    store = SqliteIdempotencyStore(str(tmp_path / "i.sqlite"))
    client = TestClient(create_app(idempotency_store=store), raise_server_exceptions=False)
    payload = {"doc_type": "invoice", "content": "doc", field: "\ud800"}
    r = client.post(
        "/v1/extract",
        content=json.dumps(payload),  # ensure_ascii spells it as the escape \ud800
        headers={**AUTH, **headers, "Content-Type": "application/json"},
    )
    assert r.status_code == 422
    assert r.json() == {"error": "validation_failed", "detail": "request validation failed"}


def test_a_surrogate_pair_is_ordinary_text():
    escaped = '{"doc_type": "invoice", "content": "\\ud83d\\ude00"}'
    assert ExtractRequest.model_validate(json.loads(escaped)).content == "\U0001f600"
