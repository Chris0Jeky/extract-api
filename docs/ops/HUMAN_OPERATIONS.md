# Human operations (GitHub UI steps agents cannot do)

These require repo-admin access in the GitHub UI. Do them once; record the date.

## Branch protection on `main`

- Require a pull request before merging (a single self-review is fine on a solo
  repo).
- Require status checks to pass before merging, and require branches to be up to
  date. Required check: **`lint + types + tests`** (the `quality` job in
  `.github/workflows/ci.yml`). Mark `secret scan (gitleaks)` required too once it
  is confirmed green on this repo.
- Do not allow bypassing the above.

## Auto-merge

- None needed. No workflow merges: `dependabot-triage.yml` only comments, and
  agents merge eligible Dependabot bumps through `estate_merge.py` (AGENTS.md).
  "Allow auto-merge" can stay off.

## Hardening follow-ups

- **Pin action SHAs.** `ci.yml` and `dependabot-triage.yml` currently use
  version tags. Before the repo is public, pin each `uses:` to a commit SHA with
  a `# vX` comment. Dependabot's `github-actions` updates keep them current.
- **gitleaks.** Free for personal/public repos; confirm the first run is green.
  For org use, add a `GITLEAKS_LICENSE` secret.

## The merge gate

Declared once in `.agent-harness/tier.json` and defined by the global laws (see
`AGENTS.md`). This repo is T2: green CI plus global law 2's risk-calibrated review
(a clean connector outcome only for documentation-only or very-low-risk work, otherwise one
fresh-context review), with comments triaged once.
