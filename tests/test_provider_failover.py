"""Provider failover, by fault injection with no live calls.

Both SDKs are replaced at the module attribute the clients import (`openai.OpenAI`,
`anthropic.Anthropic`), so the real clients, their error mapping, get_client's routing and
the endpoint all run. The injected faults are the SDKs' own exception types: a 502, a 503
overload, a timeout and a refused connection. With LLM_FALLBACK_PROVIDER set, a `default`
request whose primary is down is served by the alternate; anything else is not swapped.
"""

from __future__ import annotations

import json
import types
from contextlib import nullcontext

import anthropic
import httpx
import openai
import pytest
from fastapi.testclient import TestClient

from api.budget import BudgetGuard
from api.main import create_app
from caller_keys import AUTH
from llm.client import CompletionResult, FailoverClient, get_client
from llm.errors import (
    ProviderError,
    ProviderRefusal,
    ProviderTimeout,
    ProviderTruncation,
    ProviderUnavailable,
)

_INVOICE = json.dumps(
    {
        "invoice_number": "INV-1",
        "issue_date": "2026-01-15",
        "due_date": None,
        "currency": "GBP",
        "subtotal_minor": 10000,
        "tax_minor": 2000,
        "total_minor": 12000,
        "vendor_name": "Acme Ltd",
        "vendor_tax_id": None,
        "buyer_name": None,
        "line_items": None,
    }
)
_OPENAI_REQ = httpx.Request("POST", "https://api.openai.com/v1/responses")
_ANTHROPIC_REQ = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


def _openai_status(code: int) -> openai.APIStatusError:
    return openai.APIStatusError(
        f"status {code}", response=httpx.Response(code, request=_OPENAI_REQ), body=None
    )


def _anthropic_status(code: int) -> anthropic.APIStatusError:
    return anthropic.APIStatusError(
        f"status {code}", response=httpx.Response(code, request=_ANTHROPIC_REQ), body=None
    )


class _Calls:
    def __init__(self) -> None:
        self.openai = 0
        self.anthropic = 0


def _install_openai(monkeypatch, calls: _Calls, *, raises: BaseException | None = None) -> None:
    response = types.SimpleNamespace(
        output_text=_INVOICE,
        status="completed",
        incomplete_details=None,
        usage=types.SimpleNamespace(input_tokens=10, output_tokens=5),
        output=[],
        model="gpt-test",
        error=None,
    )

    def create(**kwargs):
        calls.openai += 1
        if raises is not None:
            raise raises
        return response

    monkeypatch.setattr(
        openai,
        "OpenAI",
        lambda **kwargs: nullcontext(
            types.SimpleNamespace(responses=types.SimpleNamespace(create=create))
        ),
    )


def _install_anthropic(monkeypatch, calls: _Calls, *, raises: BaseException | None = None) -> None:
    message = types.SimpleNamespace(
        content=[types.SimpleNamespace(type="text", text=_INVOICE)],
        stop_reason="end_turn",
        usage=types.SimpleNamespace(input_tokens=10, output_tokens=5),
        model="claude-test",
    )

    def create(**kwargs):
        calls.anthropic += 1
        if raises is not None:
            raise raises
        return message

    monkeypatch.setattr(
        anthropic,
        "Anthropic",
        lambda **kwargs: nullcontext(
            types.SimpleNamespace(messages=types.SimpleNamespace(create=create))
        ),
    )


@pytest.fixture(autouse=True)
def _models(monkeypatch):
    # The fallback is refused without a model, so both providers name one here.
    monkeypatch.setenv("OPENAI_MODEL", "gpt-test")
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-test")


@pytest.fixture
def live(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER_MODE", raising=False)
    monkeypatch.delenv("LLM_DEFAULT_PROVIDER", raising=False)
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "anthropic")


def _post(provider: str = "default"):
    client = TestClient(
        create_app(budget=BudgetGuard(5.0)), raise_server_exceptions=False, headers=AUTH
    )
    return client.post(
        "/v1/extract",
        json={"doc_type": "invoice", "schema_version": "v1", "content": "x", "provider": provider},
    )


@pytest.mark.parametrize(
    "fault",
    [
        _openai_status(502),
        _openai_status(503),
        _openai_status(500),
        openai.APITimeoutError(request=_OPENAI_REQ),
        openai.APIConnectionError(request=_OPENAI_REQ),
    ],
    ids=["502", "503", "500", "timeout", "connection"],
)
def test_default_provider_outage_is_served_by_the_alternate(monkeypatch, live, fault):
    calls = _Calls()
    _install_openai(monkeypatch, calls, raises=fault)
    _install_anthropic(monkeypatch, calls)
    resp = _post()
    assert resp.status_code == 200, resp.text
    meta = resp.json()["meta"]
    assert meta["provider"] == "anthropic"
    assert meta["model"] == "claude-test"
    assert (calls.openai, calls.anthropic) == (1, 1)
    # The alternate's own spend is billed: 10 in + 5 out at the conftest Anthropic prices.
    assert meta["cost_usd"] == pytest.approx((10 * 3.0 + 5 * 15.0) / 1_000_000)


