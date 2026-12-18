"""Run the paid accuracy measurement under the estate's API-credits admission.

reserve -> run -> reconcile:

1. Bound the run's worst-case spend from the REVIEWED fixtures and the credit pool's
   per-model prices, then reserve that bound for the `extract_accuracy` caller through
   `~/.claude/tools/api_credits.py` (the shared ledger enforces the caller's monthly and
   run caps). A refused admission spends nothing.
2. Run the corpus through an in-process API in live mode for ONE provider, with the
   reserved bound as the service's own spend cap (`EXTRACT_BUDGET_USD`), no failover and
   no SDK retries, so every billed call is one counted attempt.
3. Reconcile the reservation with the run's reported `cost_usd`. When any spend is unknown
   (a failure without a cost, a zero-cost success that may hide missing usage, issue #225,
   or an exception mid-run) the hold is KEPT for reconciliation from provider evidence.

Without `--live` this only checks admission (a dry-run reservation) and prints the bound:
no key is read and nothing is spent. The provider key lives only in this process's
environment for the duration of the run and is never printed. Run it as a standalone
command, never inside a serving process.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
import secrets
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

from harness.run_accuracy import (
    FIXTURE_DIRS,
    Prediction,
    PredictionFailed,
    live_predictor,
    load_reviewed_fixtures,
    run_accuracy,
)
from harness.scoring import AccuracyReport, render_markdown
from llm.pipeline import MAX_ATTEMPTS
from llm.prompts import build_system_prompt
from schemas.registry import resolve

CALLER = "extract_accuracy"
DEFAULT_CREDITS_TOOL = Path.home() / ".claude" / "tools" / "api_credits.py"
# The pipeline's per-attempt output ceiling (llm.pipeline.run_extraction max_tokens).
MAX_OUTPUT_TOKENS = 4096
# Upper bounds in bytes; a BPE token is at least one byte, so bytes bound input tokens.
_REQUEST_OVERHEAD_BYTES = 4096  # structured-output framing, role markers
_RETRY_ERRORS_BYTES = 16384  # the strict-validation error summary appended on attempt 2
_PROVIDERS = {
    "anthropic": {
        "prefix": "ANTHROPIC",
        "pools": ("ESTATE_ANTHROPIC_API_KEY", "ESTATE_ANTHROPIC_API_KEY_2"),
    },
    "openai": {"prefix": "OPENAI", "pools": ("openai",)},
}
# Inherited settings that could route, price, fail over or cap this run differently.
_SCRUBBED_PREFIXES = (
    "LLM_",
    "OPENAI_",
    "ANTHROPIC_",
    "EXTRACT_",
    "FIXTURE_",
    "GATEWAY_",
    "IDEMPOTENCY_",
)


class AdmissionRefused(RuntimeError):
    """The credits ledger refused the reservation; nothing was spent."""


def load_credits(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("estate_api_credits", path)
    if spec is None or spec.loader is None or not path.is_file():
        raise FileNotFoundError(f"credits tool not found: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def model_prices(policy: Mapping[str, Any], provider: str, model: str) -> tuple[Decimal, Decimal]:
    """The highest per-million input/output price for `model` across the caller's pools.

    Fails loud when the caller is unregistered or no allowed pool lists the model: an
    unpriced model must never be bounded at a guessed rate.
    """
    caller = policy.get("callers", {}).get(CALLER)
    if not isinstance(caller, Mapping):
        raise ValueError(f"caller {CALLER!r} is not registered in the credits policy")
    pools = [p for p in _PROVIDERS[provider]["pools"] if p in caller.get("pools", [])]
    prices = []
    for pool in pools:
        entry = policy.get("pools", {}).get(pool, {}).get("models", {}).get(model)
        if isinstance(entry, Mapping):
            prices.append(
                (
                    Decimal(str(entry["input_usd_per_million"])),
                    Decimal(str(entry["output_usd_per_million"])),
                )
            )
    if not prices:
        raise ValueError(f"no {provider} pool allowed for {CALLER!r} lists a price for {model!r}")
    price_in, price_out = max(p[0] for p in prices), max(p[1] for p in prices)
    if price_in <= 0 or price_out <= 0:
        raise ValueError(f"{model!r} prices must be positive")
    return price_in, price_out


def exposure_bound(
    fixtures: list[dict[str, Any]], price_in: Decimal, price_out: Decimal
) -> Decimal:
    """Worst-case USD for the corpus: every fixture takes every attempt at full length."""
    total = Decimal(0)
    for fx in fixtures:
        model_cls = resolve(str(fx["doc_type"]), str(fx["schema_version"]))
        base = (
            len(build_system_prompt(str(fx["doc_type"])).encode())
            + len(json.dumps(model_cls.model_json_schema()).encode())
            + len(str(fx["content"]).encode())
            + _REQUEST_OVERHEAD_BYTES
        )
        for attempt in range(1, MAX_ATTEMPTS + 1):
            # A retry re-sends the content plus the previous output and its error summary.
            tokens_in = base if attempt == 1 else base + MAX_OUTPUT_TOKENS * 4 + _RETRY_ERRORS_BYTES
            total += (
                Decimal(tokens_in) * price_in + Decimal(MAX_OUTPUT_TOKENS) * price_out
            ) / 1_000_000
    return total.quantize(Decimal("0.000001"))


def run_environment(
    base: Mapping[str, str],
    *,
    provider: str,
    model: str,
    api_key: str,
    prices: tuple[Decimal, Decimal],
    cap_usd: Decimal,
    caller_key_hash: str,
    db_path: str,
) -> dict[str, str]:
    prefix = _PROVIDERS[provider]["prefix"]
    env = {k: v for k, v in base.items() if not k.startswith(_SCRUBBED_PREFIXES)}
    env.update(
        {
            "LLM_PROVIDER_MODE": "live",
            "LLM_DEFAULT_PROVIDER": provider,
            "LLM_MAX_RETRIES": "0",
            "GATEWAY_BYPASS": "1",
            f"{prefix}_API_KEY": api_key,
            f"{prefix}_MODEL": model,
            f"{prefix}_PRICE_IN_PER_M": str(prices[0]),
            f"{prefix}_PRICE_OUT_PER_M": str(prices[1]),
            "EXTRACT_BUDGET_USD": str(cap_usd),
            "EXTRACT_API_KEY_SHA256S": caller_key_hash,
            "IDEMPOTENCY_DB_PATH": db_path,
        }
    )
    return env


@contextmanager
def replaced_environment(env: Mapping[str, str]) -> Iterator[None]:
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def settled_spend(report: AccuracyReport, unknown_spend: int) -> Decimal | None:
    """The run's spend when every reached call reported a usable cost, else None (keep the hold).

    `unknown_spend` counts fixtures whose reported cost was absent or zero: a timeout or SDK
    error reports 0.0 although the provider may have billed it, and a zero-cost success can
    mean the provider omitted usage (issue #225). Unknown is never settled as free.
    """
    if unknown_spend or report.n_failed_cost_unknown:
        return None
    return Decimal(str(report.cost_usd_total)).quantize(Decimal("0.000001"))


def admit(
    credits: ModuleType, provider: str, bound: Decimal, run_id: str, *, dry_run: bool
) -> tuple[str, dict[str, Any]]:
    """Reserve `bound` for the run; return (provider key, receipt). Dry runs read no key."""
    try:
        if provider == "anthropic":
            _slot, key, receipt = credits.anthropic_admission(
                CALLER, str(bound), run_id=run_id, dry_run=dry_run
            )
            return key, receipt
        if not dry_run and not credits.openai_credits():
            raise AdmissionRefused("openai credits key file is not provisioned")
        receipt = credits.reserve("openai", CALLER, str(bound), run_id=run_id, dry_run=dry_run)
        return ("" if dry_run else credits.openai_key()), receipt
    except credits.Paused as exc:
        raise AdmissionRefused(str(exc)) from exc


def measure(
    doc_type: str,
    provider: str,
    fixtures: list[dict[str, Any]],
    env: Mapping[str, str],
    caller_key: str,
) -> tuple[AccuracyReport, int]:
    """Score the corpus through an in-process API; return the report and the unknown-spend count."""
    unknown = 0
    with replaced_environment(env):
        # Import after the environment is pinned: api.main builds a default app at import.
        from fastapi.testclient import TestClient

        from api.main import create_app

        with TestClient(create_app()) as client:

            def post(url: str, **kwargs: Any) -> Any:
                # In-process: no socket to time out; the provider SDK timeout still applies.
                kwargs.pop("timeout", None)
                return client.post(url, **kwargs)

            predict = live_predictor("http://testserver", provider, api_key=caller_key, post=post)

            def tracked(fx: dict[str, object]) -> Prediction:
                nonlocal unknown
                try:
                    prediction = predict(fx)
                except PredictionFailed as exc:
                    unknown += not exc.cost_usd
                    raise
                unknown += not prediction.cost_usd
                return prediction

            return run_accuracy(doc_type, provider, tracked, fixtures=fixtures), unknown


def run(
    credits: ModuleType,
    *,
    doc_type: str,
    provider: str,
    model: str,
    live: bool,
    fixtures: list[dict[str, Any]],
    measure_fn: Callable[..., tuple[AccuracyReport, int]] = measure,
    out: Callable[[str], None] = print,
) -> int:
    policy = json.loads(Path(credits.POLICY_FILE).read_text(encoding="utf-8-sig"))
    prices = model_prices(policy, provider, model)
    bound = exposure_bound(fixtures, *prices)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"extract-accuracy-{doc_type}-{provider}-{stamp}"
    out(
        f"{len(fixtures)} REVIEWED {doc_type} fixtures, {provider} {model}: "
        f"worst-case bound ${bound}."
    )
    key, receipt = admit(credits, provider, bound, run_id, dry_run=not live)
    if not live:
        out(
            f"Dry run: admission would accept ${bound} for {CALLER}. "
            "Nothing reserved or spent; pass --live to run."
        )
        return 0
    reservation = receipt["reservation_id"]
    out(f"Reserved ${receipt['max_usd']} as {reservation} (run {run_id}).")
    caller_key = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory() as directory:
        env = run_environment(
            os.environ,
            provider=provider,
            model=model,
            api_key=key,
            prices=prices,
            cap_usd=bound,
            caller_key_hash=hashlib.sha256(caller_key.encode()).hexdigest(),
            db_path=str(Path(directory) / "credits-run.sqlite"),
        )
        try:
            report, unknown = measure_fn(doc_type, provider, fixtures, env, caller_key)
        except BaseException:
            out(f"Run failed: hold {reservation} kept; reconcile it from provider evidence.")
            raise
    spend = settled_spend(report, unknown)
    if spend is None:
        out(f"Spend not fully known: hold {reservation} kept; reconcile it from provider evidence.")
    else:
        credits.reconcile(
            reservation, str(spend), reference=f"{run_id}", evidence="extract-api-cost-usd"
        )
        out(f"Reconciled {reservation} at ${spend}.")
    out(render_markdown(report))
    return 0 if spend is not None else 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--doc-type", choices=sorted(FIXTURE_DIRS), default="invoice")
    parser.add_argument("--provider", choices=sorted(_PROVIDERS), required=True)
    parser.add_argument("--model", required=True, help="must be priced in the caller's credit pool")
    parser.add_argument("--live", action="store_true", help="reserve, spend and reconcile (paid)")
    parser.add_argument("--credits-tool", type=Path, default=DEFAULT_CREDITS_TOOL)
    parser.add_argument("--out", type=Path, help="also write the report here")
    args = parser.parse_args(argv)
    fixtures = load_reviewed_fixtures(args.doc_type)
    if not fixtures:
        print(
            f"no REVIEWED {args.doc_type} fixtures; DRAFT labels are never scored", file=sys.stderr
        )
        return 1
    lines: list[str] = []

    def out(text: str) -> None:
        lines.append(text)
        print(text)

    try:
        code = run(
            load_credits(args.credits_tool),
            doc_type=args.doc_type,
            provider=args.provider,
            model=args.model,
            live=args.live,
            fixtures=fixtures,
            out=out,
        )
    except (AdmissionRefused, ValueError, FileNotFoundError) as exc:
        print(f"credits run refused: {exc}", file=sys.stderr)
        return 2
    if args.out is not None:
        args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return code


if __name__ == "__main__":
    sys.exit(main())
