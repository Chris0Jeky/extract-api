# extract-api runbook: deploy, verify, roll back, rotate

How to put extract-api on Render (primary, ADR 0005) and run it there. Nothing in this repository
provisions anything: every step below that creates an account, a service, a secret or a domain is
the owner's, and none of it costs money until the Render service exists. Railway, the maintained
alternate, is at the end.

The moving parts:

| Piece | Where | What it does |
| --- | --- | --- |
| Image | `ghcr.io/chris0jeky/extract-api` | Built once per main commit by `.github/workflows/image.yml`: smoked, scanned, SBOM'd, attested, tagged `sha-<commit>`; `main` moves only to a proven digest |
| Service | Render, from `render.yaml` | One Starter instance, 1 GB disk at `/data`, health check `/readyz`, fixture mode until go-live |
| Deploy | `.github/workflows/deploy.yml` | Verifies provenance, deploys one digest, waits for `/readyz` to report it with caller auth configured, checks keyless rejection, one store and one fixture extraction |
| Logs | Render's log stream | One JSON line per event; one `extract.access` line per request (`docs/ops/OBSERVABILITY.md`) |
| Sizing | `docs/ops/SIZING.md` | Starter with `EXTRACT_MAX_CONCURRENCY=4`, measured |

Pull requests build and smoke a local image, then run the same Grype fixed-critical gate as
main without registry credentials. Both image jobs retain `image.sarif` as an
`image-scan-<commit>-<job>` artifact even when that gate fails. Main still attests and moves
its tag only after successful smoke and scan proof; a report artifact is not deployable proof.

