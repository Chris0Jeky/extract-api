# extract-api

> I make LLM systems cheap, reliable, and provably valuable in production.

A strict-schema LLM extraction service that turns documents into validated
structured data and reports per-field accuracy across two providers (OpenAI and
Anthropic). It uses Pydantic v2 strict models with a validation-retry loop that
appends the exact failure list back to the model, and it fails loudly instead of
silently coercing. Both providers sit behind one thin `llm/client.py` seam, so
moving onto an LLM gateway later is an environment change, not a rewrite.

## Numbers pending: measured, not promised

The headline artifact is the accuracy table (per-field exact-match rate,
null-handling correctness, and hallucinated-field rate across two providers, with
cost and p50/p95 latency). It is produced by a deterministic harness with no LLM
judges. Until those numbers exist this README leads with this block, never a
capability claim.

First measurement (2026-12-18, the 10 reviewed invoices only, one attempt each):
on a small sample, OpenAI `gpt-6.3-astra` 100.0% field exact-match, Anthropic `claude-sonnet-5-5`
97.3%, averaging $0.0021 and $0.0044 per document. Job postings are not measured yet. Detail:
[evals/reports/2026-12-18-invoice-credits.md](evals/reports/2026-12-18-invoice-credits.md).

## API contract

```
POST /v1/extract
Headers: Authorization: Bearer <api key>      // required; see "Caller authentication"
         Idempotency-Key: <client uuid>
Body: {
  "doc_type": "invoice" | "uk_job_posting",
  "schema_version": "v1",
  "content": "<document text, or a base64 PDF when content_format is pdf_base64>",
  "content_format": "text" | "pdf_base64",   // optional, default "text"
  "provider": "openai" | "anthropic" | "default"
}
// PDF callers MUST set "content_format": "pdf_base64"; otherwise the base64 is treated
// as literal text. PDF text is extracted with PyMuPDF (no OCR).

200 OK:
{ "data": { ...validated fields... },
  "meta": { "provider", "model", "schema_version", "attempts", "replayed",
            "field_confidence", "cost_usd", "latency_ms" } }

422 Unprocessable Entity (terminal provider-validation retry):
{ "error": "validation_failed",
  "detail": "extraction failed strict validation after 2 attempt(s)",
  "attempts": 2,
  "cost_usd": 0.0024,   // total billed spend across both attempts, env-priced
  "trail": [
    [ { "loc", "type", "msg" } ],
    [ { "loc", "type", "msg" } ]
  ] }

422 Unprocessable Entity (pre-request validation):
{ "error": "validation_failed", "detail": "request validation failed" }
// Malformed requests (a body that cannot be decoded included) and empty or oversized content
// fail before any provider call.
// Only the terminal provider-validation 422 includes cost_usd.
// Harness reports split successful/failed request spend. If a failed response omits
// cost_usd (older servers), the report labels known spend and unknown failed spend.

409 Conflict:
{ "error": "idempotency_conflict" }   // same key, different payload hash

401 Unauthorized (header: WWW-Authenticate: Bearer):
{ "error": "unauthorized", "detail": "a valid API key is required (Authorization: Bearer <key>)" }
// Missing, malformed and wrong keys are indistinguishable. Checked before the body is read.
```

### Caller authentication

`/v1/extract` requires `Authorization: Bearer <key>`. The service holds only SHA-256 hashes of the
keys, in `EXTRACT_API_KEY_SHA256S` (comma-separated hex digests; two or more may be valid at once, so
a key rotates without downtime). A service started with no hash refuses every extraction with a
500 `internal_error` instead of serving unauthenticated. Only `/healthz` and `/readyz` need no key: every other path, unknown ones included, answers 401 without one (guard by default, so no spelling of the path can skip the check).
See the [operations runbook](docs/ops/RUNBOOK.md) for creating a key and its hash (section 1.5)
and rotating keys (section 6.1).
The `--live` accuracy harness, the load test and the Docker smoke read the caller key from the
`EXTRACT_API_KEY` environment variable.

