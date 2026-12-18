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


def test_measure_runs_the_corpus_through_the_in_process_api(tmp_path: Path) -> None:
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

    before = dict(os.environ)
    report, unknown = cr.measure("invoice", "openai", [fixture], env, "caller")
    assert dict(os.environ) == before
    assert report.n_failures == 0 and report.overall_exact_match_rate == 1.0
    assert unknown == 1  # fixture mode reports $0, which a paid run must not settle as free