@pytest.mark.parametrize(
    "fault",
    [_anthropic_status(529), anthropic.APIConnectionError(request=_ANTHROPIC_REQ)],
    ids=["529", "connection"],
)
def test_anthropic_default_fails_over_to_openai(monkeypatch, fault):
    monkeypatch.delenv("LLM_PROVIDER_MODE", raising=False)
    monkeypatch.setenv("LLM_DEFAULT_PROVIDER", "anthropic")
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "openai")
    calls = _Calls()
    _install_anthropic(monkeypatch, calls, raises=fault)
    _install_openai(monkeypatch, calls)
    resp = _post()
    assert resp.status_code == 200, resp.text
    assert resp.json()["meta"]["provider"] == "openai"
    assert (calls.anthropic, calls.openai) == (1, 1)


def test_healthy_primary_never_touches_the_alternate(monkeypatch, live):
    calls = _Calls()
    _install_openai(monkeypatch, calls)
    _install_anthropic(monkeypatch, calls)
    resp = _post()
    assert resp.status_code == 200
    assert resp.json()["meta"]["provider"] == "openai"
    assert (calls.openai, calls.anthropic) == (1, 0)


@pytest.mark.parametrize("code", [400, 401, 404, 429])
def test_a_4xx_is_not_an_outage_and_does_not_fail_over(monkeypatch, live, code):
    calls = _Calls()
    _install_openai(monkeypatch, calls, raises=_openai_status(code))
    _install_anthropic(monkeypatch, calls)
    resp = _post()
    assert resp.status_code == 502
    assert resp.json()["error"] == "provider_error"
    assert calls.anthropic == 0


def test_an_explicit_provider_is_never_swapped(monkeypatch, live):
    calls = _Calls()
    _install_openai(monkeypatch, calls, raises=_openai_status(502))
    _install_anthropic(monkeypatch, calls)
    resp = _post("openai")
    assert resp.status_code == 502
    assert calls.anthropic == 0


def test_without_a_fallback_an_outage_is_a_502(monkeypatch, live):
    monkeypatch.delenv("LLM_FALLBACK_PROVIDER")
    calls = _Calls()
    _install_openai(monkeypatch, calls, raises=_openai_status(502))
    _install_anthropic(monkeypatch, calls)
    resp = _post()
    assert resp.status_code == 502
    assert calls.anthropic == 0


def test_both_providers_down_reports_the_alternate_failure(monkeypatch, live):
    calls = _Calls()
    _install_openai(monkeypatch, calls, raises=_openai_status(502))
    _install_anthropic(monkeypatch, calls, raises=anthropic.APITimeoutError(request=_ANTHROPIC_REQ))
    resp = _post()
    assert resp.status_code == 504
    assert resp.json()["error"] == "provider_timeout"
    assert "anthropic" in resp.json()["detail"]
    assert (calls.openai, calls.anthropic) == (1, 1)


@pytest.mark.parametrize(
    ("value", "match"),
    [("gemini", "unknown provider"), ("openai", "default provider itself")],
)
def test_a_misconfigured_fallback_fails_loud(monkeypatch, value, match):
    monkeypatch.delenv("LLM_PROVIDER_MODE", raising=False)
    monkeypatch.delenv("LLM_DEFAULT_PROVIDER", raising=False)
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", value)
    with pytest.raises(ValueError, match=match):
        get_client("default")


def test_fallback_alternate_is_built_eagerly(monkeypatch):
    # A missing alternate price must fail the request now, not first appear mid-outage.
    monkeypatch.delenv("LLM_PROVIDER_MODE", raising=False)
    monkeypatch.delenv("LLM_DEFAULT_PROVIDER", raising=False)
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "anthropic")
    monkeypatch.delenv("ANTHROPIC_PRICE_IN_PER_M")
    with pytest.raises(ValueError, match="ANTHROPIC_PRICE_IN_PER_M"):
        get_client("default")


class _Scripted:
    def __init__(self, provider: str, steps: list[object]) -> None:
        self.provider = provider
        self.model = f"{provider}-model"
        self.steps = list(steps)
        self.calls = 0

    def complete(self, **kwargs) -> CompletionResult:
        self.calls += 1
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return CompletionResult(
            text=str(step),
            model=self.model,
            tokens_in=1,
            tokens_out=1,
            cost_usd=0.5,
            latency_ms=1.0,
            stop_reason="completed",
        )


