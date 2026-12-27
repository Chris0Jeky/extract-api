"""Guard the immutable-image promotion workflows without calling a host or registry."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parent.parent
_WORKFLOWS = _ROOT / ".github" / "workflows"
_DIGEST_REF = "${{ env.IMAGE }}@${{ steps.build.outputs.digest }}"


def _workflow(name: str) -> dict[str, Any]:
    # BaseLoader preserves GitHub's `on` key and lets us compare literal booleans.
    # PyYAML is already in uv.lock through uvicorn; no dependency is added.
    result = yaml.load((_WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert isinstance(result, dict)
    return result


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    return next(step for step in job["steps"] if step.get("name") == name)


def _uses(node: Any) -> list[str]:
    """Every `uses` value in a parsed workflow, however the YAML spells it."""
    if isinstance(node, dict):
        found = [v for k, v in node.items() if k.lower() == "uses" and isinstance(v, str)]
        return found + [ref for value in node.values() for ref in _uses(value)]
    if isinstance(node, list):
        return [ref for item in node for ref in _uses(item)]
    return []


@pytest.mark.parametrize("path", sorted(_WORKFLOWS.glob("*.y*ml")), ids=lambda path: path.name)
def test_every_action_is_pinned_to_a_commit(path: Path) -> None:
    # A tag can be moved to other code after review; a commit SHA cannot. The trailing
    # comment names the version, which is also what Dependabot reads and updates.
    source = path.read_text(encoding="utf-8")
    for reference in _uses(_workflow(path.name)):
        if reference.startswith("./"):
            continue  # an action in this repository moves only with this repository
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", reference), reference
        assert re.search(rf"{re.escape(reference)} # \S+", source), f"{reference}: no version"
    assert "\N{EM DASH}" not in source


def test_the_pin_check_sees_every_spelling_of_uses() -> None:
    steps = "{a: [{uses: a/b@v1}, {'uses': c/d@v2}, {Uses: g/h@v4}], b: {uses: e/f.yml@v3}}"
    found = _uses(yaml.load(steps, Loader=yaml.BaseLoader))
    assert found == ["a/b@v1", "c/d@v2", "g/h@v4", "e/f.yml@v3"]


def test_image_pr_build_is_read_only_and_never_logs_in_or_pushes() -> None:
    image = _workflow("image.yml")
    assert set(image["on"]) == {"push", "pull_request", "workflow_dispatch"}
    assert image["on"]["push"]["branches"] == ["main"]
    assert image["permissions"] == {"contents": "read"}
    assert image["concurrency"]["group"] == "image-${{ github.ref }}"
    local = image["jobs"]["local-image"]
    assert "github.event_name == 'pull_request'" in local["if"]
    assert local.get("permissions", image["permissions"]) == {"contents": "read"}
    assert not any("docker/login-action@" in step.get("uses", "") for step in local["steps"])
    assert not any("secrets." in str(step) for step in local["steps"])
    build = _step(local, "Build once and load locally")
    assert build["with"]["load"] == "true"
    assert build["with"]["push"] == "false"
    assert "docker push" not in str(local)
    assert _step(local, "Smoke the locally built image")["env"]["IMAGE_REF"] == (
        "${{ env.IMAGE }}:sha-${{ github.sha }}"
    )
    published = image["jobs"]["published-image"]
    assert published["if"] == (
        "github.ref == 'refs/heads/main' && "
        "(github.event_name == 'push' || github.event_name == 'workflow_dispatch')"
    )


def test_build_once_per_event_with_revision_labels_and_no_latest() -> None:
    image = _workflow("image.yml")
    assert image["env"]["IMAGE"] == "ghcr.io/chris0jeky/extract-api"
    for job in image["jobs"].values():
        builds = [s for s in job["steps"] if "docker/build-push-action@" in s.get("uses", "")]
        assert len(builds) == 1
        config = builds[0]["with"]
        assert config["build-args"] == "EXTRACT_API_REVISION=${{ github.sha }}"
        assert config["platforms"] == "linux/amd64"
        assert "${{ env.IMAGE }}:sha-${{ github.sha }}" in config["tags"]
        assert "latest" not in config["tags"]
        assert "org.opencontainers.image.revision=${{ github.sha }}" in config["labels"]
        assert "org.opencontainers.image.licenses=GPL-3.0-only" in config["labels"]
        assert "org.opencontainers.image.title=extract-api" in config["labels"]
        assert (
            "org.opencontainers.image.source=https://github.com/Chris0Jeky/extract-api"
            in (config["labels"])
        )
    assert ":main" not in str(image["jobs"]["local-image"])
    # :main moves only after smoke, scan and attestation, and only to the proven digest.
    steps = image["jobs"]["published-image"]["steps"]
    names = [step.get("name", "") for step in steps]
    retag = names.index("Move the main tag to the proven digest")
    assert retag > names.index("Attest the proven image")
    assert ":main" not in str(steps[:retag])


def test_published_digest_is_smoked_scanned_and_attested_after_proof() -> None:
    job = _workflow("image.yml")["jobs"]["published-image"]
    assert job["permissions"] == {
        "contents": "read",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
        "security-events": "write",
    }
    smoke = _step(job, "Pull and smoke the pushed digest")
    assert smoke["env"]["IMAGE_REF"] == _DIGEST_REF
    assert 'docker pull "$IMAGE_REF"' in smoke["run"]
    assert 'python scripts/docker_persistence_smoke.py --image "$IMAGE_REF"' in smoke["run"]
    sbom = _step(job, "Generate SPDX JSON for the pushed digest")["with"]
    assert sbom["image"] == _DIGEST_REF
    assert sbom["format"] == "spdx-json"
    upload = _step(job, "Upload SBOM")["with"]
    assert upload["path"] == sbom["output-file"]
    assert upload["if-no-files-found"] == "error"
    summary = _step(job, "Record image identity")
    assert summary["env"]["SBOM_ARTIFACT"] == upload["name"]
    assert summary["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
    assert '>> "$GITHUB_STEP_SUMMARY"' in summary["run"]
    scan = _step(job, "Scan the pushed digest with Grype")
    assert scan["with"]["image"] == _DIGEST_REF
    assert scan["with"]["severity-cutoff"] == "critical"
    assert scan["with"]["only-fixed"] == "true"
    assert scan["with"]["fail-build"] == "true"
    sarif = _step(job, "Upload SARIF even when the scan fails")
    assert "always()" in sarif["if"]
    assert sarif["with"]["sarif_file"] == scan["with"]["output-file"]
    attest = _step(job, "Attest the proven image")
    assert attest["with"]["subject-name"] == "${{ env.IMAGE }}"
    assert attest["with"]["subject-digest"] == "${{ steps.build.outputs.digest }}"
    assert attest["with"]["push-to-registry"] == "true"
    assert "if" not in attest  # Default success() prevents attesting failed proof.
    assert job["steps"].index(attest) > job["steps"].index(scan) > job["steps"].index(smoke)


def test_deploy_is_dispatch_only_and_serialized_in_production() -> None:
    deploy = _workflow("deploy.yml")
    assert set(deploy["on"]) == {"workflow_dispatch"}
    inputs = deploy["on"]["workflow_dispatch"]["inputs"]
    assert inputs["revision"]["required"] == "true"
    assert inputs["target"]["options"] == ["render", "railway"]
    assert inputs["target"]["default"] == "render"
    assert deploy["concurrency"] == {"group": "deploy-production", "cancel-in-progress": "false"}
    assert len(deploy["jobs"]) == 1
    job = deploy["jobs"]["deploy"]
    assert job["environment"] == "production"
    assert job["permissions"] == {"contents": "read", "packages": "read", "attestations": "read"}
    assert job["steps"][0]["name"] == "Fail loudly unless the target is provisioned"
    assert "not provisioned: $name missing" in job["steps"][0]["run"]
    assert "UNPROTECTED" in (_WORKFLOWS / "deploy.yml").read_text(encoding="utf-8")


def test_deploy_shell_uses_env_for_all_expressions() -> None:
    job = _workflow("deploy.yml")["jobs"]["deploy"]
    assert job["env"]["REVISION"] == "${{ inputs.revision }}"
    assert job["env"]["TARGET"] == "${{ inputs.target }}"
    assert job["env"]["BASE_URL"] == "${{ vars.EXTRACT_API_BASE_URL }}"
    for step in job["steps"]:
        assert "${{" not in step.get("run", ""), step.get("name")


def test_deploy_resolves_verifies_and_promotes_only_a_digest() -> None:
    job = _workflow("deploy.yml")["jobs"]["deploy"]
    validate = _step(job, "Validate revision")
    assert '[[ ! "$REVISION" =~ ^[0-9a-f]{40}$ ]]' in validate["run"]
    assert "exit 1" in validate["run"]
    resolve = _step(job, "Resolve immutable digest")
    assert 'docker buildx imagetools inspect "$IMAGE:sha-$REVISION"' in resolve["run"]
    assert "^sha256:[0-9a-f]{64}$" in resolve["run"]
    assert "image_ref=%s@%s" in resolve["run"]
    verify = _step(job, "Verify build provenance")
    assert 'gh attestation verify "oci://$IMAGE_REF" --repo Chris0Jeky/extract-api' in verify["run"]
    assert "--signer-workflow Chris0Jeky/extract-api/.github/workflows/image.yml" in verify["run"]
    assert "--source-ref refs/heads/main" in verify["run"]
    assert verify["env"]["GH_TOKEN"] == "${{ github.token }}"
    for name in ("Deploy the digest to Render", "Update Railway source and deploy the digest"):
        step = _step(job, name)
        assert step["env"]["IMAGE_REF"] == "${{ steps.resolve.outputs.image_ref }}"
        assert job["steps"].index(step) > job["steps"].index(verify)
    render = _step(job, "Deploy the digest to Render")["run"]
    assert "@uri" in render
    assert '"${RENDER_DEPLOY_HOOK_URL}&imgURL=${encoded}"' in render
    assert "--fail-with-body" in render
    assert "echo" not in render
    railway = _step(job, "Update Railway source and deploy the digest")["run"]
    assert "https://backboard.railway.com/graphql/v2" in railway
    assert "serviceInstanceUpdate" in railway and "serviceInstanceDeployV2" in railway
    assert "source: { image: $image }" in railway
    assert 'jq -n --arg service "$SERVICE_ID"' in railway
    assert railway.count("(.errors // [])") == 2
    assert railway.count("exit 1") == 2


def test_deploy_waits_for_http_200_and_revision_and_gates_fixture_smoke() -> None:
    job = _workflow("deploy.yml")["jobs"]["deploy"]
    previous = _step(job, "Record the previous revision for rollback")
    assert "::warning::" in previous["run"]
    assert "Rollback target:" in previous["run"]
    ready = _step(job, "Verify the deployed revision")["run"]
    assert "SECONDS + 600" in ready
    assert '[[ "$status" == 200 ]]' in ready
    assert (
        ".revision == $revision and .caller_auth_configured == true"
        " and .budget_configured == true" in ready
    )
    assert "gh workflow run deploy.yml -f revision=%s -f target=%s" in ready
    assert "exit 1" in ready
    smoke = _step(job, "Verify one deterministic fixture extraction")
    assert smoke["if"] == "vars.EXTRACT_API_SMOKE_MODE == 'fixture'"
    assert "fixtures/invoices/invoice_0001.json" in smoke["run"]
    assert '[[ "$status" != 200 ]]' in smoke["run"]
    # The endpoint requires a caller key, so the smoke sends one, from a secret, never inline.
    assert smoke["env"]["EXTRACT_API_KEY"] == "${{ secrets.EXTRACT_API_KEY }}"
    assert '-H "Authorization: Bearer $EXTRACT_API_KEY"' in smoke["run"]
    keyless = _step(job, "Verify keyless extraction is rejected")
    assert "if" not in keyless
    assert "EXTRACT_API_KEY" not in keyless.get("env", {})
    assert "Authorization:" not in keyless["run"]
    assert "--data-binary '{}'" in keyless["run"]


def _bash(script: str, variables: dict[str, str]) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    if os.name == "nt":
        # WindowsApps/bash.exe is a WSL launcher, not the Git Bash used by this repo.
        git = shutil.which("git")
        candidate = Path(git).parent.parent / "bin" / "bash.exe" if git else None
        bash = str(candidate) if candidate is not None and candidate.is_file() else None
    if bash is None:
        pytest.skip("bash is required to execute workflow guard steps")
    return subprocess.run(
        [bash, "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        env={**os.environ, **variables},
        capture_output=True,
        text=True,
        check=False,
    )


def _probe_script_result(
    step_name: str, tmp_path: Path, status: int, body: dict[str, Any]
) -> subprocess.CompletedProcess[str]:
    if shutil.which("jq") is None:
        pytest.skip("jq is required to execute deployment probe steps")
    script = _step(_workflow("deploy.yml")["jobs"]["deploy"], step_name)["run"]
    # Stub only the network boundary. The workflow's real jq predicate and shell control
    # flow run locally, including the deadline path, without a deployment or provider call.
    stubs = """
