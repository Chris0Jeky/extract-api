"""The one provider seam. NO other module may import a provider SDK.

Routing is env-only. The seam reads LLM_PROVIDER_MODE (the fixture short-circuit) and
LLM_DEFAULT_PROVIDER (default resolution). OpenAIClient (T02) routes via LLM_BASE_URL +
LLM_API_KEY, except under GATEWAY_BYPASS=1, where it talks to OpenAI directly with
OPENAI_API_KEY and no gateway base URL. AnthropicClient (T09) mirrors this exactly:
same routing, ANTHROPIC_API_KEY under GATEWAY_BYPASS, structured-output JSON text out.
Keeping it all env-driven means the week-10 gateway migration stays an env change,
not a code change. Provider SDKs are imported lazily inside complete() so importing
this module never needs credentials. cost_usd is carried on every result from day
one (ADR 0002).

Real call paths: T02 (OpenAI Responses API, strict json_schema) and T09 (Anthropic
Messages API, structured outputs via output_config); the FixtureClient (T04b) gives
an offline deterministic path for `make smoke` and tests.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, cast

from llm.errors import (
    ProviderError,
    ProviderRefusal,
    ProviderTimeout,
    ProviderTruncation,
    ProviderUnavailable,
)
from llm.schema_utils import sanitize_for_provider

logger = logging.getLogger("extract.llm")

if TYPE_CHECKING:
    from anthropic.types import MessageParam, OutputConfigParam
    from openai.types.responses import ResponseTextConfigParam


@dataclass(frozen=True)
class CompletionResult:
    text: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: float
    stop_reason: str


class LLMClient(Protocol):
    # Read-only in the protocol, so a client may name its provider and model by property
    # (the FailoverClient names whichever provider is serving).
    @property
    def provider(self) -> str: ...

    @property
    def model(self) -> str: ...

    def complete(
        self,
        *,
        system: str,
        prompt: str,
        json_schema: dict[str, object],
        max_tokens: int = 4096,
    ) -> CompletionResult: ...


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    return value or None


def _resolve_credentials(direct_key_env: str) -> tuple[str | None, str | None]:
    """Resolve (base_url, api_key) for a provider client, failing loud on a half-config.

    GATEWAY_BYPASS=1: talk to the provider directly (no gateway base URL, the provider's
    own key, falling back to LLM_API_KEY). Otherwise route through the gateway's LLM_*
    config and FAIL LOUD if either LLM_BASE_URL or LLM_API_KEY is unset: an SDK built with
    base_url=None / api_key=None would silently fall back to the ambient provider key and
    the provider's PUBLIC endpoint, bypassing the gateway entirely (issue #38). Failing
    loud here keeps the non-bypass contract honest rather than leaking a direct call.
    """
    if os.environ.get("GATEWAY_BYPASS") == "1":
        return None, (_env(direct_key_env) or _env("LLM_API_KEY"))
    base_url = _env("LLM_BASE_URL")
    api_key = _env("LLM_API_KEY")
    if base_url is None or api_key is None:
        raise ValueError(
            "gateway (non-bypass) mode requires both LLM_BASE_URL and LLM_API_KEY; set "
            "GATEWAY_BYPASS=1 to call the provider directly with its own key"
        )
    return base_url, api_key


def _float_env(name: str, default: str) -> float:
    raw = os.environ.get(name, default)
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"env {name}={raw!r} is not a valid float") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"env {name}={raw!r} must be a finite, positive number")
    return value


def _float_env_required(name: str) -> float:
    raw = os.environ.get(name)
    if not raw:
        raise ValueError(f"env {name} is required: set the per-model price explicitly")
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"env {name}={raw!r} is not a valid float") from exc
    if not math.isfinite(value) or value <= 0:
        # A non-finite, negative or zero price propagates into cost_usd and then into the
        # budget guard as invalid spend: nan/inf never trips the cap, a negative cost reduces
        # the committed total, and a zero price makes every billed call free to the guard
        # (all fail-open; issue #225). Only live clients read these prices (fixture mode
        # never builds one), so a real price is always required. Reject it loudly here.
        raise ValueError(f"env {name}={raw!r} must be a finite, positive number")
    return value


def _int_env(name: str, default: str) -> int:
    raw = os.environ.get(name, default)
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"env {name}={raw!r} is not a valid int") from exc
    if value < 0:
        raise ValueError(f"env {name}={raw!r} must be a non-negative integer")
    return value


# Framing tokens a provider adds around the system, prompt and schema text (role markers,
# the structured-output wrapper). Generous on purpose: it only feeds the missing-usage ceiling.
_FRAMING_TOKENS = 256


# Far above any context window. A larger count is malformed, and pricing it could overflow.
_MAX_COUNT = 10**12


def _token_count(usage: object, field: str, *, provider: str) -> int | None:
    """Read one usage count. None means the provider omitted it; a malformed value raises."""
    value = getattr(usage, field, None)
    if value is None:
        # The billed amount is unknown (issue #225): the caller bills a ceiling instead of $0,
        # so the budget guard still advances. The credits run counts these reads.
        logger.warning(
            "provider %s response has no usage %s; billing the ceiling",
            provider,
            field,
            extra={"usage_missing": True},
        )
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= _MAX_COUNT:
        # Do not echo an arbitrary upstream value into diagnostics.
        raise ValueError(f"invalid usage {field}")
    return value


def _input_token_ceiling(system: str, prompt: str, json_schema: dict[str, object]) -> int:
    """An upper estimate of the input tokens one call sent, for a response without usage.

    Byte-level BPE tokens each cover at least one UTF-8 byte, so the byte length of the
    text sent bounds its token count; the framing allowance covers what the provider adds.
    """
    sent = system + prompt + json.dumps(json_schema)
    return len(sent.encode("utf-8")) + _FRAMING_TOKENS


def _billed_tokens(
    usage: object,
    *,
    provider: str,
    input_ceiling: int,
    max_tokens: int,
) -> tuple[int, int, str | None]:
    """Input and output tokens to bill, and what was malformed about the usage, if anything.

    A missing or malformed count is never billed as zero: that let spend bypass the budget
    guard (issue #225). The input ceiling bounds the text sent and the output ceiling is the
    request's own max_tokens, so an unknown charge can only be over-counted. The caller
    prices the call first, then fails loud on malformed usage with that cost attached.
    """
    billed: list[int] = []
    invalid: str | None = None
    for field, ceiling in (("input_tokens", input_ceiling), ("output_tokens", max_tokens)):
        try:
            count = _token_count(usage, field, provider=provider)
        except ValueError as exc:
            count, invalid = None, invalid or str(exc)
        billed.append(ceiling if count is None else count)
    return billed[0], billed[1], invalid


def _token_cost(
    tokens_in: int,
    tokens_out: int,
    *,
    provider: str,
    price_in_per_m: float,
    price_out_per_m: float,
) -> float:
    """USD cost from token counts and per-million-token prices.

    Shared by both real providers so the cost formula has one definition.
    """
    try:
        cost = (tokens_in * price_in_per_m + tokens_out * price_out_per_m) / 1_000_000.0
    except OverflowError as exc:
        raise ProviderError(provider=provider, detail="usage cost is not finite") from exc
    if not math.isfinite(cost):
        raise ProviderError(provider=provider, detail="usage cost is not finite")
    return cost


def _first_refusal(response: object) -> str | None:
    """Return the first refusal string in the response output, or None.

    A refusal is a content part of type "refusal" on an output message; scanning
    defensively (getattr) keeps this robust to SDK shape drift.
    """
    for item in getattr(response, "output", None) or []:
        for part in getattr(item, "content", None) or []:
            if getattr(part, "type", None) == "refusal":
                return str(getattr(part, "refusal", "") or "")
    return None


def _anthropic_text(response: object) -> str:
    """Concatenate the text of every text content block on an Anthropic message.

    Structured outputs return the JSON payload as ordinary text blocks
    (content.type == "text"); scanning defensively (getattr) keeps this robust to
    SDK shape drift, exactly as OpenAI's output_text is read for that provider.
    """
    parts: list[str] = []
    for block in getattr(response, "content", None) or []:
        if getattr(block, "type", None) == "text":
            parts.append(str(getattr(block, "text", "") or ""))
    return "".join(parts)


class OpenAIClient:
    """OpenAI structured-output client (Responses API with strict json_schema).

    Returns raw JSON text (ADR 0002): the seam is text-based and the validation-retry
    loop re-validates. cost_usd uses env-configured per-million-token prices so there
    is no committed price table to drift; a gateway may later supply cost directly.
    """

    provider = "openai"

    def __init__(self) -> None:
        # GATEWAY_BYPASS=1: talk to OpenAI directly with the provider-specific key and no
        # gateway base URL. Otherwise route through the gateway's LLM_* config (an env flip
        # at the week-10 migration), failing loud on a half-config so a missing gateway
        # setup cannot silently degrade into a direct ambient-key call (issue #38).
        # (.env.example documents OPENAI_API_KEY as the direct, not-through-gateway credential.)
        self.base_url, self.api_key = _resolve_credentials("OPENAI_API_KEY")
        self.model = os.environ.get("OPENAI_MODEL", "")
        # Per-million-token prices (USD). REQUIRED and explicit: defaulting would bill
        # every model at one model's rate, silently producing wrong cost_usd. The
        # operator must set the prices for their OPENAI_MODEL. Fails loud if unset.
        self.price_in_per_m = _float_env_required("OPENAI_PRICE_IN_PER_M")
        self.price_out_per_m = _float_env_required("OPENAI_PRICE_OUT_PER_M")
        # Bound the synchronous call so a slow provider cannot pin a worker for the
        # SDK default (~600s). max_retries bounds the multiplier on transient errors.
        self.timeout_s = _float_env("LLM_REQUEST_TIMEOUT_S", "60")
        self.max_retries = _int_env("LLM_MAX_RETRIES", "2")

    def complete(
        self,
        *,
        system: str,
        prompt: str,
        json_schema: dict[str, object],
        max_tokens: int = 4096,
    ) -> CompletionResult:
        # Lazy, and the ONLY place a provider SDK is imported (gateway-seam rule).
        import openai
        from openai import OpenAI

        sent_schema = sanitize_for_provider(json_schema)
        text_format = {
            "format": {
                "type": "json_schema",
                "name": "extraction",
                "schema": sent_schema,
                "strict": True,
            }
        }
        start = time.perf_counter()
        try:
            # Construction can also raise (e.g. a missing/invalid api_key -> OpenAIError),
            # so it is inside the try and mapped to the taxonomy like the call itself.
            # This per-call client owns a connection pool. Close it on success and failure;
            # SDK resource cycles otherwise retain sockets until cyclic GC runs.
            with OpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=self.timeout_s,
                max_retries=self.max_retries,
            ) as client:
                response = client.responses.create(
                    model=self.model,
                    instructions=system,
                    input=prompt,
                    text=cast("ResponseTextConfigParam", text_format),
                    max_output_tokens=max_tokens,
                )
        except openai.APITimeoutError as exc:
            raise ProviderTimeout(provider=self.provider, detail=str(exc)) from exc
        except openai.APIConnectionError as exc:
            raise ProviderUnavailable(provider=self.provider, detail=str(exc)) from exc
        except openai.APIStatusError as exc:
            if exc.status_code >= 500:
                raise ProviderUnavailable(provider=self.provider, detail=str(exc)) from exc
            raise ProviderError(provider=self.provider, detail=str(exc)) from exc
        except openai.APIError as exc:
            raise ProviderError(provider=self.provider, detail=str(exc)) from exc
        except openai.OpenAIError as exc:
            # Base SDK error (e.g. construction/config failures) that is not an APIError.
            raise ProviderError(provider=self.provider, detail=str(exc)) from exc
        latency_ms = (time.perf_counter() - start) * 1000.0

        # Read usage and price the call BEFORE the failure ladder: a refusal or a
        # truncation is a completed, BILLED response, so its cost must be attached to the
        # raised error or the budget guard would under-count the most expensive failures.
        tokens_in, tokens_out, invalid_usage = _billed_tokens(
            getattr(response, "usage", None),
            provider=self.provider,
            input_ceiling=_input_token_ceiling(system, prompt, sent_schema),
            max_tokens=max_tokens,
        )
        cost_usd = self._cost_usd(tokens_in, tokens_out)
        if invalid_usage is not None:
            raise ProviderError(provider=self.provider, detail=invalid_usage, cost_usd=cost_usd)

        status = getattr(response, "status", None)
        # Fail loud on every non-success outcome, in order, so a provider fault is
        # never silently returned as an empty-but-valid extraction.
        refusal = _first_refusal(response)
        if refusal is not None:
            raise ProviderRefusal(provider=self.provider, reason=refusal, cost_usd=cost_usd)
        if status in {"failed", "cancelled"}:
            err = getattr(response, "error", None)
            detail = str(getattr(err, "message", None) or status)
            raise ProviderError(
                provider=self.provider, detail=f"response {status}: {detail}", cost_usd=cost_usd
            )
        if status == "incomplete":
            details = getattr(response, "incomplete_details", None)
            reason = str(getattr(details, "reason", None) or "unknown")
            if reason == "content_filter":
                raise ProviderRefusal(provider=self.provider, reason=reason, cost_usd=cost_usd)
            raise ProviderTruncation(provider=self.provider, reason=reason, cost_usd=cost_usd)

        text = str(getattr(response, "output_text", "") or "")
        if not text.strip():
            raise ProviderError(
                provider=self.provider,
                detail="empty completion (no output text)",
                cost_usd=cost_usd,
            )

        return CompletionResult(
            text=text,
            model=getattr(response, "model", None) or self.model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            stop_reason=str(status or "completed"),
        )

    def _cost_usd(self, tokens_in: int, tokens_out: int) -> float:
        # Missing usage arrives here as the ceiling, never as 0 tokens (issue #225). A real
        # gateway-supplied cost override lands with the gateway work.
        return _token_cost(
            tokens_in,
            tokens_out,
            provider=self.provider,
            price_in_per_m=self.price_in_per_m,
            price_out_per_m=self.price_out_per_m,
        )


class AnthropicClient:
    """Anthropic structured-output client (Messages API with output_config json_schema).

    Mirrors OpenAIClient: returns raw JSON text (ADR 0002) for the validation-retry
    loop to re-validate, and prices cost_usd from env-configured per-million-token
    rates so there is no committed table to drift. Structured outputs place the JSON
    in a text content block, so the seam reads it like any other completion.
    """

    provider = "anthropic"

    def __init__(self) -> None:
        # Mirror OpenAI exactly: GATEWAY_BYPASS=1 talks to Anthropic directly with the
        # provider key and no gateway base URL; otherwise route through the LLM_* gateway
        # config (an env flip at the week-10 migration), failing loud on a half-config so a
        # missing gateway setup cannot silently degrade into a direct ambient-key call (#38).
        self.base_url, self.api_key = _resolve_credentials("ANTHROPIC_API_KEY")
        self.model = os.environ.get("ANTHROPIC_MODEL", "")
        # Per-million-token prices (USD). REQUIRED and explicit for the same reason as
        # OpenAI: a silent default would bill every model at one rate and report a wrong
        # cost_usd. The operator must set the prices for their ANTHROPIC_MODEL.
        self.price_in_per_m = _float_env_required("ANTHROPIC_PRICE_IN_PER_M")
        self.price_out_per_m = _float_env_required("ANTHROPIC_PRICE_OUT_PER_M")
        # Same call bounds as OpenAI so a slow provider cannot pin a worker.
        self.timeout_s = _float_env("LLM_REQUEST_TIMEOUT_S", "60")
        self.max_retries = _int_env("LLM_MAX_RETRIES", "2")

    def complete(
        self,
        *,
        system: str,
        prompt: str,
        json_schema: dict[str, object],
        max_tokens: int = 4096,
    ) -> CompletionResult:
        # Lazy, and the ONLY place the Anthropic SDK is imported (gateway-seam rule).
        import anthropic
        from anthropic import Anthropic

        sent_schema = sanitize_for_provider(json_schema)
        output_config: OutputConfigParam = {
            "format": {"type": "json_schema", "schema": sent_schema}
        }
        messages: list[MessageParam] = [{"role": "user", "content": prompt}]
        start = time.perf_counter()
        try:
            # Construction is inside the try so any SDK error it raises is mapped to the
            # taxonomy like the call itself. Close the per-call connection pool on every
            # outcome, mirroring OpenAI rather than leaving sockets to cyclic GC.
            with Anthropic(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=self.timeout_s,
                max_retries=self.max_retries,
            ) as client:
                response = client.messages.create(
                    model=self.model,
                    system=system,
                    messages=messages,
                    max_tokens=max_tokens,
                    output_config=output_config,
                )
        except anthropic.APITimeoutError as exc:
            raise ProviderTimeout(provider=self.provider, detail=str(exc)) from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderUnavailable(provider=self.provider, detail=str(exc)) from exc
        except anthropic.APIStatusError as exc:
            if exc.status_code >= 500:
                raise ProviderUnavailable(provider=self.provider, detail=str(exc)) from exc
            raise ProviderError(provider=self.provider, detail=str(exc)) from exc
        except anthropic.APIError as exc:
            raise ProviderError(provider=self.provider, detail=str(exc)) from exc
        except anthropic.AnthropicError as exc:
            # Base SDK error (e.g. construction/config failures) that is not an APIError.
            raise ProviderError(provider=self.provider, detail=str(exc)) from exc
        latency_ms = (time.perf_counter() - start) * 1000.0

        # Read usage and price the call BEFORE the failure ladder, mirroring the OpenAI
        # path: a refusal or a truncation is a completed, BILLED response, so its cost is
        # attached to the raised error and the budget guard does not under-count it.
        tokens_in, tokens_out, invalid_usage = _billed_tokens(
            getattr(response, "usage", None),
            provider=self.provider,
            input_ceiling=_input_token_ceiling(system, prompt, sent_schema),
            max_tokens=max_tokens,
        )
        cost_usd = _token_cost(
            tokens_in,
            tokens_out,
            provider=self.provider,
            price_in_per_m=self.price_in_per_m,
            price_out_per_m=self.price_out_per_m,
        )
        if invalid_usage is not None:
            raise ProviderError(provider=self.provider, detail=invalid_usage, cost_usd=cost_usd)

        stop_reason = getattr(response, "stop_reason", None)
        # Fail loud on every non-success stop, in order, so a provider fault is never
        # silently returned as an empty-but-valid extraction. A "refusal" stop means the
        # model declined; max_tokens / pause_turn / model_context_window_exceeded all mean
        # the answer is incomplete and this synchronous single-shot seam cannot continue it
        # (Anthropic's guidance is to treat the context-window stop as truncation).
        if stop_reason == "refusal":
            # Surface the provider's refusal diagnostic like the OpenAI path does. Only the
            # bounded category enum (cyber/bio/frontier_llm/reasoning_extraction) is
            # propagated; the free-text explanation is left out to avoid echoing model
            # content back into an error body.
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None)
            raise ProviderRefusal(
                provider=self.provider, reason=str(category or "refusal"), cost_usd=cost_usd
            )
        if stop_reason in {"max_tokens", "pause_turn", "model_context_window_exceeded"}:
            raise ProviderTruncation(
                provider=self.provider, reason=str(stop_reason), cost_usd=cost_usd
            )

        text = _anthropic_text(response)
        if not text.strip():
            raise ProviderError(
                provider=self.provider,
                detail="empty completion (no output text)",
                cost_usd=cost_usd,
            )

        return CompletionResult(
            text=text,
            model=getattr(response, "model", None) or self.model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            stop_reason=str(stop_reason or "end_turn"),
        )


class FixtureClient:
    """Deterministic in-process client for offline smoke + tests (T04b).

    Returns canned JSON text (no network, no key, cost 0). The validation-retry pipeline
    validates it exactly as it would a real provider's output, so `make smoke` and the
    endpoint tests exercise the full path offline. The canned text comes from the caller
    (FIXTURE_CANNED_TEXT, read in get_client). An empty canned text is a misconfiguration
    and fails loud rather than masquerading as an empty-but-valid extraction.
    """

    provider = "fixture"

    def __init__(self, canned_text: str = "", *, latency_ms: int = 0) -> None:
        self.model = "fixture"
        self._canned_text = canned_text
        self._latency_ms = latency_ms

    def complete(
        self,
        *,
        system: str,
        prompt: str,
        json_schema: dict[str, object],
        max_tokens: int = 4096,
    ) -> CompletionResult:
        if not self._canned_text.strip():
            raise ProviderError(
                provider=self.provider,
                detail="FixtureClient has no canned text (set FIXTURE_CANNED_TEXT)",
            )
        started = time.perf_counter()
        if self._latency_ms:
            time.sleep(self._latency_ms / 1000)
        return CompletionResult(
            text=self._canned_text,
            model=self.model,
            tokens_in=0,
            tokens_out=0,
            cost_usd=0.0,
            latency_ms=(time.perf_counter() - started) * 1000,
            stop_reason="completed",
        )


class FailoverClient:
    """Serve from an alternate provider when the primary is down.

    Fails over only on an outage: a timeout, a 5xx, or no connection (ProviderTimeout,
    ProviderUnavailable). A refusal, a truncation or a 4xx is the request's own outcome and
    propagates unchanged. Once failed over, the rest of the request (the validation retry
    included) stays on the alternate, and `provider`/`model` name it, so meta.provider says
    who actually served. The primary's billed cost, if any, and its elapsed time are carried
    into the result (or into the alternate's error) so neither the budget nor the latency
    under-counts. One failover per request; the alternate's own outage propagates.
    """

    def __init__(self, primary: LLMClient, alternate: LLMClient) -> None:
        self._active = primary
        self._alternate = alternate
        self.failed_over_from: str | None = None

    @property
    def provider(self) -> str:
        return self._active.provider

    @property
    def model(self) -> str:
        return self._active.model

    def complete(
        self,
        *,
        system: str,
        prompt: str,
        json_schema: dict[str, object],
        max_tokens: int = 4096,
    ) -> CompletionResult:
        started = time.perf_counter()
        try:
            return self._active.complete(
                system=system, prompt=prompt, json_schema=json_schema, max_tokens=max_tokens
            )
        except (ProviderTimeout, ProviderUnavailable) as exc:
            if self.failed_over_from is not None:
                raise
            primary_cost = exc.cost_usd
            self.failed_over_from = self._active.provider
            # Provider names and the error class only: upstream detail can echo content.
            logger.warning(
                "provider %s unavailable (%s); failing over to %s",
                self.failed_over_from,
                type(exc).__name__,
                self._alternate.provider,
            )
            self._active = self._alternate
        try:
            result = self._active.complete(
                system=system, prompt=prompt, json_schema=json_schema, max_tokens=max_tokens
            )
        except ProviderError as exc:
            exc.cost_usd += primary_cost
            raise
        return dataclasses.replace(
            result,
            cost_usd=result.cost_usd + primary_cost,
            latency_ms=(time.perf_counter() - started) * 1000.0,
        )


_PROVIDERS = ("openai", "anthropic")


def _provider_client(name: str) -> LLMClient:
    if name == "openai":
        return OpenAIClient()
    return AnthropicClient()


def _ready_alternate(name: str) -> LLMClient:
    """Build the fallback client and refuse one that could not serve: construction alone
    accepts a missing key or model and would defer that failure to the first outage."""
    client = _provider_client(name)
    prefix = name.upper()
    if not getattr(client, "api_key", None):
        raise ValueError(
            f"LLM_FALLBACK_PROVIDER={name!r} has no API key ({prefix}_API_KEY or LLM_API_KEY)"
        )
    if not client.model:
        raise ValueError(f"LLM_FALLBACK_PROVIDER={name!r} has no model ({prefix}_MODEL)")
    return client


def _fallback_provider(primary: str) -> str | None:
    """LLM_FALLBACK_PROVIDER: the provider that serves a `default` request in an outage."""
    raw = os.environ.get("LLM_FALLBACK_PROVIDER") or None
    if raw is None:
        return None
    if raw not in _PROVIDERS:
        raise ValueError(f"unknown provider: {raw!r} (from LLM_FALLBACK_PROVIDER)")
    if raw == primary:
        raise ValueError(
            f"LLM_FALLBACK_PROVIDER={raw!r} is the default provider itself; name the other one"
        )
    return raw


def get_client(provider: str) -> LLMClient:
    """Resolve a provider client from env + the request's provider field.

    A `default` request fails over to LLM_FALLBACK_PROVIDER on an outage, when that is set.
    An explicitly named provider is the caller's choice and is never swapped for another.
    """
    if os.environ.get("LLM_PROVIDER_MODE") == "fixture":
        raw = os.environ.get("FIXTURE_LATENCY_MS", "0")
        if not raw.isascii() or not raw.isdecimal():
            raise ValueError(f"FIXTURE_LATENCY_MS must be a non-negative integer; got {raw!r}")
        return FixtureClient(os.environ.get("FIXTURE_CANNED_TEXT", ""), latency_ms=int(raw))
    resolved = provider
    if provider == "default":
        # Both providers have real call paths now (T02 OpenAI, T09 Anthropic); openai
        # remains the default by the locked decision, overridable per deployment via env.
        # `or` (not a get default) so an empty LLM_DEFAULT_PROVIDER= also falls back.
        resolved = os.environ.get("LLM_DEFAULT_PROVIDER") or "openai"
    if resolved in _PROVIDERS:
        primary = _provider_client(resolved)
        fallback = _fallback_provider(resolved) if provider == "default" else None
        if fallback is None:
            return primary
        # Built eagerly, so a misconfigured alternate (no key, no prices) fails every request
        # loudly now rather than surfacing for the first time in the middle of an outage.
        return FailoverClient(primary, _ready_alternate(fallback))
    # Name the EFFECTIVE bad value (`resolved`), not `provider`: on the "default" path `provider`
    # is the literal "default" (a valid request value) while `resolved` holds the actual offending
    # token, so interpolating `provider` would send a misconfigured LLM_DEFAULT_PROVIDER diagnosis
    # to the wrong place. Surface the env source on that path so the operator checks the right knob.
    if provider == "default":
        raise ValueError(f"unknown provider: {resolved!r} (from LLM_DEFAULT_PROVIDER)")
    raise ValueError(f"unknown provider: {resolved!r}")
