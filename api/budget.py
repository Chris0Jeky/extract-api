"""Per-run USD budget guard.

Caps cumulative LLM spend for the running process against EXTRACT_BUDGET_USD. Once the
committed total reaches the cap, further extractions fail loud with `budget_exceeded` (402)
*before* spending more. A negative value is a misconfiguration and fails loud (it would
otherwise silently disable the money guard).

Live mode needs a cap. Against a paid provider (any LLM_PROVIDER_MODE but `fixture`), an unset
or 0 cap fails closed: `/readyz` is not ready and `/v1/extract` refuses with internal_error
before any provider call. The one way to run live without a cap is the named opt-out
EXTRACT_BUDGET_UNCAPPED=1, meant for local and dev use: `/v1/extract` then runs, but `/readyz`
stays not ready, so a platform health check never takes an uncapped instance live. Setting it
beside a cap is a contradiction and fails loud. Fixture mode never spends, so it needs neither.

Reserve-reconcile NOTE (a deliberate v1 simplification, flagged for review): this guard
checks the COMMITTED total before a call and adds the actual cost after (the "reconcile"
step); it does not pre-reserve an estimated cost. So under high concurrency a small
overshoot past the cap is possible (bounded by the number of in-flight calls). A stricter
reserve-with-estimate (the full Hero-1 pattern) is a future refinement if needed.
"""

from __future__ import annotations

import logging
import math
import os
import threading

from api.errors import ErrorCode, ExtractError

logger = logging.getLogger("extract.api")


class BudgetGuard:
    """Thread-safe cumulative-spend cap for one process run."""

    def __init__(self, cap_usd: float, *, uncapped: bool = False) -> None:
        self._cap = cap_usd
        # The named opt-out (EXTRACT_BUDGET_UNCAPPED=1): live spend with no cap, on purpose.
        self._uncapped = uncapped
        self._spent = 0.0
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self._cap > 0.0

    @property
    def uncapped(self) -> bool:
        return self._uncapped

    def require_for_live(self) -> None:
        """Fail closed when a paid provider would run with no cap and no named opt-out."""
        if self.enabled or self._uncapped:
            return
        logger.error(
            "live mode without a spend cap: set EXTRACT_BUDGET_USD, or EXTRACT_BUDGET_UNCAPPED=1"
            " for local or dev use"
        )
        raise ExtractError(ErrorCode.internal_error, detail="the spend cap is not configured")

    def check(self) -> None:
        """Raise budget_exceeded if the committed spend has reached the cap (no-op if disabled)."""
        if not self.enabled:
            return
        with self._lock:
            spent = self._spent
        if spent >= self._cap:
            # Log the exact figures server-side; keep the client body free of budget config.
            logger.warning("budget exceeded: spent $%.4f of $%.4f cap", spent, self._cap)
            raise ExtractError(
                ErrorCode.budget_exceeded, detail="the per-run budget has been reached"
            )

    def add(self, cost_usd: float) -> None:
        """Reconcile the actual cost of a completed call into the committed total."""
        with self._lock:
            self._spent += cost_usd

    @property
    def spent_usd(self) -> float:
        with self._lock:
            return self._spent


def _uncapped_from_env() -> bool:
    raw = os.environ.get("EXTRACT_BUDGET_UNCAPPED", "")
    if raw not in {"", "0", "1"}:
        raise ValueError(f"env EXTRACT_BUDGET_UNCAPPED={raw!r} must be 0 or 1")
    return raw == "1"


def budget_from_env() -> BudgetGuard:
    """Build a BudgetGuard from EXTRACT_BUDGET_USD and the EXTRACT_BUDGET_UNCAPPED opt-out.

    Unset or 0 means no cap (live mode then needs the opt-out); negative or non-finite errors.
    """
    uncapped = _uncapped_from_env()
    raw = os.environ.get("EXTRACT_BUDGET_USD", "")
    if not raw:
        return BudgetGuard(0.0, uncapped=uncapped)
    try:
        cap = float(raw)
    except ValueError as exc:
        raise ValueError(f"env EXTRACT_BUDGET_USD={raw!r} is not a valid float") from exc
    if not math.isfinite(cap) or cap < 0:
        # nan/inf parse fine but would silently disable (nan: not > 0) or never trip (inf) the
        # guard; a finite negative ALSO silently disables it (enabled is cap > 0). An
        # explicitly-configured cap must be a finite, non-negative number -> fail loud (mirroring
        # llm.client._float_env_required, issue #66). 0 (or unset) means no cap.
        raise ValueError(f"env EXTRACT_BUDGET_USD={raw!r} must be a finite, non-negative number")
    if cap > 0 and uncapped:
        raise ValueError(
            "env EXTRACT_BUDGET_UNCAPPED=1 contradicts EXTRACT_BUDGET_USD: set a cap or the opt-out"
        )
    return BudgetGuard(cap, uncapped=uncapped)
