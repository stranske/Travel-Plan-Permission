"""Smoke tests for the local-first static policy report.

The local-first delivery path must work with no hosted service and no network:
these tests exercise ``scripts/render_policy_report.py`` end to end and assert
the rendered HTML is genuinely self-contained.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from travel_plan_permission.canonical import load_trip_plan_input  # noqa: E402
from travel_plan_permission.policy import (  # noqa: E402
    PolicyEngine,
    PolicyResult,
    RuleOutcome,
    Severity,
)
from travel_plan_permission.policy_api import (  # noqa: E402
    _context_from_plan,
    check_trip_plan,
)

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "render_policy_report.py"
FIXTURE = ROOT / "tests" / "fixtures" / "sample_trip_plan_minimal.json"
PROPOSAL_FIXTURE = (
    ROOT
    / "src"
    / "travel_plan_permission"
    / "fixtures"
    / "planner_integration"
    / "proposal_submission.json"
)


def _load_module():
    """Load the standalone report command without invoking its CLI."""

    spec = importlib.util.spec_from_file_location("render_policy_report", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _compliant_pre_trip_plan(today: date | None = None) -> dict[str, object]:
    """Minimal internal TripPlan JSON that passes policy-lite for pre-trip review."""

    today = today or date.today()
    departure = today + timedelta(days=21)
    return {
        "trip_id": "T-1",
        "traveler_name": "Traveler",
        "destination": "Denver, CO 80202",
        "departure_date": departure.isoformat(),
        "return_date": (departure + timedelta(days=2)).isoformat(),
        "purpose": "Conference",
        "estimated_cost": 450,
        "selected_fare": 450,
        "lowest_fare": 400,
        "cabin_class": "economy",
        "flight_duration_hours": 3,
        "fare_evidence_attached": True,
    }


def _portal_policy_verdict(payload: dict[str, object]) -> str:
    """Reference verdict from the hosted portal review path."""

    plan = load_trip_plan_input(payload).plan
    if plan.expenses is None:
        plan = plan.model_copy(update={"expenses": []})
    result = check_trip_plan(plan)
    return "BLOCKED" if result.status == "fail" else "COMPLIANT"


def _report_verdict(renderer, payload: dict[str, object], tmp_path: Path) -> str:
    tmp_path.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "plan.json"
    output = tmp_path / "report.html"
    source.write_text(json.dumps(payload), encoding="utf-8")
    assert renderer.main([str(source), str(output)]) == 0
    markup = output.read_text(encoding="utf-8")
    match = re.search(
        r'<span class="verdict verdict-(COMPLIANT|BLOCKED)">\1</span>',
        markup,
    )
    assert match is not None, markup
    return match.group(1)


def _proposal_submission_trip_plan(today: date | None = None) -> dict[str, object]:
    """Load the proposal_submission.json fixture and adjust dates relative to today."""

    import json

    trip_plan = json.loads(PROPOSAL_FIXTURE.read_text(encoding="utf-8"))
    today = today or date.today()
    depart_date = today + timedelta(days=45)
    return_date = depart_date + timedelta(days=3)
    trip_plan["departure_date"] = depart_date.isoformat()
    trip_plan["return_date"] = return_date.isoformat()
    expenses = trip_plan.get("expenses")
    if isinstance(expenses, list):
        trip_plan["expenses"] = [
            (
                {**item, "expense_date": depart_date.isoformat()}
                if isinstance(item, dict) and "expense_date" in item
                else item
            )
            for item in expenses
        ]
    return trip_plan


@pytest.fixture(scope="module")
def renderer():
    """Share the standalone report module across the smoke tests."""

    return _load_module()


def test_render_policy_report_matches_portal_for_pre_trip_plan(renderer, tmp_path: Path) -> None:
    """Offline HTML must agree with the portal on pre-trip expense handling."""

    base = _compliant_pre_trip_plan()
    departure = date.fromisoformat(str(base["departure_date"]))
    compliant_variants = [
        ("expenses omitted", base),
        ("expenses empty list", {**base, "expenses": []}),
    ]
    for label, payload in compliant_variants:
        expected = _portal_policy_verdict(payload)
        assert expected == "COMPLIANT", label
        assert _report_verdict(renderer, payload, tmp_path / label.replace(" ", "-")) == "COMPLIANT"

    blocked = {
        **base,
        "expenses": [
            {
                "category": "meals",
                "description": "liquor with dinner",
                "amount": "12.50",
                "expense_date": departure.isoformat(),
            }
        ],
    }
    assert _portal_policy_verdict(blocked) == "BLOCKED"
    assert _report_verdict(renderer, blocked, tmp_path / "liquor") == "BLOCKED"


def test_static_policy_report_is_self_contained_html(renderer, tmp_path: Path) -> None:
    """The report renders offline, states a verdict, and fetches nothing."""

    output = tmp_path / "policy-report.html"
    assert renderer.main([str(FIXTURE), str(output)]) == 0

    markup = output.read_text(encoding="utf-8")
    assert markup.startswith("<!doctype html>")

    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    plan = load_trip_plan_input(payload).plan
    expected = (
        "BLOCKED"
        if PolicyEngine.from_file().blocking_results(_context_from_plan(plan))
        else "COMPLIANT"
    )
    assert f'<span class="verdict verdict-{expected}">{expected}</span>' in markup

    # Ground truth comes from the PolicyEngine DIRECTLY, not from the script's own
    # evaluate_plan(). Deriving the expectation from the code under test would make
    # this assertion tautological: breaking evaluate_plan would change both sides
    # and the gate would still pass.
    engine_rule_ids = [str(rule["rule_id"]) for rule in PolicyEngine.from_file().describe_rules()]
    assert engine_rule_ids, "policy engine exposes no rules"
    missing = [rule_id for rule_id in engine_rule_ids if rule_id not in markup]
    assert not missing, f"report omits policy rules: {missing}"

    # Self-contained: no external fetches of any kind.
    assert "http://" not in markup
    assert "https://" not in markup
    assert not re.search(r"<script\b", markup, re.IGNORECASE)
    assert not re.search(r'<link\b[^>]*rel=["\']?stylesheet', markup, re.IGNORECASE)
    assert not re.search(r"<img\b|<iframe\b", markup, re.IGNORECASE)


def test_cli_writes_non_empty_report_without_a_hosted_service(tmp_path: Path) -> None:
    """The documented command exits 0 and leaves a non-empty file on disk."""

    output = tmp_path / "policy-report.html"
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), str(FIXTURE), str(output)],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert completed.returncode == 0, completed.stderr
    assert output.exists() and output.stat().st_size > 0


@pytest.mark.parametrize(
    ("severity", "outcome", "expected"),
    [
        (Severity.BLOCKING, RuleOutcome.FAILED, "BLOCKED"),
        (Severity.BLOCKING, RuleOutcome.MISSING_DATA, "BLOCKED"),
        (Severity.BLOCKING, RuleOutcome.PASSED, "COMPLIANT"),
        (Severity.ADVISORY, RuleOutcome.FAILED, "COMPLIANT"),
        (Severity.ADVISORY, RuleOutcome.MISSING_DATA, "COMPLIANT"),
    ],
)
def test_report_renders_exact_verdict(renderer, severity, outcome, expected) -> None:
    """Blocking failures and missing data must not render as compliant."""

    result = PolicyResult(
        rule_id="test-rule",
        severity=severity,
        passed=outcome == RuleOutcome.PASSED,
        message="policy result",
        outcome=outcome,
    )
    markup = renderer.render_html(object(), [result], [], source=FIXTURE)
    assert f'<span class="verdict verdict-{expected}">{expected}</span>' in markup


@pytest.mark.parametrize("payload", [[], "trip", None, 7, True])
def test_cli_rejects_non_object_json(payload, tmp_path: Path) -> None:
    """Invalid top-level shapes produce a usage error and no output file."""

    source = tmp_path / "invalid.json"
    source.write_text(json.dumps(payload), encoding="utf-8")
    output = tmp_path / "policy-report.html"
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), str(source), str(output)],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert completed.returncode == 2
    assert "TripPlan JSON must be an object" in completed.stderr
    assert "Traceback" not in completed.stderr
    assert not output.exists()


def test_report_verdict_matches_check_trip_plan_with_budget_violation(
    renderer, tmp_path: Path, capsys
) -> None:
    """The offline HTML report must apply the same budget validation as the planner.

    This test creates a trip plan with lodging of $3000 (exceeds the $2500 limit in
    validation.yaml), which should trigger BUD-001 and result in a BLOCKED verdict.
    The expected verdict comes from check_trip_plan, not from the report script itself.
    """

    # Build the payload from proposal_submission.json with date adjustment
    payload = _proposal_submission_trip_plan()
    # Modify to have $3000 lodging (exceeds $2500 limit) and $3580.50 total (exceeds $5000 limit)
    payload["expected_costs"]["lodging"] = 3000.0
    payload["expense_breakdown"]["lodging"] = 3000.0
    # Recompute estimated_cost: 420.5 + 3000 + 160 = 3580.5
    payload["estimated_cost"] = 3580.5

    # Get the expected verdict from check_trip_plan (the planner's reference)
    plan = load_trip_plan_input(payload).plan
    check_result = check_trip_plan(plan)
    expected_verdict = "BLOCKED" if check_result.status == "fail" else "COMPLIANT"

    # Render the HTML report
    output = tmp_path / "policy-report-budget-violation.html"
    input_file = tmp_path / "input.json"
    input_file.write_text(json.dumps(payload), encoding="utf-8")
    assert renderer.main([str(input_file), str(output)]) == 0

    markup = output.read_text(encoding="utf-8")

    # Assert the verdict matches check_trip_plan
    assert f'<span class="verdict verdict-{expected_verdict}">{expected_verdict}</span>' in markup

    # Assert BUD-001 appears in the markup (validation rule code)
    assert "BUD-001" in markup

    # Assert the CLI output also has the correct verdict
    captured = capsys.readouterr()
    assert captured.out.startswith(f"{expected_verdict} — wrote")

    # Also verify evaluate_plan returns the correct verdict
    plan_out, policy_results, validation_results = renderer.evaluate_plan(payload)
    cli_verdict = renderer.verdict_for(policy_results, validation_results)
    assert cli_verdict == expected_verdict


def test_report_verdict_matches_check_trip_plan_within_budget(
    renderer, tmp_path: Path, capsys
) -> None:
    """Control test: the $610 lodging from the original fixture stays COMPLIANT.

    This test verifies that trips within budget limits pass both the planner's
    check_trip_plan and the offline HTML report, with no BUD-001 violation.
    """

    # Build the payload from proposal_submission.json with date adjustment
    payload = _proposal_submission_trip_plan()
    # The original fixture has lodging at $610, which is within the $2500 limit
    # Total is $1190.50, which is within the $5000 limit

    # Get the expected verdict from check_trip_plan (the planner's reference)
    plan = load_trip_plan_input(payload).plan
    check_result = check_trip_plan(plan)
    expected_verdict = "BLOCKED" if check_result.status == "fail" else "COMPLIANT"

    # Render the HTML report
    output = tmp_path / "policy-report-within-budget.html"
    (tmp_path / "input2.json").write_text(json.dumps(payload), encoding="utf-8")
    assert renderer.main([str(tmp_path / "input2.json"), str(output)]) == 0

    markup = output.read_text(encoding="utf-8")

    # Assert the verdict matches check_trip_plan
    assert f'<span class="verdict verdict-{expected_verdict}">{expected_verdict}</span>' in markup

    # Assert BUD-001 does NOT appear (no budget violation)
    assert "BUD-001" not in markup

    # Assert the CLI output also has the correct verdict
    captured = capsys.readouterr()
    assert captured.out.startswith(f"{expected_verdict} — wrote")

    # Also verify evaluate_plan returns the correct verdict
    plan_out, policy_results, validation_results = renderer.evaluate_plan(payload)
    cli_verdict = renderer.verdict_for(policy_results, validation_results)
    assert cli_verdict == expected_verdict


def test_report_verdict_with_advisory_validation(renderer, tmp_path: Path, capsys) -> None:
    """Advisory-only validation violations must render as warnings, not as PASSED.

    This test creates a trip plan with a duration that exceeds the advisory limit
    (DUR-001, 14 days) but stays within budget. The validation result should appear
    in the HTML with its severity (warning) and not be marked as PASSED, while the
    overall verdict stays COMPLIANT since the violation is non-blocking.
    """

    # Build the payload from proposal_submission.json with date adjustment
    payload = _proposal_submission_trip_plan()
    # Modify to have a long trip (15 days exceeds the 14-day advisory limit)
    # Original: depart 2027-06-15, return 2027-06-18 (3 days)
    # New: depart 2027-06-15, return 2027-07-01 (16 days total)
    payload["departure_date"] = "2027-06-15"
    payload["return_date"] = "2027-07-01"
    # Keep costs within limits
    payload["estimated_cost"] = 1190.5

    # Get the expected verdict from check_trip_plan (should be COMPLIANT since non-blocking)
    plan = load_trip_plan_input(payload).plan
    check_result = check_trip_plan(plan)
    expected_verdict = "BLOCKED" if check_result.status == "fail" else "COMPLIANT"

    # Render the HTML report
    output = tmp_path / "policy-report-advisory.html"
    input_file = tmp_path / "input3.json"
    input_file.write_text(json.dumps(payload), encoding="utf-8")
    assert renderer.main([str(input_file), str(output)]) == 0

    markup = output.read_text(encoding="utf-8")

    # Overall verdict should be COMPLIANT (no blocking violations)
    assert f'<span class="verdict verdict-{expected_verdict}">{expected_verdict}</span>' in markup

    # DUR-001 should appear in the markup (validation rule code)
    assert "DUR-001" in markup

    # The advisory violation should be rendered with its severity (warning), not as PASSED
    assert "outcome-warning" in markup
    # Make sure we don't have PASSED for the advisory violation
    # The row should show "warning" as the outcome, not "PASSED"
    assert 'class="outcome outcome-warning">warning</td>' in markup

    # Assert the CLI output also has the correct verdict
    captured = capsys.readouterr()
    assert captured.out.startswith(f"{expected_verdict} — wrote")
