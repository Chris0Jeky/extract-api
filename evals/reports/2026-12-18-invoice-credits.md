# Invoice accuracy, two providers (2026-12-18)

Measured on the 10 REVIEWED invoice fixtures through `scripts/credits_accuracy_run.py` (estate API credits, caller `extract_accuracy`, owner approval recorded on agent-hq decision `extract-api-paid-accuracy-run-20261218`). One provider per run, no failover, no SDK retries; deterministic scoring, no LLM judge. Job postings have no REVIEWED fixtures yet and are not measured.

| provider | model | exact-match | hallucinated-field rate | null-handling | failed | cost | p50 / p95 provider-call latency |
| --- | --- | --- | --- | --- | --- | --- | --- |
| anthropic | claude-sonnet-5-5 | 97.3% (107/110) | 6.9% (2/29) | 93.1% (27/29) | 0/10 | $0.0444 | 1812 / 4051 ms |
| openai | gpt-6.3-astra | 100.0% (110/110) | 0.0% (0/29) | 100.0% (29/29) | 0/10 | $0.0212 | 3254 / 6345 ms |

Every request took one attempt. Ledger settlements: anthropic reservation `deebb08ffa7b48ecbad8ba4f0392a700` reconciled at $0.044370 (bound $1.733396), openai `50a60d66a50c4f6fa48d1a1bcbb6ad5c` at $0.021242 (bound $1.733396). Latency is provider-call time (`latency_ms`), not end-to-end request time; with 10 samples the nearest-rank p95 is the slowest call, and the first request of each run took longer end to end (17.8 s Anthropic, 7.9 s OpenAI, client start-up included). Ten fixtures is a small sample: one field error moves exact-match by about 0.9 points.

## Full wrapper output

10 REVIEWED invoice fixtures, anthropic claude-sonnet-5-5: worst-case bound $1.733396.
Reserved $1.733396 as deebb08ffa7b48ecbad8ba4f0392a700 (run extract-accuracy-invoice-anthropic-20261218T171748Z).
Reconciled deebb08ffa7b48ecbad8ba4f0392a700 at $0.044370.
### invoice / anthropic

- fixtures scored: 10 (0 failed extraction(s))
- overall exact-match: 97.3% (107/110)
- hallucinated-field rate: 6.9% (2/29)
- null-handling correctness: 93.1% (27/29)
- null-metric denominator: expected-null fields in usable records; 0 failed expected-null field(s) excluded (failed fields remain in overall exact-match without credit)
- cost (all billed requests): $0.0444 (successful: $0.0444; failed: $0.0000) | latency p50/p95 (successful): 1812/4051 ms

Correct nulls are included in exact-match; failed nulls receive no exact-match credit.

| field | exact-match | mismatch | missed | hallucinated | correct null | failed null |
| --- | --- | --- | --- | --- | --- | --- |
| `buyer_name` | 100% (10/10) | 0 | 0 | 0 | 7 | 0 |
| `currency` | 100% (10/10) | 0 | 0 | 0 | 0 | 0 |
| `due_date` | 100% (10/10) | 0 | 0 | 0 | 6 | 0 |
| `invoice_number` | 100% (10/10) | 0 | 0 | 0 | 0 | 0 |
| `issue_date` | 100% (10/10) | 0 | 0 | 0 | 0 | 0 |
| `line_items` | 70% (7/10) | 1 | 0 | 2 | 3 | 0 |
| `subtotal_minor` | 100% (10/10) | 0 | 0 | 0 | 0 | 0 |
| `tax_minor` | 100% (10/10) | 0 | 0 | 0 | 3 | 0 |
| `total_minor` | 100% (10/10) | 0 | 0 | 0 | 0 | 0 |
| `vendor_name` | 100% (10/10) | 0 | 0 | 0 | 0 | 0 |
| `vendor_tax_id` | 100% (10/10) | 0 | 0 | 0 | 8 | 0 |
10 REVIEWED invoice fixtures, openai gpt-6.3-astra: worst-case bound $1.733396.
Reserved $1.733396 as 50a60d66a50c4f6fa48d1a1bcbb6ad5c (run extract-accuracy-invoice-openai-20261218T171849Z).
Reconciled 50a60d66a50c4f6fa48d1a1bcbb6ad5c at $0.021242.
### invoice / openai

- fixtures scored: 10 (0 failed extraction(s))
- overall exact-match: 100.0% (110/110)
- hallucinated-field rate: 0.0% (0/29)
- null-handling correctness: 100.0% (29/29)
- null-metric denominator: expected-null fields in usable records; 0 failed expected-null field(s) excluded (failed fields remain in overall exact-match without credit)
- cost (all billed requests): $0.0212 (successful: $0.0212; failed: $0.0000) | latency p50/p95 (successful): 3254/6345 ms

Correct nulls are included in exact-match; failed nulls receive no exact-match credit.

| field | exact-match | mismatch | missed | hallucinated | correct null | failed null |
| --- | --- | --- | --- | --- | --- | --- |
| `buyer_name` | 100% (10/10) | 0 | 0 | 0 | 7 | 0 |
| `currency` | 100% (10/10) | 0 | 0 | 0 | 0 | 0 |
| `due_date` | 100% (10/10) | 0 | 0 | 0 | 6 | 0 |
| `invoice_number` | 100% (10/10) | 0 | 0 | 0 | 0 | 0 |
| `issue_date` | 100% (10/10) | 0 | 0 | 0 | 0 | 0 |
| `line_items` | 100% (10/10) | 0 | 0 | 0 | 5 | 0 |
| `subtotal_minor` | 100% (10/10) | 0 | 0 | 0 | 0 | 0 |
| `tax_minor` | 100% (10/10) | 0 | 0 | 0 | 3 | 0 |
| `total_minor` | 100% (10/10) | 0 | 0 | 0 | 0 | 0 |
| `vendor_name` | 100% (10/10) | 0 | 0 | 0 | 0 | 0 |
| `vendor_tax_id` | 100% (10/10) | 0 | 0 | 0 | 8 | 0 |
