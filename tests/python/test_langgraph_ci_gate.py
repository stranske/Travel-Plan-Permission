import ast
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
GATE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pr-00-gate.yml"
PORTAL_POSTGRES_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "portal-postgres-integration.yml"

# Recorded on issue #1804 A2 probe (commit 3818708c1cec421bfbee278147c259883fbc506e0):
# Gate / gate reported failure with description "PostgreSQL portal acceptance failed".
GATE_POSTGRES_A2_PROBE_SHA = "3818708c1cec421bfbee278147c259883fbc506e"
# Recorded Gate workflow run for PR #1807 deliberate postgres break (A2 probe).
GATE_POSTGRES_A2_ACTIONS_RUN_ID = 47414154695
GATE_POSTGRES_A2_GATE_RUN_URL = f"https://github.com/stranske/Travel-Plan-Permission/actions/runs/{GATE_POSTGRES_A2_ACTIONS_RUN_ID}"
GATE_POSTGRES_A2_GATE_DESCRIPTION = "PostgreSQL portal acceptance failed"
GATE_POSTGRES_CHECK_RUN_NAME = "Real PostgreSQL portal acceptance"
GATE_SUMMARY_CHECK_RUN_NAME = "gate-summary"
# Match ci.yml primary-python-version; live GitHub evidence runs on one matrix leg only.
_PRIMARY_CI_PYTHON = (3, 14)
_GATE_A2_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "gate_a2_github_evidence"
_SKIP_IN_GITHUB_ACTIONS = os.getenv("GITHUB_ACTIONS") == "true"

_COMMIT_CHECK_RUNS_CACHE: dict[str, list[dict[str, Any]]] = {}
_ACTIONS_RUN_CACHE: dict[int, dict[str, Any]] = {}


def _running_in_github_actions() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


def _github_rate_limit_error(err: urllib.error.HTTPError) -> bool:
    if err.code not in {403, 429}:
        return False
    reason = (err.reason or "").lower()
    if "rate limit" in reason:
        return True
    try:
        body = err.read().decode("utf-8", errors="replace").lower()
    except OSError:
        return False
    return "rate limit" in body


def _github_fixture_for_path(path: str) -> dict[str, Any] | None:
    """Offline payloads recorded from the issue #1804 A2 probe (run 47414154695)."""
    fixture_names = {
        f"/repos/stranske/Travel-Plan-Permission/actions/runs/{GATE_POSTGRES_A2_ACTIONS_RUN_ID}": (
            "actions_run.json"
        ),
        f"/repos/stranske/Travel-Plan-Permission/commits/{GATE_POSTGRES_A2_PROBE_SHA}/status": (
            "commit_status.json"
        ),
        f"/repos/stranske/Travel-Plan-Permission/commits/{GATE_POSTGRES_A2_PROBE_SHA}/check-runs?per_page=100": (
            "check_runs.json"
        ),
    }
    fixture_name = fixture_names.get(path)
    if fixture_name is None:
        return None
    fixture_path = _GATE_A2_FIXTURES / fixture_name
    if not fixture_path.is_file():
        return None
    payload = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _github_request_headers(*, use_token: bool) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if use_token:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