def _complete(client: FailoverClient) -> CompletionResult:
    return client.complete(system="s", prompt="p", json_schema={})


def test_failover_is_sticky_for_the_rest_of_the_request():
    primary = _Scripted("p", [ProviderUnavailable(provider="p"), "never"])
    alternate = _Scripted("a", ["first", "second"])
    client = FailoverClient(primary, alternate)
    assert _complete(client).text == "first"
    # The validation retry goes to the alternate, not back to the failed primary.
    assert _complete(client).text == "second"
    assert (primary.calls, alternate.calls) == (1, 2)
    assert client.provider == "a"
    assert client.model == "a-model"
    assert client.failed_over_from == "p"


def test_failover_carries_the_primary_cost():
    primary = _Scripted("p", [ProviderTimeout(provider="p", cost_usd=0.25)])
    alternate = _Scripted("a", ["ok"])
    assert _complete(FailoverClient(primary, alternate)).cost_usd == pytest.approx(0.75)

    primary = _Scripted("p", [ProviderTimeout(provider="p", cost_usd=0.25)])
    alternate = _Scripted("a", [ProviderRefusal(provider="a", reason="r", cost_usd=0.5)])
    with pytest.raises(ProviderRefusal) as exc:
        _complete(FailoverClient(primary, alternate))
    assert exc.value.cost_usd == pytest.approx(0.75)


@pytest.mark.parametrize(
    "error",
    [
        ProviderRefusal(provider="p", reason="r"),
        ProviderTruncation(provider="p", reason="max_tokens"),
        ProviderError(provider="p", detail="4xx"),
    ],
)
def test_non_outage_errors_propagate_without_failover(error):
    alternate = _Scripted("a", ["ok"])
    with pytest.raises(type(error)):
        _complete(FailoverClient(_Scripted("p", [error]), alternate))
    assert alternate.calls == 0


def test_only_one_failover_per_request():
    primary = _Scripted("p", [ProviderUnavailable(provider="p")])
    alternate = _Scripted("a", [ProviderUnavailable(provider="a")])
    with pytest.raises(ProviderUnavailable) as exc:
        _complete(FailoverClient(primary, alternate))
    assert exc.value.provider == "a"


def test_anthropic_4xx_does_not_fail_over(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER_MODE", raising=False)
    monkeypatch.setenv("LLM_DEFAULT_PROVIDER", "anthropic")
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "openai")
    calls = _Calls()
    _install_anthropic(monkeypatch, calls, raises=_anthropic_status(400))
    _install_openai(monkeypatch, calls)
    assert _post().status_code == 502
    assert calls.openai == 0


def test_an_alternate_outage_after_failover_is_not_failed_over_again():
    primary = _Scripted("p", [ProviderUnavailable(provider="p")])
    alternate = _Scripted("a", ["first", ProviderTimeout(provider="a")])
    client = FailoverClient(primary, alternate)
    _complete(client)
    with pytest.raises(ProviderTimeout):
        _complete(client)
    assert (primary.calls, alternate.calls) == (1, 2)


def test_the_access_line_names_who_failed_after_a_failover(monkeypatch, live, caplog):
    import logging

    caplog.set_level(logging.INFO)
    calls = _Calls()
    _install_openai(monkeypatch, calls, raises=_openai_status(503))
    _install_anthropic(monkeypatch, calls, raises=_anthropic_status(500))
    assert _post().status_code == 502
    (access,) = [r for r in caplog.records if r.name == "extract.access"]
    assert access.provider == "anthropic"
    assert access.failed_over_from == "openai"


def test_the_access_line_names_who_served_after_a_failover(monkeypatch, live, caplog):
    import logging

    caplog.set_level(logging.INFO)
    calls = _Calls()
    _install_openai(monkeypatch, calls, raises=_openai_status(502))
    _install_anthropic(monkeypatch, calls)
    assert _post().status_code == 200
    (access,) = [r for r in caplog.records if r.name == "extract.access"]
    assert access.provider == "anthropic"
    assert access.failed_over_from == "openai"


@pytest.mark.parametrize(
    ("unset", "match"),
    [("ANTHROPIC_MODEL", "no model"), ("ANTHROPIC_API_KEY", "no API key")],
)
def test_a_fallback_without_key_or_model_fails_loud(monkeypatch, unset, match):
    # Construction accepts a missing key or model; the fallback must not hide that until an
    # outage (Codex review on #222).
    monkeypatch.delenv("LLM_PROVIDER_MODE", raising=False)
    monkeypatch.delenv("LLM_DEFAULT_PROVIDER", raising=False)
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "anthropic")
    monkeypatch.setenv("GATEWAY_BYPASS", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv(unset)
    with pytest.raises(ValueError, match=match):
        get_client("default")