The certifi security floor is `2026.10.19` for
[GHSA-6q48-6c7w-9gw2](https://github.com/certifi/python-certifi/security/advisories/GHSA-6q48-6c7w-9gw2).
That release removes the affected emSign G3 trust root while retaining unaffected roots.
Keep the declared floor and lock aligned, and resolve a scan failure rather than lowering
the threshold or adding an ignore rule.

## 1. One-time setup (owner)

Do these in order. `tasks/BACKLOG.md` (M5) tracks them.

**1.1 Make the image public.** The first main build after the image pipeline merged created the
package as private (GitHub's default). Render pulls it anonymously, and public packages cost
nothing. On GitHub: your profile, Packages, `extract-api`, Package settings, Danger zone, Change
visibility, Public. Check from a machine logged out of GHCR:

```bash
docker logout ghcr.io && docker pull ghcr.io/chris0jeky/extract-api:main
```

**1.2 Protect the `production` environment before it holds any secret.** The deploy workflow names
it, and GitHub creates an unprotected one on first use, so create it yourself first. Repository
Settings, Environments, New environment `production`: add yourself as a required reviewer, and
under deployment branches choose "Selected branches" with only `main`.

**1.3 Create the Render service.** Render dashboard, New, Blueprint, connect
`Chris0Jeky/extract-api`. Render reads `render.yaml` and prompts for each `sync: false` value: the
provider keys, models and prices, and `EXTRACT_API_KEY_SHA256S`. Leave the provider values blank, or
enter `unset` if Render insists on a value: fixture mode reads none of them, and going live
(section 4) replaces them. Do 1.5 first and enter its hash for `EXTRACT_API_KEY_SHA256S`: without
a hash the service refuses every extraction, and deployment verification fails in either mode.
This creates the Starter service ($7 a month) and its 1 GB disk ($0.25 a month) in Frankfurt, and
deploys the current `main` image.

**1.4 Wire the deploy workflow.** In the Render service's Settings, copy the Deploy Hook URL and the
service's `onrender.com` URL. In the GitHub `production` environment add:

- secret `RENDER_DEPLOY_HOOK_URL`: the deploy hook URL (it is a credential: anyone holding it can
  redeploy the service);
- variable `EXTRACT_API_BASE_URL`: `https://<service>.onrender.com`;
- variable `EXTRACT_API_SMOKE_MODE`: `fixture`;
- secret `EXTRACT_API_KEY`: the caller key from 1.5 (the plain key, not its hash). The fixture smoke
  sends it as the bearer key, and the workflow refuses to start without it in `fixture` mode.

**1.5 Create the first caller key.** `/v1/extract` requires `Authorization: Bearer <key>`. The
service stores only the SHA-256 hash of each key, in the secret `EXTRACT_API_KEY_SHA256S`
(owner decision `extract-api-caller-auth`). One command makes a key and its hash:

```bash
python3 -c 'import hashlib,secrets;k=secrets.token_urlsafe(32);print("key :",k);print("hash:",hashlib.sha256(k.encode()).hexdigest())'
```

Give the `key` to the caller (and, once, to the GitHub secret `EXTRACT_API_KEY` in 1.4) and keep it
nowhere else: not in a file, a commit or a chat. Put the `hash` in Render's `EXTRACT_API_KEY_SHA256S`.
The value is a comma-separated list of 64-character hex digests, so it can hold several (section 6.1).
The service rejects a malformed entry at startup without echoing it, so a plain key pasted where
the hash belongs fails the deploy instead of being stored.

## 2. Deploy

Deploy a commit whose image pipeline succeeded on main:

```bash
gh run list -R Chris0Jeky/extract-api --workflow image.yml --branch main --status success --limit 1 --json headSha --jq ".[0].headSha"
```

```bash
gh workflow run deploy.yml -R Chris0Jeky/extract-api -f revision=<that sha> -f target=render
```

Approve the run when GitHub asks (the environment's required reviewer). The workflow refuses an image
that `image.yml` did not build and attest on main for that exact commit, and a revision from before
the live spend-cap guard. It deploys the image by digest,
then waits up to ten minutes for `/readyz` to answer 200 with that revision,
`"caller_auth_configured":true` and `"budget_configured":true` (in every mode, so set
`EXTRACT_BUDGET_USD` on the host first; `render.yaml` sets 2.00). It also requires a keyless extraction to return 401
`unauthorized`, ten samples of `/readyz` to name the same `idempotency_store_id`, and, in fixture
mode, one extraction to return exactly the labelled `invoice_0001` record. Its job summary records the
previously deployed revision, which is the rollback target.

A Render deploy stops the old instance before starting the new one (a disk rules out overlap), so
expect a short gap. Render allows in-flight requests up to 60 s to finish (`maxShutdownDelaySeconds`);
work terminated before its successful response was committed is not stored, so a client's
retry with the same `Idempotency-Key` runs, and bills, again. Deploy when traffic is quiet.

A caller disconnect alone does not cancel the synchronous provider worker: it can finish and
commit a successful response, which a later same-key retry replays. Provider SDK clients are
scoped to one completion attempt and close their connection pools on success or failure;
cleanup does not depend on cyclic garbage collection. Provider failures and terminal schema
validation failures are not stored, so their keys remain retryable.

## 3. Verify by hand

```bash
curl -s https://<service>.onrender.com/readyz
```

Ready looks like `{"status":"ready","revision":"<sha>","idempotency_store_id":"<id>","provider_mode":"fixture","caller_auth_configured":true,"budget_configured":true,"budget_uncapped_opt_out":false}`.
`caller_auth_configured` reports whether the service loaded at least one caller-key hash at
startup; it exposes no key or hash material. An empty configuration reports `false` while
the store probe can still return 200, so deployment verification requires `true` explicitly.
`/healthz` and `/readyz` need no key. Prove the key check from outside:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://<service>.onrender.com/v1/extract          # 401
curl -s -w ' %{http_code}\n' -X POST https://<service>.onrender.com/v1/extract -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{}'   # 422 validation_failed, so past the check
```

A 401 body is `{"error":"unauthorized",...}` with `WWW-Authenticate: Bearer`, for a missing, malformed
or wrong key alike. A 500 `internal_error` on `/v1/extract` with the detail "not configured to serve
extractions" means `EXTRACT_API_KEY_SHA256S` holds no hash: the log line `holds no key hash` says so
at startup. Fix the secret; nothing else is wrong.
A 500 `internal_error` from `/readyz` means the store cannot write, `IDEMPOTENCY_TTL_HOURS` is not a
whole number of at least 1 or, in live mode, no spend cap is set. The log line `readiness probe failed` names the cause: no disk at `/data` ("not on a persistent
mount"), a disk the app cannot write, or "live mode without a spend cap" (set `EXTRACT_BUDGET_USD`).
The local/dev opt-out `EXTRACT_BUDGET_UNCAPPED=1` never makes live mode ready. The
`idempotency_store_id` should stay the same across deploys; a new one means the disk was replaced
and the 24-hour replay window restarted.

## 4. Go live (needs the caller-key change deployed)

Caller authentication is built (owner decision `extract-api-caller-auth`, answered (a) 2026-10-10)
but a revision only protects the service once it is deployed with at least one hash in
`EXTRACT_API_KEY_SHA256S` (1.5). Until a deployed revision answers 401 to a keyless request (section 3),
keep the service in fixture mode: a live provider behind a public URL without it would let anyone
spend on your provider account. When it does:

1. First, set the GitHub variable `EXTRACT_API_SMOKE_MODE` to `live`, before any further deploy:
   with `fixture` still set, a deploy's smoke extraction would reach the live provider. With
   `live`, CI never calls a paid provider; the deploy checks readiness, caller auth and the
   store. Its keyless request uses an invalid payload, which cannot reach a provider even
   if the authentication gate regresses.
2. In Render's environment for the service: delete `LLM_PROVIDER_MODE` and `FIXTURE_CANNED_TEXT`;
   set `OPENAI_API_KEY` (and/or `ANTHROPIC_API_KEY`), the model ids and the four per-million-token
   prices for the models you chose, from the provider's own pricing page; keep
   `EXTRACT_API_KEY_SHA256S` set. For failover, configure both providers and set
   `LLM_FALLBACK_PROVIDER` to the one that is not `LLM_DEFAULT_PROVIDER` (`.env.example`).
   A failed-over call can take up to twice `LLM_REQUEST_TIMEOUT_S` x (`LLM_MAX_RETRIES` + 1) before
   it answers; the access line's `failed_over_from` names the provider that was down. Keep
   `EXTRACT_BUDGET_USD` set: it caps spend per process lifetime (it resets on every restart). In
   live mode an unset or 0 cap fails closed: `/readyz` answers 500 and `/v1/extract` refuses before
   any provider call. Never set `EXTRACT_BUDGET_UNCAPPED` on a deploy; it is the local/dev opt-out.
3. Saving environment changes redeploys the service, and Render does not document whether that
   redeploy keeps the digest the deploy hook set or re-pulls the service's `:main` tag. So
   re-run the deploy workflow (section 2) with the revision you mean to run: it pins the digest
   and verifies it.
4. Check `/readyz` reports `"provider_mode":"live"`, `"caller_auth_configured":true` and
   `"budget_configured":true`,
   then make one real extraction yourself and
   read its `extract.access` log line for `result`, `cost_usd` and `duration_ms`.

## 5. Roll back

Dispatch the deploy workflow again with the previous revision, the "Rollback target" in the failed or
regretted run's job summary:

```bash
gh workflow run deploy.yml -R Chris0Jeky/extract-api -f revision=<previous sha> -f target=render
```

It is the same path as a deploy, so the same proofs run. A revision from before the live spend-cap guard is refused before
the host switches ("Refuse a revision without the spend-cap guard"); roll back to a later one. Rolling back never touches the disk: the
idempotency tables are created with `CREATE TABLE IF NOT EXISTS`, and an older revision ignores
tables it does not know. In an emergency with GitHub unavailable, Render's dashboard can roll back
to a previous deploy; that reuses the deploy's image, which is safe because the workflow always
deploys by digest. The dashboard skips the spend-cap guard, so pick only a deploy whose image was built from a
revision that has it (the guard landed in #221).

## 6. Rotate secrets

Each rotation is: create the new value, switch to it, check, revoke the old one. No secret is ever
written to a file, a commit, a command line or a chat.

| Secret | Create | Switch | Check | Revoke |
| --- | --- | --- | --- | --- |
| Provider API key | The provider's console | Render environment (restarts the service) | `/readyz`, then the next real request's access line shows `result: ok` | The provider's console |
| `RENDER_DEPLOY_HOOK_URL` | Render service Settings, regenerate the deploy hook | GitHub `production` environment secret | The next deploy run reaches "Verify the deployed revision" | Confirm in Render that only the new hook exists |
| `RAILWAY_PROJECT_TOKEN` | Railway project Settings, Tokens | GitHub `production` environment secret | The next Railway deploy run | Delete the old token in Railway |
| Caller API key | Section 6.1: a new key and its hash | Add the hash to `EXTRACT_API_KEY_SHA256S`, beside the old one | A request with each key reaches the service | Remove the old hash |

### 6.1 Rotating a caller key without downtime

`EXTRACT_API_KEY_SHA256S` takes several hashes at once, so old and new keys overlap. Hashes are not
secrets in the way keys are, but keep them out of commits all the same.

1. Make the new key and hash (1.5). Keep the old hash.
2. Set `EXTRACT_API_KEY_SHA256S` to `<old hash>,<new hash>` in Render and let it restart. Both keys
   work now, so callers using the old key notice nothing beyond the restart gap.
3. Check the new key with the second `curl` in section 3. Update the GitHub secret `EXTRACT_API_KEY`
   and move each caller to the new key.
4. Set `EXTRACT_API_KEY_SHA256S` to `<new hash>` alone and restart. The old key now gets 401; check
   it with the first `curl` using the old key.

To revoke a leaked key at once, skip to step 4 with the leaked hash removed.

Changing a Render environment value redeploys the instance (a short gap, as in a deploy); re-run
the deploy workflow with the running revision afterwards, as in section 4 step 3, so the image is
the verified digest. Rotate the deploy hook
whenever anyone who should not have it may have seen it: it can redeploy, though only images that
exist in GHCR.

## 7. Domain

`api.deliverasoft.com` is reserved for this service in agent-hq's DNS plan
(`registry/hosting/dns-plan.json`: a CNAME to the Render hostname, not proxied, so Render's own
certificate and health checks see real traffic). It waits on the owner buying deliverasoft.com.
After that: add the custom domain in the Render service's Settings, create the CNAME at the DNS
provider, wait for Render to issue the certificate, then change `EXTRACT_API_BASE_URL` to
`https://api.deliverasoft.com`.

## 8. Railway (alternate)

Railway runs the same image. Its config-as-code (`railway.json`) only applies to a service built
from the repository, so for the promoted image set the same values in the dashboard:

1. New project, Deploy from Docker image, `ghcr.io/chris0jeky/extract-api:main` (public, step 1.1).
   In the service's Networking settings, generate a public domain: that is `EXTRACT_API_BASE_URL`.
2. Add a volume mounted at `/data`. Leave `RAILWAY_RUN_UID` unset: the image starts as root, repairs
   the volume's ownership and drops to uid 10001 itself.
3. Settings: one replica (Railway refuses replicas with a volume anyway), health check path
   `/readyz`, restart on failure, no sleeping.
4. Variables: the same names and values as `render.yaml`'s `envVars`, including fixture mode,
   `EXTRACT_MAX_CONCURRENCY=4` for a 512 MB limit (16 at 1 GB) and `EXTRACT_BUDGET_USD`.
   `railway.json` cannot carry variables, so the cap lives only here; live mode without it is
   not ready.
5. GitHub `production` environment: secret `RAILWAY_PROJECT_TOKEN` (a project token: the narrowest
   Railway credential), variables `RAILWAY_SERVICE_ID` and `RAILWAY_ENVIRONMENT_ID`, plus the same
   `EXTRACT_API_BASE_URL` and `EXTRACT_API_SMOKE_MODE`. Then deploy with `-f target=railway`.

The workflow's Railway step updates the service's image through Railway's public API; Railway
documents that field only for service creation, so the first Railway deploy is also the proof of
that step. If it fails, the error is loud and nothing changed.

## 9. Watching it

The five signals (`docs/ops/OBSERVABILITY.md`): readiness from `/readyz` (Render's health check, and
an external probe once the domain exists); request rate, errors and latency from `extract.access`
lines; CPU and memory from Render's metrics against `docs/ops/SIZING.md`; disk from Render's disk
metrics; backup does not apply, because `/data` holds only the disposable 24-hour replay cache.
Keep `LOG_LEVEL` at `INFO` in production (the access lines are INFO), and never set `OPENAI_LOG` or
`ANTHROPIC_LOG`: the SDKs then log request bodies.