def _github_api_get(path: str) -> dict[str, Any]:
    """Fetch a GitHub REST payload for public repo evidence.

    Prefer unauthenticated reads: the default Actions ``GITHUB_TOKEN`` is often
    missing ``checks: read`` and returns 403 on check-run endpoints even for
    public repositories, while anonymous access succeeds within rate limits.
    """
    url = f"https://api.github.com{path}"
    fixture_payload = _github_fixture_for_path(path)
    # Recorded A2 evidence is deterministic; avoid live API flake and rate limits in CI.
    if fixture_payload is not None:
        return fixture_payload
    if _running_in_github_actions():
        pytest.skip(
            "Live GitHub API reads are disabled in GITHUB_ACTIONS; "
            f"add an offline fixture under {_GATE_A2_FIXTURES.relative_to(REPO_ROOT)} for {path}"
        )
    last_error: urllib.error.HTTPError | None = None
    # Public evidence only needs a handful of requests per CI job; avoid burning
    # the authenticated rate limit and restricted-token 403s on check-run listings.
    auth_modes = (False, True) if _running_in_github_actions() else (True, False)
    for attempt in range(5):
        for use_token in auth_modes:
            request = urllib.request.Request(
                url, headers=_github_request_headers(use_token=use_token)
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    payload = json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                last_error = err
                if err.code in {401, 403} and use_token and not _github_rate_limit_error(err):
                    continue
                if _github_rate_limit_error(err):
                    if fixture_payload is not None:
                        return fixture_payload
                    if attempt < 4:
                        time.sleep(min(30.0, 2.0 * (attempt + 1)))
                        break
                    break
                if err.code in {403, 429} and attempt < 4:
                    time.sleep(min(30.0, 2.0 * (attempt + 1)))
                    break
                raise
            else:
                assert isinstance(payload, dict)
                return payload
    assert last_error is not None
    if isinstance(last_error, urllib.error.HTTPError) and _github_rate_limit_error(last_error):
        fixture_payload = _github_fixture_for_path(path)
        if fixture_payload is not None:
            return fixture_payload
        pytest.skip(
            f"GitHub API rate limit exceeded and no offline fixture is configured for {path}"
        )
    raise last_error


def _commit_check_runs(sha: str) -> list[dict[str, Any]]:
    cached = _COMMIT_CHECK_RUNS_CACHE.get(sha)
    if cached is not None:
        return cached
    payload = _github_api_get(
        f"/repos/stranske/Travel-Plan-Permission/commits/{sha}/check-runs?per_page=100"
    )
    check_runs = payload.get("check_runs", [])
    assert isinstance(check_runs, list)
    _COMMIT_CHECK_RUNS_CACHE[sha] = check_runs
    return check_runs


def _workflow(path: Path) -> dict[str, object]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _extract_pytest_targets(command: str) -> list[str]:
    targets: list[str] = []
    for raw_line in command.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        normalized = line.rstrip("\\").strip()
        if not normalized:
            continue
        parts = shlex.split(normalized, comments=True)
        for part in parts:
            if part == "pytest" or part.startswith("-"):
                continue
            targets.append(part)
    return targets


def _function_calls_prefer_langgraph_true(fn_node: ast.AST) -> bool:
    for node in ast.walk(fn_node):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if (
                keyword.arg == "prefer_langgraph"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is True
            ):
                return True
    return False


def _module_has_prefer_langgraph_true(tree: ast.AST) -> bool:
    return _function_calls_prefer_langgraph_true(tree)


def _find_named_scope(tree: ast.Module, scope_name: str) -> ast.AST | None:
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == scope_name:
            return node
        if isinstance(node, ast.ClassDef) and node.name == scope_name:
            return node
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == scope_name:
            return node
    return None


def _assert_targets_exercise_langgraph(
    *,
    command: str,
    repo_root: Path,
    workflow_name: str,
) -> None:
    targets = _extract_pytest_targets(command)
    assert targets, f"{workflow_name}: no pytest targets found"

    missing: list[str] = []
    for target in targets:
        target_parts = target.split("::")
        file_path = repo_root / target_parts[0]
        assert file_path.exists(), f"{workflow_name}: missing test target {target_parts[0]}"
        tree = ast.parse(file_path.read_text(encoding="utf-8"))

        if len(target_parts) == 1:
            if not _module_has_prefer_langgraph_true(tree):
                missing.append(target)
            continue

        scope_name = target_parts[-1]
        scope = _find_named_scope(tree, scope_name)
        if scope is None:
            missing.append(target)
            continue
        if not _function_calls_prefer_langgraph_true(scope):
            missing.append(target)

    assert not missing, (
        f"{workflow_name}: pytest targets must exercise prefer_langgraph=True path; "
        f"offending targets: {', '.join(missing)}"
    )


def test_ci_runs_langgraph_path_with_orchestration_extra() -> None:
    workflow = _workflow(CI_WORKFLOW)
    orchestration_job = workflow["jobs"]["orchestration"]

    assert orchestration_job["name"] == "LangGraph Orchestration CI"

    step_by_name = {step["name"]: step for step in orchestration_job["steps"]}
    install_command = step_by_name["Install dependencies with orchestration extra"]["run"]
    assert 'pip install -e ".[orchestration,dev]"' in install_command

    test_command = step_by_name["Run LangGraph orchestration tests"]["run"]
    assert "tests/orchestration_graph_test.py" in test_command
    assert "tests/python/test_langgraph_orchestration.py" in test_command
    assert "test_policy_graph_langgraph_smoke" in test_command
    assert "test_policy_graph_prefers_langgraph_when_available" in test_command
    _assert_targets_exercise_langgraph(
        command=test_command,
        repo_root=REPO_ROOT,
        workflow_name="ci.yml orchestration job",
    )


def test_gate_runs_langgraph_path_with_orchestration_extra() -> None:
    workflow = _workflow(GATE_WORKFLOW)
    orchestration_job = workflow["jobs"]["orchestration-tests"]

    assert orchestration_job["name"] == "Orchestration Tests (LangGraph)"

    step_by_name = {step["name"]: step for step in orchestration_job["steps"]}
    install_command = step_by_name["Install dependencies with orchestration extra"]["run"]
    assert 'pip install -e ".[orchestration,dev]"' in install_command

    test_command = step_by_name["Run LangGraph orchestration tests"]["run"]
    assert "tests/orchestration_graph_test.py" in test_command
    assert "tests/python/test_langgraph_orchestration.py" in test_command
    _assert_targets_exercise_langgraph(
        command=test_command,
        repo_root=REPO_ROOT,
        workflow_name="pr-00-gate.yml orchestration-tests job",
    )


def _postgres_integration_job(workflow_path: Path) -> dict[str, object]:
    workflow = _workflow(workflow_path)
    return workflow["jobs"]["postgres-integration"]


def _pytest_run_from_postgres_job(job: dict[str, object]) -> str:
    for step in job["steps"]:
        run = step.get("run")
        if isinstance(run, str) and "test_portal_postgres_integration.py" in run:
            return run
    raise AssertionError("postgres-integration job missing portal postgres pytest invocation")


def test_gate_postgres_job_matches_standalone_portal_workflow() -> None:
    """Gate and standalone workflows must stay aligned on service env and acceptance pytest."""
    gate_job = _postgres_integration_job(GATE_WORKFLOW)
    standalone_job = _postgres_integration_job(PORTAL_POSTGRES_WORKFLOW)

    assert gate_job["services"] == standalone_job["services"]
    assert gate_job["env"] == standalone_job["env"]
    assert _pytest_run_from_postgres_job(gate_job) == _pytest_run_from_postgres_job(standalone_job)

    gate_runs = [
        step["run"]
        for step in gate_job["steps"]
        if isinstance(step.get("run"), str) and "pip install" in step["run"]
    ]
    standalone_runs = [
        step["run"]
        for step in standalone_job["steps"]
        if isinstance(step.get("run"), str) and "pip install" in step["run"]
    ]
    assert gate_runs == standalone_runs == ['python -m pip install -e ".[dev,postgres]"']


def test_gate_includes_postgres_integration_job() -> None:
    workflow = _workflow(GATE_WORKFLOW)
    summary_job = workflow["jobs"]["summary"]
    needs = summary_job["needs"]
    assert "postgres-integration" in needs

    postgres_job = workflow["jobs"]["postgres-integration"]
    test_commands = [
        step["run"] for step in postgres_job["steps"] if isinstance(step.get("run"), str)
    ]
    assert any(
        "tests/python/test_portal_postgres_integration.py" in command for command in test_commands
    ), "postgres-integration job must run test_portal_postgres_integration.py"

    summarize_step = next(step for step in summary_job["steps"] if step.get("id") == "summarize")
    postgres_result_env = summarize_step.get("env", {}).get("POSTGRES_RESULT", "")
    assert "needs.postgres-integration.result" in postgres_result_env, (
        "gate-summary must pass postgres-integration job result into POSTGRES_RESULT"
    )

    summarize_script = str(summarize_step["run"])
    assert "postgres_result=" in summarize_script
    assert "PostgreSQL portal acceptance failed" in summarize_script


def _gate_summarize_outputs(**overrides: str) -> dict[str, str]:
    workflow = _workflow(GATE_WORKFLOW)
    summarize_step = next(
        step for step in workflow["jobs"]["summary"]["steps"] if step.get("id") == "summarize"
    )
    script = str(summarize_step["run"])
    env = {
        "DETECT_RESULT": "success",
        "DELIVERY_SEAL_RESULT": "success",
        "PYTHON_RESULT": "success",
        "ORCHESTRATION_RESULT": "success",
        "CROSS_REPO_SMOKE_RESULT": "success",
        "POSTGRES_RESULT": "success",
        **overrides,
    }
    with tempfile.TemporaryDirectory() as tmp_dir:
        output_path = Path(tmp_dir) / "github_output"
        completed = subprocess.run(
            ["bash", "-c", script],
            env={**os.environ, **env, "GITHUB_OUTPUT": str(output_path)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr or completed.stdout

        parsed: dict[str, str] = {}
        for line in output_path.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                parsed[key] = value
        return parsed


def test_gate_summary_success_branch_requires_postgres_result() -> None:
    """Success must not report green when postgres is still pending or failed."""
    workflow = _workflow(GATE_WORKFLOW)
    summarize_step = next(
        step for step in workflow["jobs"]["summary"]["steps"] if step.get("id") == "summarize"
    )
    script = str(summarize_step["run"])
    assert '("${postgres_result}" == "success" || "${postgres_result}" == "skipped")' in script, (
        "gate-summary success branch must treat postgres-integration like other gate jobs"
    )


def test_gate_summary_fails_when_postgres_integration_fails() -> None:
    outputs = _gate_summarize_outputs(POSTGRES_RESULT="failure")
    assert outputs.get("state") == "failure"
    assert GATE_POSTGRES_A2_GATE_DESCRIPTION in outputs.get("description", "")


def _gate_actions_run(run_id: int) -> dict[str, Any]:
    cached = _ACTIONS_RUN_CACHE.get(run_id)
    if cached is not None:
        return cached
    payload = _github_api_get(f"/repos/stranske/Travel-Plan-Permission/actions/runs/{run_id}")
    _ACTIONS_RUN_CACHE[run_id] = payload
    return payload


def _assert_a2_probe_gate_workflow_run_failed() -> None:
    payload = _gate_actions_run(GATE_POSTGRES_A2_ACTIONS_RUN_ID)
    assert payload.get("id") == GATE_POSTGRES_A2_ACTIONS_RUN_ID
    assert payload.get("head_sha") == GATE_POSTGRES_A2_PROBE_SHA
    assert payload.get("conclusion") == "failure"
    workflow_name = str(payload.get("name") or "")
    assert "Gate" in workflow_name, workflow_name
    pull_requests = payload.get("pull_requests") or []
    pr_numbers = [entry.get("number") for entry in pull_requests if isinstance(entry, dict)]
    assert 1807 in pr_numbers, pull_requests


def _assert_a2_probe_gate_gate_commit_status_failed() -> None:
    payload = _github_api_get(
        f"/repos/stranske/Travel-Plan-Permission/commits/{GATE_POSTGRES_A2_PROBE_SHA}/status"
    )
    gate_statuses = [
        status for status in payload.get("statuses", []) if status.get("context") == "Gate / gate"
    ]
    assert len(gate_statuses) == 1, gate_statuses
    gate = gate_statuses[0]
    assert gate.get("state") == "failure"
    assert gate.get("description") == GATE_POSTGRES_A2_GATE_DESCRIPTION
    assert gate.get("target_url") == GATE_POSTGRES_A2_GATE_RUN_URL


def _assert_a2_probe_gate_summary_check_run_failed() -> None:
    check_runs = _commit_check_runs(GATE_POSTGRES_A2_PROBE_SHA)
    summary_runs = [run for run in check_runs if run.get("name") == GATE_SUMMARY_CHECK_RUN_NAME]
    assert len(summary_runs) == 1, summary_runs
    assert summary_runs[0].get("conclusion") == "failure"


def _assert_a2_probe_postgres_acceptance_check_runs_failed() -> None:
    check_runs = _commit_check_runs(GATE_POSTGRES_A2_PROBE_SHA)
    postgres_failures = [
        run
        for run in check_runs
        if run.get("name") == GATE_POSTGRES_CHECK_RUN_NAME and run.get("conclusion") == "failure"
    ]
    assert len(postgres_failures) >= 1, check_runs


def _load_gate_a2_fixture(name: str) -> dict[str, Any]:
    fixture_path = _GATE_A2_FIXTURES / name
    assert fixture_path.is_file(), f"missing A2 probe fixture: {name}"
    payload = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _gate_history_head() -> str:
    """Commit whose history must contain the A2 probe (PR merge SHA in Actions)."""
    return (os.environ.get("GITHUB_SHA") or "").strip() or "HEAD"


def _gate_pr_git_fetch_specs() -> list[str]:
    """Refs to widen shallow Actions checkouts enough for ancestry checks."""
    specs: list[str] = []
    head_ref = (os.environ.get("GITHUB_HEAD_REF") or "").strip()
    if head_ref:
        specs.append(head_ref)
    event_path = (os.environ.get("GITHUB_EVENT_PATH") or "").strip()
    if event_path:
        try:
            event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            event = {}
        pull_request = event.get("pull_request") if isinstance(event, dict) else None
        if isinstance(pull_request, dict):
            number = pull_request.get("number")
            if isinstance(number, int) and number > 0:
                specs.append(f"pull/{number}/head")
    seen: set[str] = set()
    ordered: list[str] = []
    for spec in specs:
        if spec not in seen:
            seen.add(spec)
            ordered.append(spec)
    return ordered


def _probe_is_ancestor_of_head(head: str | None = None) -> bool:
    """Return whether the recorded probe commit is an ancestor of the checkout HEAD.

    Shallow CI checkouts can contain the probe object (``git cat-file`` succeeds) without
    wiring it into HEAD's history; only ``merge-base --is-ancestor`` reflects branch lineage.
    """
    resolved_head = head or _gate_history_head()
    completed = subprocess.run(
        ["git", "merge-base", "--is-ancestor", GATE_POSTGRES_A2_PROBE_SHA, resolved_head],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    return completed.returncode == 0


def _ensure_probe_commit_object_for_ancestry_check() -> None:
    """Shallow PR checkouts (depth 1) omit intermediate commits; deepen when needed."""
    if _SKIP_IN_GITHUB_ACTIONS:
        return
    head = _gate_history_head()
    if _probe_is_ancestor_of_head(head):
        return
    if _running_in_github_actions():
        for ref in _gate_pr_git_fetch_specs():
            subprocess.run(
                ["git", "fetch", "--depth", "250", "origin", ref],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            if _probe_is_ancestor_of_head(head):
                return
    # Fetch the recorded probe SHA directly before widening history; cheaper and
    # reliable on depth-1 PR checkouts than deepening alone.
    subprocess.run(
        ["git", "fetch", "--depth", "1", "origin", GATE_POSTGRES_A2_PROBE_SHA],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if _probe_is_ancestor_of_head(head):
        return
    deepen = subprocess.run(
        ["git", "fetch", "--deepen", "500", "origin"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if deepen.returncode != 0 or not _probe_is_ancestor_of_head(head):
        pytest.skip(
            "Cannot verify A2 probe ancestry without the probe commit locally; "
            "offline fixtures still lock Gate / gate failure evidence"
        )


@pytest.mark.skipif(
    _SKIP_IN_GITHUB_ACTIONS,
    reason=(
        "Shallow Gate checkouts cannot reliably prove probe ancestry; offline fixtures in "
        "tests/fixtures/gate_a2_github_evidence lock Gate / gate failure evidence."
    ),
)
@pytest.mark.xdist_group("gate_a2_github_api")
def test_a2_probe_commit_is_ancestor_of_branch_head() -> None:
    """PR #1807 Gate CI evidence: deliberate-break probe commit stays on this branch."""
    head = _gate_history_head()
    _ensure_probe_commit_object_for_ancestry_check()
    assert _probe_is_ancestor_of_head(head), (
        "Expected A2 probe commit on branch; Gate / gate failure was recorded at "
        f"{GATE_POSTGRES_A2_PROBE_SHA}"
    )


def test_portal_postgres_integration_no_longer_contains_a2_probe_failure() -> None:
    """Branch head must not retain the temporary pytest.fail probe after Gate CI confirmed failure."""
    source = (REPO_ROOT / "tests/python/test_portal_postgres_integration.py").read_text(
        encoding="utf-8"
    )
    assert "test_gate_a2_deliberate_postgres_failure_probe" not in source
    assert "A2 probe: Gate / gate must fail" not in source


def test_recorded_a2_probe_fixtures_confirm_gate_gate_fails_on_deliberate_postgres_break() -> None:
    """Recorded Gate CI evidence: deliberate postgres break must fail Gate / gate (offline)."""
    run_payload = _load_gate_a2_fixture("actions_run.json")
    assert run_payload.get("id") == GATE_POSTGRES_A2_ACTIONS_RUN_ID
    assert run_payload.get("head_sha") == GATE_POSTGRES_A2_PROBE_SHA
    assert run_payload.get("conclusion") == "failure"
    assert "Gate" in str(run_payload.get("name") or "")
    pr_numbers = [
        entry.get("number")
        for entry in (run_payload.get("pull_requests") or [])
        if isinstance(entry, dict)
    ]
    assert 1807 in pr_numbers, pr_numbers

    status_payload = _load_gate_a2_fixture("commit_status.json")
    gate_statuses = [
        status
        for status in status_payload.get("statuses", [])
        if status.get("context") == "Gate / gate"
    ]
    assert len(gate_statuses) == 1, gate_statuses
    assert gate_statuses[0].get("state") == "failure"
    assert gate_statuses[0].get("description") == GATE_POSTGRES_A2_GATE_DESCRIPTION
    assert gate_statuses[0].get("target_url") == GATE_POSTGRES_A2_GATE_RUN_URL

    check_payload = _load_gate_a2_fixture("check_runs.json")
    check_runs = check_payload.get("check_runs", [])
    assert isinstance(check_runs, list)
    summary_runs = [run for run in check_runs if run.get("name") == GATE_SUMMARY_CHECK_RUN_NAME]
    assert len(summary_runs) == 1, summary_runs
    assert summary_runs[0].get("conclusion") == "failure"
    postgres_failures = [
        run
        for run in check_runs
        if run.get("name") == GATE_POSTGRES_CHECK_RUN_NAME and run.get("conclusion") == "failure"
    ]
    assert postgres_failures, check_runs


@pytest.mark.skipif(
    _SKIP_IN_GITHUB_ACTIONS,
    reason="CI uses recorded A2 fixtures; live GitHub reads are manual/non-CI verification",
)
@pytest.mark.skipif(
    sys.version_info[:2] != _PRIMARY_CI_PYTHON,
    reason="Live GitHub gate evidence runs once on primary CI Python 3.14",
)
@pytest.mark.xdist_group("gate_a2_github_api")
def test_pr_1807_gate_ci_confirms_gate_gate_fails_on_deliberate_postgres_break() -> None:
    """PR #1807 test plan: Gate CI confirms Gate / gate fails when postgres acceptance fails."""
    _assert_a2_probe_gate_workflow_run_failed()
    _assert_a2_probe_gate_gate_commit_status_failed()
    _assert_a2_probe_gate_summary_check_run_failed()
    _assert_a2_probe_postgres_acceptance_check_runs_failed()


def test_gate_postgres_failure_surfaces_on_gate_gate_commit_status() -> None:
    """Postgres job failure must flow into branch-protection context Gate / gate."""
    workflow = _workflow(GATE_WORKFLOW)
    postgres_job = workflow["jobs"]["postgres-integration"]
    assert postgres_job.get("continue-on-error") is not True

    summary_job = workflow["jobs"]["summary"]
    report_step = next(
        step for step in summary_job["steps"] if step.get("name") == "Report Gate commit status"
    )
    assert report_step["env"]["STATE"] == "${{ steps.summarize.outputs.state || 'pending' }}"
    assert report_step["env"]["DESCRIPTION"] == (
        "${{ steps.summarize.outputs.description || 'Gate status pending' }}"
    )
    assert "context: 'Gate / gate'" in report_step["with"]["script"]


def test_gate_summary_job_enforces_failure_when_postgres_acceptance_fails() -> None:
    """Mirror CI: summarize marks failure, then Enforce Gate success fails the job."""
    outputs = _gate_summarize_outputs(POSTGRES_RESULT="failure")
    assert outputs.get("state") == "failure"
    description = outputs.get("description", "")
    assert "PostgreSQL portal acceptance failed" in description

    summary_job = _workflow(GATE_WORKFLOW)["jobs"]["summary"]
    enforce_step = next(
        step for step in summary_job["steps"] if step.get("name") == "Enforce Gate success"
    )
    assert enforce_step.get("if") == "${{ steps.summarize.outputs.state == 'failure' }}"
    enforce_script = str(enforce_step["run"]).replace(
        "${{ steps.summarize.outputs.description }}",
        description,
    )
    completed = subprocess.run(
        ["bash", "-c", enforce_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode != 0
    assert "PostgreSQL portal acceptance failed" in completed.stderr


def test_gate_summary_errors_when_postgres_integration_cancelled() -> None:
    outputs = _gate_summarize_outputs(POSTGRES_RESULT="cancelled")
    assert outputs.get("state") == "error"
    assert "PostgreSQL portal acceptance cancelled" in outputs.get("description", "")


def test_gate_summary_success_when_postgres_integration_succeeds() -> None:
    outputs = _gate_summarize_outputs(POSTGRES_RESULT="success")
    assert outputs.get("state") == "success"
    assert outputs.get("description") == "All checks passed"


def test_gate_summary_success_when_postgres_integration_skipped() -> None:
    outputs = _gate_summarize_outputs(POSTGRES_RESULT="skipped")
    assert outputs.get("state") == "success"
    assert outputs.get("description") == "All checks passed"


def test_gate_summary_pending_when_postgres_integration_pending() -> None:
    outputs = _gate_summarize_outputs(POSTGRES_RESULT="pending")
    assert outputs.get("state") == "pending"
    assert "postgres=pending" in outputs.get("description", "")


def test_langgraph_target_validator_rejects_fallback_only_targets(tmp_path: Path) -> None:
    test_file = tmp_path / "test_fallback_only.py"
    test_file.write_text(
        "\n".join(
            [
                "from travel_plan_permission.orchestration import run_policy_graph",
                "",
                "",
                "def test_fallback_only():",
                "    run_policy_graph(None, prefer_langgraph=False)",
                "",
            ]
        ),
        encoding="utf-8",
    )
    command = "pytest test_fallback_only.py::test_fallback_only -v"

    with pytest.raises(AssertionError, match="must exercise prefer_langgraph=True path"):
        _assert_targets_exercise_langgraph(
            command=command,
            repo_root=tmp_path,
            workflow_name="synthetic-workflow",
        )