Idempotency: `Idempotency-Key` + `sha256(payload)` is stored with the response.
For a successful response, same key + same hash replays the stored response with
`meta.replayed: true`, preserves the original `meta.cost_usd`, and makes no provider
call or new provider spend. Same key + different hash is a 409; TTL 24h. A concurrent
same-key request waits for the one in flight, then replays it or gets the 409, so duplicates
make one provider call (#42). That lock is per process; the image pins one uvicorn worker on one
store (ADR 0004), and the cross-replica reservation in ADR 0004 waits for a shared store.
Expired rows are swept when the store opens and hourly from the serving path.

Invoice line-item quantities must be finite numbers. NaN, infinity and numeric
overflow fail strict validation and enter the existing validation-retry loop.

`field_confidence` is a presence-only **heuristic** (1.0 for a present value, 0.0 for an
explicit null), not a calibrated probability. The README will say so wherever the
numbers appear.

## Error taxonomy

Every non-200 carries exactly one error code, including framework routing errors.
Observed frequencies are filled in from the accuracy run (numbers pending). One code is
**reserved** (`low_confidence`): it has a fixed status and renders correctly, but no live
request path emits it yet because confidence-gating is unbuilt.

| error | HTTP | meaning | frequency |
| --- | --- | --- | --- |
| `validation_failed` | 422 | output failed strict validation twice, or a malformed request | TBD |
| `low_confidence` | 422 | confidence below threshold (reserved: confidence-gating not built) | n/a (reserved) |
| `unsupported_doc_type` | 422 | no schema for (doc_type, schema_version), or an out-of-Literal doc_type | TBD |
| `provider_error` | 502 | provider call failed | TBD |
| `provider_timeout` | 504 | provider call timed out | TBD |
| `budget_exceeded` | 402 | per-run USD cap (EXTRACT_BUDGET_USD) reached | TBD |
| `idempotency_conflict` | 409 | same key, different payload | TBD |
| `internal_error` | 500 | unexpected or unmapped server error | TBD |
| `not_found` | 404 | no such route | TBD |
| `method_not_allowed` | 405 | wrong HTTP method for the route | TBD |
| `unauthorized` | 401 | missing, malformed or wrong API key on `/v1/extract` | TBD |

## Non-goals

Async job queue; OCR (text and pre-extracted PDF text only); more than two doc
types in v1; LLM-judge scoring; calibrated confidence; per-caller accounts, quotas
and multi-tenancy (one shared key set gates access; the gateway owns budgets).

## Status

The invoice and job-posting API paths, both provider adapters, strict validation
and retry trail, SQLite replay, PDF text extraction, budget accounting, caller
auth, and deterministic accuracy scoring are implemented. The fixture pool has
10 REVIEWED invoices plus 20 DRAFT invoices and 20 DRAFT job postings. DRAFT
fixtures are excluded from scoring. `uv run make accuracy-rehearsal` echoes
reviewed labels through the API with zero provider cost to verify orchestration.

The scorer includes conditional hallucination and null-handling correctness rates:
both use expected-null fields in usable, schema-valid predictions, with failed
records reported separately as exclusions. Exact null matches earn exact-match
credit; failed records do not. Rehearsal results do not measure provider accuracy.

The harness rejects malformed cost, latency and provider metadata even when the
extracted record is valid. It preserves independently known failed-request spend.
Report-file targets are checked before live requests; completed reports replace
the target atomically, and stdout remains available as a separate sink. See the
[offline verification notes](docs/testing/MANUAL_VERIFICATION.md).

Invoices are measured on both providers (see the block above); job postings still
need human-reviewed fixtures (T15) before a paid run, so the "Numbers pending"
block stays until the full table (T17, T20) exists. Hosting
provisioning and gateway trace evidence also remain open. Tasks live in
`tasks/BACKLOG.md`; the current handoff is `docs/STATUS.md`.

Deployment verification requires `/readyz` to report startup-captured
`caller_auth_configured: true`, followed by a keyless extraction probe returning
401. The probe uses an invalid `{}` body to prevent provider work on an auth
regression. In live mode `/readyz` is not ready (500) and `/v1/extract` refuses until
`EXTRACT_BUDGET_USD` sets a spend cap; `budget_configured` reports it. The named local/dev opt-out
`EXTRACT_BUDGET_UNCAPPED=1` lets `/v1/extract` run uncapped but keeps `/readyz` not ready. See `docs/ops/RUNBOOK.md` for the operational steps.

## First run (offline)

From the repository root, with uv and make installed:

```sh
uv sync --locked --extra dev
uv run make smoke
```

The first command downloads the dependencies, so it needs a network connection once.
The smoke itself is offline: it starts the API in-process with a temporary
SQLite store, fixture responses and a throwaway caller key. No `.env`, running server or provider
credentials are needed. It checks liveness, caller authentication, extraction,
strict validation and idempotent replay. See the
[manual verification guide](docs/testing/MANUAL_VERIFICATION.md) for further checks.

## Development

```
uv run make help        # list targets
uv run make dev         # run the API locally (uvicorn)
uv run make test        # pytest with coverage
uv run make typecheck   # mypy strict
uv run make smoke       # deterministic offline smoke (no paid model calls)
```

Maintenance tools include an [offline ISO-4217 membership audit](docs/ops/CURRENCY_AUDIT.md)
and [packaged Python security probes](docs/ops/RUNTIME_SECURITY.md). The currency audit
reports differences for review; it does not change the accepted v1 codes. Image CI
records the runtime probes as evidence alongside the existing vulnerability scan.

## Deploy (Docker)

```sh
cp .env.example .env      # first setup only; never commit .env
```

Before starting Compose, generate a caller key as shown in section 1.5 of the
[operations runbook](docs/ops/RUNBOOK.md) and set `EXTRACT_API_KEY_SHA256S` in
`.env` to its hash. Keep the plain key out of `.env`; send it as
`Authorization: Bearer <key>` when calling the API. Set the provider credentials
and per-model prices only if you intend to make live provider calls, or configure
fixture mode as described below.

```sh
docker compose up -d      # builds the image, serves on :8200, healthcheck hits /healthz
```

Check that `GET /readyz` reports `caller_auth_configured: true` before testing
extractions. A green liveness check alone does not verify caller-key setup.

The image is `python:3.13-slim` with runtime dependencies installed by uv 0.14.0 from the
committed `uv.lock` (`--locked`, without development dependencies). A stale lock fails the image
build rather than resolving project ranges. No OCR system libraries are installed by design.
Provider routing is env-only, so the future gateway migration is a change to `.env`
(`LLM_BASE_URL` + `LLM_API_KEY`), not to the image or compose file. For a paid-call-free check,
set `LLM_PROVIDER_MODE=fixture` + `FIXTURE_CANNED_TEXT=<canned model output>` in `.env` and the
container serves `/v1/extract` deterministically offline. `FIXTURE_CANNED_TEXT` must be a JSON
string that validates against the requested `doc_type`/`schema_version` (e.g. a valid `invoice.v1`
object); arbitrary text will fail the validation-retry loop and return a 422, by design.

The image starts as root only long enough for its entrypoint to fix ownership of the `/data`
mount, then runs the app as the unprivileged `extract` user (uid 10001, no capabilities), and
defaults `IDEMPOTENCY_DB_PATH` to `/data/idempotency.sqlite`. Compose mounts its named `idempotency-data` volume at `/data` and
forces the same path over the relative local default in `.env`, so replay records survive container
replacement or recreation while that volume is retained. `docker compose down --volumes`
intentionally destroys those replay records.

## Deploy (hosted)

CI builds one image per main commit, smokes it, scans it, attests it and publishes it to
`ghcr.io/chris0jeky/extract-api`; a dispatch-only workflow promotes a chosen commit's image by
digest to Render (`render.yaml`, primary) or Railway (`railway.json`). One instance, a disk at
`/data`, readiness at `/readyz`, at most `EXTRACT_MAX_CONCURRENCY` extractions in flight (4 on a
512 MB instance, measured in `docs/ops/SIZING.md`). The decision is ADR 0005; the steps, rollback
and secret rotation are `docs/ops/RUNBOOK.md`. Nothing is provisioned yet.

## License

Current releases are licensed under the GNU General Public License version 3 only
(`GPL-3.0-only`). See `LICENSE`. Versions published before 12 August 2026 remain
available under their existing MIT grant; see `RELICENSING.md` and `LICENSES/MIT.txt`.

Dependencies and any future externally sourced fixtures retain their own terms.
Adding real or anonymised source material requires a separate provenance and
licence-compatibility review; it does not inherit the GPL automatically.
