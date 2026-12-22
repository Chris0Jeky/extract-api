"""Per-run budget guard (T18): cap enforcement, reconcile, env construction, no leak."""

from __future__ import annotations

import pytest

from api.budget import BudgetGuard, budget_from_env
from api.errors import ExtractError


def test_disabled_guard_never_raises():
    guard = BudgetGuard(0.0)
    assert not guard.enabled
    guard.add(1000.0)
    guard.check()  # no-op when disabled


def test_check_passes_below_cap_and_raises_at_cap():
    guard = BudgetGuard(1.0)
    assert guard.enabled
    guard.check()  # spent 0 < 1
    guard.add(0.5)
    guard.check()  # 0.5 < 1
    guard.add(0.5)  # committed == cap
    with pytest.raises(ExtractError) as exc:
        guard.check()
    assert exc.value.code.value == "budget_exceeded"


def test_add_reconciles_actual_spend():
    guard = BudgetGuard(10.0)
    guard.add(1.5)
    guard.add(2.5)
    assert guard.spent_usd == pytest.approx(4.0)


def test_check_does_not_leak_budget_figures():
    guard = BudgetGuard(0.001)
    guard.add(0.002)
    with pytest.raises(ExtractError) as exc:
        guard.check()
    assert "0.001" not in exc.value.detail
    assert "0.002" not in exc.value.detail


def test_budget_from_env_unset_is_disabled(monkeypatch):
    monkeypatch.delenv("EXTRACT_BUDGET_USD", raising=False)
    guard = budget_from_env()
    assert not guard.enabled
    assert not guard.uncapped  # no cap is not an opt-out


def test_budget_from_env_reads_the_cap(monkeypatch):
    monkeypatch.delenv("EXTRACT_BUDGET_UNCAPPED", raising=False)
    monkeypatch.setenv("EXTRACT_BUDGET_USD", "2.50")
    guard = budget_from_env()
    assert guard.enabled
    guard.add(2.50)
    with pytest.raises(ExtractError) as exc:
        guard.check()
    assert exc.value.code.value == "budget_exceeded"


def test_budget_from_env_invalid_fails_loud(monkeypatch):
    monkeypatch.setenv("EXTRACT_BUDGET_USD", "notanumber")
    with pytest.raises(ValueError, match="EXTRACT_BUDGET_USD"):
        budget_from_env()


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "Infinity"])
def test_budget_from_env_rejects_non_finite(monkeypatch, bad):
    # nan/inf parse as floats but would silently disable or never-trip the cap -> fail loud.
    monkeypatch.setenv("EXTRACT_BUDGET_USD", bad)
    with pytest.raises(ValueError, match="finite"):
        budget_from_env()


@pytest.mark.parametrize("bad", ["-5", "-0.01", "-1000"])
def test_budget_from_env_rejects_negative(monkeypatch, bad):
    # A finite negative cap silently disables the money guard (enabled is cap > 0); a mistyped
    # negative must fail loud, not turn cost enforcement off (issue #66).
    monkeypatch.setenv("EXTRACT_BUDGET_USD", bad)
    with pytest.raises(ValueError, match="non-negative"):
        budget_from_env()


def test_budget_from_env_zero_is_disabled(monkeypatch):
    # 0 means no cap (distinct from a mistyped negative, which errors).
    monkeypatch.setenv("EXTRACT_BUDGET_USD", "0")
    guard = budget_from_env()
    assert not guard.enabled
    assert not guard.uncapped  # 0 is no cap, never an implicit opt-out


def test_require_for_live_fails_closed_without_cap_or_opt_out():
    with pytest.raises(ExtractError) as exc:
        BudgetGuard(0.0).require_for_live()
    assert exc.value.code.value == "internal_error"
    BudgetGuard(1.0).require_for_live()
    BudgetGuard(0.0, uncapped=True).require_for_live()


@pytest.mark.parametrize(("raw", "expected"), [("", False), ("0", False), ("1", True)])
def test_budget_from_env_reads_the_named_opt_out(monkeypatch, raw, expected):
    monkeypatch.delenv("EXTRACT_BUDGET_USD", raising=False)
    monkeypatch.setenv("EXTRACT_BUDGET_UNCAPPED", raw)
    assert budget_from_env().uncapped is expected


@pytest.mark.parametrize("bad", ["true", "yes", " 1", "2"])
def test_budget_from_env_rejects_a_malformed_opt_out(monkeypatch, bad):
    # No cap, so the contradiction check cannot be what raises.
    monkeypatch.delenv("EXTRACT_BUDGET_USD", raising=False)
    monkeypatch.setenv("EXTRACT_BUDGET_UNCAPPED", bad)
    with pytest.raises(ValueError, match="EXTRACT_BUDGET_UNCAPPED"):
        budget_from_env()


def test_budget_from_env_rejects_a_cap_beside_the_opt_out(monkeypatch):
    monkeypatch.setenv("EXTRACT_BUDGET_USD", "2.00")
    monkeypatch.setenv("EXTRACT_BUDGET_UNCAPPED", "1")
    with pytest.raises(ValueError, match="contradicts"):
        budget_from_env()


def test_responses_without_usage_still_trip_the_cap(monkeypatch):
    # Issue #225 end to end: a provider that omits usage on every response used to record
    # $0 per call, so no number of calls ever reached the cap.
    import types
    from contextlib import nullcontext

    import openai

    from llm.client import OpenAIClient

    response = types.SimpleNamespace(
        output_text='{"ok": true}',
        status="completed",
        incomplete_details=None,
        usage=None,
        output=[],
        model="m",
        error=None,
    )
    create = types.SimpleNamespace(create=lambda **kwargs: response)
    monkeypatch.setattr(
        openai, "OpenAI", lambda **kwargs: nullcontext(types.SimpleNamespace(responses=create))
    )
    guard = BudgetGuard(0.01)
    schema: dict[str, object] = {"type": "object", "properties": {}, "required": []}
    with pytest.raises(ExtractError):
        for _ in range(1000):
            guard.check()
            guard.add(OpenAIClient().complete(system="s", prompt="p", json_schema=schema).cost_usd)
    assert guard.spent_usd >= 0.01