curl() {
  while (( $# )); do
    if [[ "$1" == -o ]]; then
      printf '%s' "$TEST_RESPONSE_JSON" > "$2"
      shift 2
    else
      shift
    fi
  done
  printf '%s' "$TEST_HTTP_STATUS"
}
sleep() { SECONDS=601; }
"""
    return _bash(
        stubs + script,
        {
            "BASE_URL": "https://unused.invalid",
            "REVISION": "a" * 40,
            "PREVIOUS_REVISION": "b" * 40,
            "TARGET": "render",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
            "TEST_HTTP_STATUS": str(status),
            "TEST_RESPONSE_JSON": json.dumps(body),
        },
    )


_CAPPED = {"budget_configured": True}


@pytest.mark.parametrize(
    ("status", "body", "accepted"),
    [
        (200, {"revision": "a" * 40, "caller_auth_configured": True, **_CAPPED}, True),
        (200, {"revision": "a" * 40, "caller_auth_configured": False, **_CAPPED}, False),
        (200, {"revision": "a" * 40, **_CAPPED}, False),
        (200, {"revision": "a" * 40, "caller_auth_configured": "true", **_CAPPED}, False),
        (200, {"revision": "a" * 40, "caller_auth_configured": 1, **_CAPPED}, False),
        (200, {"revision": "a" * 40, "caller_auth_configured": None, **_CAPPED}, False),
        (200, {"revision": "b" * 40, "caller_auth_configured": True, **_CAPPED}, False),
        (500, {"revision": "a" * 40, "caller_auth_configured": True, **_CAPPED}, False),
        # A process without a spend cap must never pass a deploy.
        (
            200,
            {"revision": "a" * 40, "caller_auth_configured": True, "budget_configured": False},
            False,
        ),
        (200, {"revision": "a" * 40, "caller_auth_configured": True}, False),
    ],
)
def test_deploy_requires_the_requested_revision_with_auth_configured(
    tmp_path: Path, status: int, body: dict[str, Any], accepted: bool
) -> None:
    result = _probe_script_result("Verify the deployed revision", tmp_path, status, body)
    assert (result.returncode == 0) is accepted, result.stderr
    if not accepted:
        assert "Rollback:" in result.stderr


@pytest.mark.parametrize(
    ("status", "body", "accepted"),
    [
        (401, {"error": "unauthorized"}, True),
        (200, {"error": "unauthorized"}, False),
        (500, {"error": "internal_error"}, False),
        (401, {"error": "internal_error"}, False),
        (401, {}, False),
    ],
)
def test_deploy_requires_a_keyless_unauthorized_response(
    tmp_path: Path, status: int, body: dict[str, Any], accepted: bool
) -> None:
    result = _probe_script_result("Verify keyless extraction is rejected", tmp_path, status, body)
    assert (result.returncode == 0) is accepted, result.stderr


@pytest.mark.parametrize("revision", ["", "main", "a" * 39, "a" * 41, "A" * 40, "$(exit 0)"])
def test_revision_guard_rejects_invalid_inputs(revision: str) -> None:
    guard = _step(_workflow("deploy.yml")["jobs"]["deploy"], "Validate revision")["run"]
    result = _bash(guard, {"REVISION": revision})
    assert result.returncode != 0
    assert "revision must match" in result.stderr


def test_revision_guard_accepts_a_full_lowercase_sha() -> None:
    guard = _step(_workflow("deploy.yml")["jobs"]["deploy"], "Validate revision")["run"]
    assert _bash(guard, {"REVISION": "0123456789abcdef" * 2 + "01234567"}).returncode == 0


@pytest.mark.parametrize(
    ("target", "missing"),
    [
        ("render", ["EXTRACT_API_BASE_URL", "RENDER_DEPLOY_HOOK_URL"]),
        (
            "railway",
            [
                "EXTRACT_API_BASE_URL",
                "RAILWAY_PROJECT_TOKEN",
                "RAILWAY_SERVICE_ID",
                "RAILWAY_ENVIRONMENT_ID",
            ],
        ),
    ],
)
def test_unprovisioned_dispatch_fails_before_any_deploy(target: str, missing: list[str]) -> None:
    guard = _workflow("deploy.yml")["jobs"]["deploy"]["steps"][0]["run"]
    variables = dict.fromkeys(
        [
            "EXTRACT_API_BASE_URL",
            "RENDER_DEPLOY_HOOK_URL",
            "RAILWAY_PROJECT_TOKEN",
            "RAILWAY_SERVICE_ID",
            "RAILWAY_ENVIRONMENT_ID",
        ],
        "",
    )
    result = _bash(guard, {**variables, "TARGET": target})
    assert result.returncode != 0
    for name in missing:
        assert f"not provisioned: {name} missing" in result.stderr
    assert "EXTRACT_API_SMOKE_MODE must be fixture or live" in result.stderr


@pytest.mark.parametrize("target", ["render", "railway"])
def test_provisioning_guard_accepts_only_the_selected_targets_settings(target: str) -> None:
    guard = _workflow("deploy.yml")["jobs"]["deploy"]["steps"][0]["run"]
    variables = {
        "TARGET": target,
        "EXTRACT_API_BASE_URL": "present",
        "SMOKE_MODE": "fixture",
        "EXTRACT_API_KEY": "present",
    }
    variables.update(
        {"RENDER_DEPLOY_HOOK_URL": "present"}
        if target == "render"
        else {
            "RAILWAY_PROJECT_TOKEN": "present",
            "RAILWAY_SERVICE_ID": "present",
            "RAILWAY_ENVIRONMENT_ID": "present",
        }
    )
    assert _bash(guard, variables).returncode == 0


@pytest.mark.parametrize(("mode", "needs_key"), [("fixture", True), ("live", False)])
def test_fixture_smoke_needs_the_caller_key_before_any_deploy(mode: str, needs_key: bool) -> None:
    # The fixture smoke posts to the key-protected /v1/extract, so a dispatch without the
    # secret must fail up front, not after the new revision is already live. Live mode makes
    # no extraction call and needs no key.
    guard = _workflow("deploy.yml")["jobs"]["deploy"]["steps"][0]["run"]
    variables = {
        "TARGET": "render",
        "EXTRACT_API_BASE_URL": "present",
        "RENDER_DEPLOY_HOOK_URL": "present",
        "SMOKE_MODE": mode,
        "EXTRACT_API_KEY": "",
    }
    result = _bash(guard, variables)
    assert (result.returncode != 0) is needs_key
    assert ("not provisioned: EXTRACT_API_KEY missing" in result.stderr) is needs_key


def test_pr_image_uses_the_same_blocking_security_gate_as_main() -> None:
    image = _workflow("image.yml")
    local = image["jobs"]["local-image"]
    scan = _step(local, "Scan the locally built image with Grype")
    published_scan = _step(image["jobs"]["published-image"], "Scan the pushed digest with Grype")
    assert scan["uses"] == published_scan["uses"]
    assert scan["with"]["image"] == "${{ env.IMAGE }}:sha-${{ github.sha }}"
    for option in ("severity-cutoff", "only-fixed", "fail-build", "output-format", "output-file"):
        assert scan["with"][option] == published_scan["with"][option]
    assert "continue-on-error" not in scan
    assert "if" not in scan
    assert local["steps"].index(scan) > local["steps"].index(
        _step(local, "Smoke the locally built image")
    )


def test_scan_diagnostics_survive_a_failed_gate_without_promoting() -> None:
    for job in _workflow("image.yml")["jobs"].values():
        report = _step(job, "Upload scan report even when the scan fails")
        assert report["if"] == "always() && hashFiles('image.sarif') != ''"
        assert report["with"]["path"] == "image.sarif"
        assert report["with"]["if-no-files-found"] == "error"
        assert report["with"]["name"] == "image-scan-${{ github.sha }}-${{ github.job }}"
    published = _workflow("image.yml")["jobs"]["published-image"]
    for name in ("Attest the proven image", "Move the main tag to the proven digest"):
        step = _step(published, name)
        assert "if" not in step
        assert "continue-on-error" not in step


_MERGES_OR_APPROVES = "|".join(
    (
        r"gh\s+pr\s+(?:merge|review)",
        r"merge_method",
        r"/merge\b",
        r"pulls\.(?:merge|createReview)",
        r"pulls/.*?/(?:reviews|merge)\b",
        r"enablePullRequestAutoMerge|mergePullRequest|addPullRequestReview",
        r"--approve",
        r"^\s*(?:- )?uses:\s*\S*(?:merge|approve)",
    )
)


@pytest.mark.parametrize(
    "line",
    [
        'gh pr merge --auto --merge "$PR_URL"',
        "await github.rest.pulls.merge({ ...context.repo, pull_number: 1 })",
        "await github.rest.pulls.createReview({ event: 'APPROVE' })",
        'gh pr review "$PR_URL" --approve',
        "      - uses: pascalgn/automerge-action@v0",
        "      - uses: hmarr/auto-approve-action@v4",
        "mutation { enablePullRequestAutoMerge(input: {}) { clientMutationId } }",
        "github.request('POST /repos/{owner}/{repo}/pulls/{pull_number}/reviews', {})",
        'curl -X POST "$API/pulls/${{ github.event.pull_request.number }}/reviews"',
    ],
)
def test_merge_guard_catches_each_route(line: str) -> None:
    assert re.search(_MERGES_OR_APPROVES, line, flags=re.IGNORECASE | re.MULTILINE)


def test_merge_guard_allows_the_merge_queue_trigger() -> None:
    # ci.yml runs on merge_group; triggering on the queue merges nothing.
    assert not re.search(_MERGES_OR_APPROVES, "  merge_group:\n", flags=re.IGNORECASE)


def test_no_workflow_merges_a_pull_request() -> None:
    # Every merge goes through ~/.claude/tools/estate_merge.py (AGENTS.md), which a hosted
    # workflow cannot run; a workflow merge would skip its exact-head and journal checks.
    for path in sorted(_WORKFLOWS.glob("*.y*ml")):
        text = path.read_text(encoding="utf-8")
        flags = re.IGNORECASE | re.MULTILINE
        assert not re.search(_MERGES_OR_APPROVES, text, flags=flags), path.name


def test_dependabot_triage_only_comments() -> None:
    workflow = _workflow("dependabot-triage.yml")
    assert workflow["permissions"] == {"pull-requests": "write"}
    job = workflow["jobs"]["triage"]
    assert job["if"] == "github.actor == 'dependabot[bot]'"
    runs = [step["run"] for step in job["steps"] if "run" in step]
    assert len(runs) == 2
    # Each step is exactly one comment command: nothing chained, nothing appended.
    for run in runs:
        assert re.fullmatch(r'gh pr comment "\$PR_URL" --body "[^"$`\\]*"', run.strip()), run
    eligible = _step(
        job, "Mark patch/minor dev + transitive as eligible for the estate merge route"
    )
    assert "estate_merge.py" in eligible["run"]
    # Only patch/minor and only development or transitive dependencies are marked eligible.
    assert eligible["if"].split() == [
        'contains(fromJSON(\'["version-update:semver-patch",',
        '"version-update:semver-minor"]\'),',
        "steps.meta.outputs.update-type)",
        "&&",
        'contains(fromJSON(\'["direct:development",',
        '"indirect"]\'),',
        "steps.meta.outputs.dependency-type)",
    ]


def test_deploy_refuses_a_revision_without_the_spend_cap_guard_before_deploying() -> None:
    job = _workflow("deploy.yml")["jobs"]["deploy"]
    guard = _step(job, "Refuse a revision without the spend-cap guard")
    checkout = next(step for step in job["steps"] if "actions/checkout@" in step.get("uses", ""))
    index = job["steps"].index(guard)
    assert index > job["steps"].index(checkout)
    for name in ("Deploy the digest to Render", "Update Railway source and deploy the digest"):
        assert index < job["steps"].index(_step(job, name))
    assert "grep -q 'budget.require_for_live()' api/main.py" in guard["run"]
    # The guard must stop the job and must read the revision being deployed, not main.
    assert "continue-on-error" not in guard and "if" not in guard
    assert checkout["with"]["ref"] == "${{ inputs.revision }}"
    assert "exit 1" in guard["run"]
    # The guard's marker must exist in this revision, or every deploy of it would be refused.
    assert "budget.require_for_live()" in (_ROOT / "api" / "main.py").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("source", "accepted"),
    [
        ("    if not _fixture_mode():\n        budget.require_for_live()\n", True),
        ("    budget.check()\n", False),
    ],
)
def test_spend_cap_guard_step_runs(tmp_path: Path, source: str, accepted: bool) -> None:
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "main.py").write_text(source, encoding="utf-8")
    script = _step(
        _workflow("deploy.yml")["jobs"]["deploy"], "Refuse a revision without the spend-cap guard"
    )["run"]
    result = _bash('cd "$TEST_DIR"\n' + script, {"TEST_DIR": str(tmp_path)})
    assert (result.returncode == 0) is accepted, result.stderr
    assert ("predates the live spend-cap guard" in result.stderr) is not accepted
