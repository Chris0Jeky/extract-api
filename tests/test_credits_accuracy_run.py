"""The credits-admitted accuracy run: bound, admission, environment, settlement. No paid calls."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from scripts import credits_accuracy_run as cr

from harness.run_accuracy import load_reviewed_fixtures
from harness.scoring import AccuracyReport

_KEY = "sk-test-not-a-real-key-0123456789"
_PRICED = {"input_usd_per_million": 2.0, "output_usd_per_million": 10.0}


def _policy(tmp_path: Path, *, pools: list[str] | None = None, models: dict | None = None) -> Path:
    path = tmp_path / "policy.json"
    priced = {"claude-sonnet-5-5": _PRICED} if models is None else models
    path.write_text(
        json.dumps(
            {
                "pools": {
                    "ESTATE_ANTHROPIC_API_KEY": {"models": priced},
                    "ESTATE_ANTHROPIC_API_KEY_2": {
                        "models": {"claude-sonnet-5-5": {**_PRICED, "output_usd_per_million": 12.0}}
                    },
                    "openai": {"models": {"gpt-6.1-terra": {**_PRICED}}},
                },
                "callers": {
                    "extract_accuracy": {
                        "pools": pools
                        if pools is not None
                        else ["ESTATE_ANTHROPIC_API_KEY", "ESTATE_ANTHROPIC_API_KEY_2", "openai"],
                        "monthly_cap_usd": 20,
                        "run_cap_usd": 20,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return path


class _Paused(Exception):
    pass


def _credits(tmp_path: Path, *, refuse: bool = False, **policy: Any) -> SimpleNamespace:
    calls: list[tuple[str, Any]] = []

    def anthropic_admission(caller: str, max_usd: str, *, run_id: str, dry_run: bool):
        calls.append(("admission", (caller, max_usd, run_id, dry_run)))
        if refuse:
            raise _Paused("extract_accuracy: maximum exposure exceeds caller monthly cap")
        receipt = {"reservation_id": None if dry_run else "r1", "max_usd": float(max_usd)}
        return "ESTATE_ANTHROPIC_API_KEY", "" if dry_run else _KEY, receipt

    def reserve(pool: str, caller: str, max_usd: str, *, run_id: str, dry_run: bool):
        calls.append(("reserve", (pool, caller, max_usd, run_id, dry_run)))
        return {"reservation_id": None if dry_run else "r2", "max_usd": float(max_usd)}

    def openai_key() -> str:
        calls.append(("openai_key", None))
        return _KEY

    return SimpleNamespace(
        Paused=_Paused,
        POLICY_FILE=_policy(tmp_path, **policy),
        anthropic_admission=anthropic_admission,
        reserve=reserve,
        reconcile=lambda *a, **k: calls.append(("reconcile", (a, k))),
        openai_credits=lambda: True,
        openai_key=openai_key,
        calls=calls,
    )


def _report(**fields: Any) -> AccuracyReport:
    base = {"doc_type": "invoice", "provider": "anthropic", "n_fixtures": 2}
    return AccuracyReport(**{**base, **fields})


def _fixtures() -> list[dict[str, Any]]:
    return load_reviewed_fixtures("invoice")[:2]


def test_prices_fail_loud_without_a_registered_caller_or_priced_model(tmp_path: Path) -> None:
    policy = json.loads(_policy(tmp_path).read_text())
    assert cr.model_prices(policy, "anthropic", "claude-sonnet-5-5") == (
        Decimal("2.0"),
        Decimal("12.0"),
    )
    with pytest.raises(ValueError, match="lists a price"):
        cr.model_prices(policy, "anthropic", "claude-sonnet-4-6")
    with pytest.raises(ValueError, match="not registered"):
        cr.model_prices({"pools": {}, "callers": {}}, "openai", "gpt-6.1-terra")
    only_openai = json.loads(_policy(tmp_path, pools=["openai"]).read_text())
    with pytest.raises(ValueError, match="lists a price"):
        cr.model_prices(only_openai, "anthropic", "claude-sonnet-5-5")
    free = json.loads(
        _policy(tmp_path, models={"m": {"input_usd_per_million": 0, "output_usd_per_million": 1}})
        .read_text()
        .replace('"ESTATE_ANTHROPIC_API_KEY_2"', '"unused"', 1)
    )
    with pytest.raises(ValueError, match="positive"):
        cr.model_prices(free, "anthropic", "m")


def test_bound_covers_every_attempt_at_full_output() -> None:
    one = cr.exposure_bound(_fixtures()[:1], Decimal(2), Decimal(10))
    two = cr.exposure_bound(_fixtures(), Decimal(2), Decimal(10))
    # Output alone: 2 attempts x 4096 tokens x $10 per million per fixture.
    assert one > Decimal(2 * 4096 * 10) / 1_000_000
    assert two > one
    # The measured real call (~1k input, ~300 output tokens) is far below the bound.
    assert one > 10 * (Decimal(1000 * 2 + 300 * 10) / 1_000_000)


def test_run_environment_scrubs_ambient_routing_and_pins_the_cap() -> None:
    ambient = {
        "PATH": "/bin",
        "LLM_FALLBACK_PROVIDER": "openai",
        "OPENAI_API_KEY": "other",
        "EXTRACT_BUDGET_UNCAPPED": "1",
        "LLM_BASE_URL": "https://gateway.invalid",
    }
    env = cr.run_environment(
        ambient,
        provider="anthropic",
        model="claude-sonnet-5-5",
        api_key=_KEY,
        prices=(Decimal(2), Decimal(10)),
        cap_usd=Decimal("1.5"),
        caller_key_hash="ab" * 32,
        db_path="x.sqlite",
    )
    assert env["PATH"] == "/bin"
    for scrubbed in (
        "LLM_FALLBACK_PROVIDER",
        "OPENAI_API_KEY",
        "EXTRACT_BUDGET_UNCAPPED",
        "LLM_BASE_URL",
    ):
        assert scrubbed not in env
    assert env["LLM_PROVIDER_MODE"] == "live"
    assert env["LLM_MAX_RETRIES"] == "0"
    assert env["EXTRACT_BUDGET_USD"] == "1.5"
    assert env["ANTHROPIC_API_KEY"] == _KEY
    assert env["ANTHROPIC_PRICE_OUT_PER_M"] == "10"


def test_unknown_spend_is_never_settled() -> None:
    assert cr.settled_spend(_report(cost_usd_total=0.02), 0) == Decimal("0.020000")
    assert cr.settled_spend(_report(cost_usd_total=0.02), 1) is None
    assert cr.settled_spend(_report(cost_usd_total=0.02, n_failed_cost_unknown=1), 0) is None


def test_dry_run_reserves_nothing_reads_no_key_and_never_measures(tmp_path: Path) -> None:
    credits = _credits(tmp_path)

    def never(*_: Any) -> Any:
        raise AssertionError("a dry run must not measure")

    for provider, model in (("anthropic", "claude-sonnet-5-5"), ("openai", "gpt-6.1-terra")):
        code = cr.run(
            credits,
            doc_type="invoice",
            provider=provider,
            model=model,
            live=False,
            fixtures=_fixtures(),
            measure_fn=never,
            out=lambda _: None,
        )
        assert code == 0
    assert [name for name, _ in credits.calls] == ["admission", "reserve"]
    assert all(args[-1] is True for _, args in credits.calls)


def test_live_run_reconciles_known_spend_under_the_reserved_cap(tmp_path: Path) -> None:
    credits = _credits(tmp_path)
    seen: dict[str, Any] = {}
    lines: list[str] = []

    def fake_measure(doc_type, provider, fixtures, env, caller_key):
        seen.update(env=env, caller_key=caller_key)
        return _report(cost_usd_total=0.0123, cost_usd_successful=0.0123), 0

    code = cr.run(
        credits,
        doc_type="invoice",
        provider="openai",
        model="gpt-6.1-terra",
        live=True,
        fixtures=_fixtures(),
        measure_fn=fake_measure,
        out=lines.append,
    )
    assert code == 0
    reserved = next(args for name, args in credits.calls if name == "reserve")
    assert reserved[0] == "openai" and reserved[1] == "extract_accuracy" and reserved[4] is False
    assert seen["env"]["EXTRACT_BUDGET_USD"] == reserved[2]
    assert seen["env"]["OPENAI_API_KEY"] == _KEY
    (args, kwargs) = next(a for name, a in credits.calls if name == "reconcile")
    assert args == ("r2", "0.012300")
    assert kwargs["reference"] == reserved[3]
    assert not any(_KEY in line or seen["caller_key"] in line for line in lines)


def test_live_run_keeps_the_hold_when_spend_is_unknown_or_the_run_fails(tmp_path: Path) -> None:
    credits = _credits(tmp_path)
    lines: list[str] = []
    code = cr.run(
        credits,
        doc_type="invoice",
        provider="anthropic",
        model="claude-sonnet-5-5",
        live=True,
        fixtures=_fixtures(),
        measure_fn=lambda *_: (_report(cost_usd_total=0.01), 1),
        out=lines.append,
    )
    assert code == 3
    assert "reconcile" not in [name for name, _ in credits.calls]
    assert any("hold r1 kept" in line for line in lines)

    def boom(*_: Any) -> Any:
        raise RuntimeError("provider down")

    with pytest.raises(RuntimeError):
        cr.run(
            credits,
            doc_type="invoice",
            provider="anthropic",
            model="claude-sonnet-5-5",
            live=True,
            fixtures=_fixtures(),
            measure_fn=boom,
            out=lines.append,
        )
    assert "reconcile" not in [name for name, _ in credits.calls]
    assert lines[-1].startswith("Run failed: hold r1 kept")


def test_a_refused_admission_is_reported_and_spends_nothing(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    credits = _credits(tmp_path, refuse=True)
    monkeypatch.setattr(cr, "load_credits", lambda _: credits)
    code = cr.main(["--provider", "anthropic", "--model", "claude-sonnet-5-5", "--live"])
    assert code == 2
    assert "monthly cap" in capsys.readouterr().err
    assert [name for name, _ in credits.calls] == ["admission"]


def test_main_writes_the_dry_run_and_requires_a_credits_tool(tmp_path: Path, monkeypatch) -> None:
    credits = _credits(tmp_path)
    monkeypatch.setattr(cr, "load_credits", lambda _: credits)
    out = tmp_path / "dry.md"
    assert cr.main(["--provider", "openai", "--model", "gpt-6.1-terra", "--out", str(out)]) == 0
    assert "Nothing reserved or spent" in out.read_text(encoding="utf-8")
    monkeypatch.undo()
    missing = ["--provider", "openai", "--model", "m", "--credits-tool", str(tmp_path / "none.py")]
    assert cr.main(missing) == 2


def test_load_credits_imports_the_tool_from_a_path(tmp_path: Path) -> None:
    tool = tmp_path / "api_credits.py"
    tool.write_text("POLICY_FILE = 'p'\n", encoding="utf-8")
    assert cr.load_credits(tool).POLICY_FILE == "p"


@pytest.mark.parametrize("usage_missing", [False, True])
def test_measure_runs_the_corpus_through_the_in_process_api(
    tmp_path: Path, monkeypatch, usage_missing: bool
) -> None:
    # Fixture mode stands in for the provider: the wiring (env pinning, caller auth, the
    # injected TestClient post, scoring, unknown-spend tracking) runs with no paid call.
    fixture = _fixtures()[0]
    env = cr.run_environment(
        {"PATH": "/bin"},
        provider="openai",
        model="unused",
        api_key="unused",
        prices=(Decimal(1), Decimal(1)),
        cap_usd=Decimal(1),
        caller_key_hash=__import__("hashlib").sha256(b"caller").hexdigest(),
        db_path=str(tmp_path / "m.sqlite"),
    )
    env.update(LLM_PROVIDER_MODE="fixture", FIXTURE_CANNED_TEXT=json.dumps(fixture["expected"]))
    import os

    from llm import client as llm_client

    real_complete = llm_client.FixtureClient.complete

    def priced_complete(self, **kwargs):
        # Stand in for a billed response: priced, or with usage missing (read as $0 tokens).
        if usage_missing:
            llm_client._token_count(SimpleNamespace(), "input_tokens", provider="openai")
        result = real_complete(self, **kwargs)
        return type(result)(**{**result.__dict__, "cost_usd": 0.01})

    monkeypatch.setattr(llm_client.FixtureClient, "complete", priced_complete)
    before = dict(os.environ)
    report, unknown = cr.measure("invoice", "openai", [fixture], env, "caller")
    assert dict(os.environ) == before
    assert report.n_failures == 0 and report.overall_exact_match_rate == 1.0
    # A non-zero total still hides an attempt billed without usage: that must stay unknown.
    assert unknown == (1 if usage_missing else 0)


def test_a_provider_bounded_anthropic_pool_without_models_uses_the_ledger_defaults(
    tmp_path: Path,
) -> None:
    policy = json.loads(_policy(tmp_path).read_text())
    policy["pools"]["ESTATE_ANTHROPIC_API_KEY_2"] = {"provider_bounded": True}
    defaults = {"claude-sonnet-5-5": (3.0, 15.0)}
    # Admission may pick the default-priced pool, so the bound must use its higher rates.
    assert cr.model_prices(policy, "anthropic", "claude-sonnet-5-5", defaults) == (
        Decimal("3.0"),
        Decimal("15.0"),
    )
    with pytest.raises(ValueError, match="lists a price"):
        cr.model_prices(policy, "anthropic", "claude-opus-5-5", defaults)


def test_money_rounds_up_never_down() -> None:
    assert cr.settled_spend(_report(cost_usd_total=0.0002501), 0) == Decimal("0.000251")
    tiny = cr.exposure_bound(_fixtures()[:1], Decimal("0.0000001"), Decimal("0.0000001"))
    assert tiny == Decimal("0.000001")


def test_missing_provider_usage_is_counted_as_unknown_spend(tmp_path: Path) -> None:
    from llm.client import _token_count

    with cr.missing_usage_counter() as missing:
        assert _token_count(SimpleNamespace(output_tokens=5), "output_tokens", provider="x") == 5
        assert _token_count(SimpleNamespace(), "input_tokens", provider="openai") == 0
    assert missing.count == 1
    import logging

    quiet = logging.getLogger("extract.llm")
    quiet.setLevel(logging.ERROR)
    try:
        with cr.missing_usage_counter() as missing:
            _token_count(SimpleNamespace(), "output_tokens", provider="anthropic")
        assert missing.count == 1
        assert quiet.level == logging.ERROR
    finally:
        quiet.setLevel(logging.NOTSET)


def test_an_unreadable_openai_key_is_refused_before_any_reservation(tmp_path: Path) -> None:
    credits = _credits(tmp_path)

    def broken() -> str:
        raise RuntimeError("DPAPI could not decrypt the key file")

    credits.openai_key = broken
    with pytest.raises(cr.AdmissionRefused, match="DPAPI"):
        cr.run(
            credits,
            doc_type="invoice",
            provider="openai",
            model="gpt-6.1-terra",
            live=True,
            fixtures=_fixtures(),
            out=lambda _: None,
        )
    assert "reserve" not in [name for name, _ in credits.calls]


def test_a_bad_fixture_is_refused_before_admission(tmp_path: Path) -> None:
    credits = _credits(tmp_path)
    broken = [{**_fixtures()[0], "expected": {"not": "an invoice"}}]
    with pytest.raises(cr.AdmissionRefused):
        cr.run(
            credits,
            doc_type="invoice",
            provider="anthropic",
            model="claude-sonnet-5-5",
            live=True,
            fixtures=broken,
            out=lambda _: None,
        )
    assert credits.calls == []


def test_an_unwritable_report_is_refused_before_admission(tmp_path: Path, monkeypatch) -> None:
    credits = _credits(tmp_path)
    monkeypatch.setattr(cr, "load_credits", lambda _: credits)
    out_dir = tmp_path / "is-a-directory"
    out_dir.mkdir()
    args = ["--provider", "anthropic", "--model", "claude-sonnet-5-5", "--live"]
    assert cr.main([*args, "--out", str(out_dir)]) == 2
    assert credits.calls == []


def test_a_failure_after_reservation_is_never_reported_as_refused(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    credits = _credits(tmp_path)
    monkeypatch.setattr(cr, "load_credits", lambda _: credits)

    def disk_full(*_: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(cr, "measure", disk_full)
    monkeypatch.setattr(
        cr.run, "__kwdefaults__", {**cr.run.__kwdefaults__, "measure_fn": disk_full}
    )
    with pytest.raises(OSError, match="disk full"):
        cr.main(["--provider", "anthropic", "--model", "claude-sonnet-5-5", "--live"])
    captured = capsys.readouterr()
    assert "refused" not in captured.err
    assert "hold r1 kept" in captured.out
