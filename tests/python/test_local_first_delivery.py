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
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import travel_plan_permission.validation as validation_module  # noqa: E402
from travel_plan_permission import ExceptionRequest, exception_waivers  # noqa: E402
from travel_plan_permission.canonical import load_trip_plan_input  # noqa: E402
from travel_plan_permission.models import ExceptionStatus, ExceptionType  # noqa: E402
from travel_plan_permission.policy import (  # noqa: E402
    PolicyEngine,
    PolicyResult,
    RuleOutcome,
    Severity,
)
from travel_plan_permission.policy_api import (  # noqa: E402
    _context_from_plan,
    check_trip_plan,
    get_policy_snapshot,
)
from travel_plan_permission.validation import PolicyValidator  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "render_policy_report.py"
FIXTURE = ROOT / "tests" / "fixtures" / "sample_trip_plan_minimal.json"
PROPOSAL_FIXTURE = ROOT / "tests" / "fixtures" / "planner_integration" / "proposal_submission.json"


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


def _fixed_evaluation_date(monkeypatch: pytest.MonkeyPatch, today: date) -> None:
    """Pin ``date.today()`` inside validation so advance-booking notice is stable."""

    class FixedDate(date):
        @classmethod
        def today(cls) -> date:
            return cls(today.year, today.month, today.day)

    monkeypatch.setattr(validation_module, "date", FixedDate)


def _short_notice_proposal_payload(
    evaluation_date: date,
    exception_status: ExceptionStatus,
) -> dict[str, object]:
    """Internal plan from proposal_submission with three-day notice and an exception request."""

    payload = _proposal_submission_trip_plan(today=evaluation_date)
    departure = evaluation_date + timedelta(days=3)
    payload["departure_date"] = departure.isoformat()
    payload["return_date"] = (departure + timedelta(days=2)).isoformat()
    requested_at = datetime.combine(evaluation_date, time.min, tzinfo=UTC)
    exception = ExceptionRequest(
        type=ExceptionType.ADVANCE_BOOKING,
        justification="Urgent invitation received three days prior to the workshop start date.",
        requestor="jordan.lee",
        requested_at=requested_at,
    )
    if exception_status == ExceptionStatus.APPROVED:
        exception.approve(approver_id="ops.manager", timestamp=requested_at + timedelta(hours=1))
    elif exception_status == ExceptionStatus.REJECTED:
        exception.reject()
    assert exception.status == exception_status
    payload["exception_requests"] = [exception.model_dump(mode="json")]
    return payload


def _run_local_report(
    renderer,
    payload: dict[str, object],
    tmp_path: Path,
    stem: str,
    capsys,
) -> tuple[str, str]:
    """Write payload to disk and return the HTML markup and CLI output."""

    source = tmp_path / f"{stem}.json"
    output = tmp_path / f"{stem}.html"
    source.write_text(json.dumps(payload), encoding="utf-8")
    assert renderer.main([str(source), str(output)]) == 0
    captured = capsys.readouterr()
    return output.read_text(encoding="utf-8"), captured.out


def _html_row_for_rule_code(markup: str, rule_code: str) -> str:
    """Return the first results-table row that lists ``rule_code``."""

    pattern = rf"<tr>\s*<td class=\"rule\">{re.escape(rule_code)}</td>.*?</tr>"
    match = re.search(pattern, markup, flags=re.DOTALL)
    assert match is not None, f"{rule_code} row missing from report"
    return match.group(0)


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


@pytest.mark.parametrize("exception_status", [ExceptionStatus.PENDING, ExceptionStatus.REJECTED])
def test_short_notice_unapproved_exception_matches_planner_and_snapshot(
    renderer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    exception_status: ExceptionStatus,
) -> None:
    """Pending and rejected advance-booking exceptions keep ADV-001 blocking."""

    evaluation_date = date(2026, 1, 15)
    _fixed_evaluation_date(monkeypatch, evaluation_date)
    payload = _short_notice_proposal_payload(evaluation_date, exception_status=exception_status)

    plan = load_trip_plan_input(payload).plan
    check_result = check_trip_plan(plan)
    snapshot = get_policy_snapshot(plan)
    assert check_result.status == "fail"
    assert snapshot.policy_status == "fail"
    assert {issue.code for issue in check_result.issues if issue.is_blocking} == {"ADV-001"}
    assert {
        (trigger.source, trigger.code) for trigger in snapshot.approval_triggers if trigger.blocking
    } == {
        ("validation_rule", "ADV-001"),
        ("exception_request", ExceptionType.ADVANCE_BOOKING.value),
    }

    markup, cli_line = _run_local_report(
        renderer, payload, tmp_path, f"short-notice-{exception_status.value}", capsys
    )
    assert '<span class="verdict verdict-BLOCKED">BLOCKED</span>' in markup
    assert cli_line.startswith("BLOCKED — wrote")
    adv_row = _html_row_for_rule_code(markup, "ADV-001")
    assert 'class="outcome outcome-failed">FAILED</td>' in adv_row
    assert "Waived by approved advance_booking exception." not in adv_row


def test_short_notice_approved_advance_booking_exception_report_compliant(
    renderer, tmp_path: Path
) -> None:
    """Approving the request changes the same trip's offline verdict and ADV-001 row."""

    payload = _short_notice_proposal_payload(date.today(), ExceptionStatus.PENDING)

    plan = load_trip_plan_input(payload).plan
    validator = PolicyValidator.from_runtime_config()
    raw_results = validator.validate_plan(plan)
    assert [result.code for result in raw_results if result.is_blocking] == ["ADV-001"]

    source = tmp_path / "short-notice.json"
    pending_output = tmp_path / "short-notice-pending.html"
    source.write_text(json.dumps(payload), encoding="utf-8")
    pending = subprocess.run(
        [sys.executable, str(SCRIPT), str(source), str(pending_output)],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert pending.returncode == 0, pending.stderr
    assert pending.stdout.startswith("BLOCKED — wrote"), pending.stdout
    pending_markup = pending_output.read_text(encoding="utf-8")
    assert '<span class="verdict verdict-BLOCKED">BLOCKED</span>' in pending_markup
    assert 'class="outcome outcome-failed">FAILED</td>' in _html_row_for_rule_code(
        pending_markup, "ADV-001"
    )

    (exception,) = plan.exception_requests
    exception.approve(
        approver_id="ops.manager", timestamp=exception.requested_at + timedelta(hours=1)
    )
    payload["exception_requests"] = [exception.model_dump(mode="json")]

    check_result = check_trip_plan(plan)
    snapshot = get_policy_snapshot(plan)
    assert check_result.status == "pass"
    assert snapshot.policy_status == "pass"
    assert not any(trigger.blocking for trigger in snapshot.approval_triggers)
    assert any(
        trigger.source == "validation_rule"
        and trigger.code == "ADV-001"
        and "Waived by approved advance_booking exception." in trigger.summary
        for trigger in snapshot.approval_triggers
    )

    output = tmp_path / "short-notice-approved.html"
    source.write_text(json.dumps(payload), encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), str(source), str(output)],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith("COMPLIANT — wrote"), completed.stdout
    markup = output.read_text(encoding="utf-8")
    assert '<span class="verdict verdict-COMPLIANT">COMPLIANT</span>' in markup

    _, policy_results, validation_results = renderer.evaluate_plan(payload)
    assert renderer.verdict_for(policy_results, []) == "COMPLIANT"
    assert renderer.verdict_for(policy_results, raw_results) == "BLOCKED"
    assert renderer.verdict_for(policy_results, validation_results) == "COMPLIANT"
    adv_results = [result for result in validation_results if result.code == "ADV-001"]
    assert len(adv_results) == 1
    assert not adv_results[0].is_blocking
    assert "Waived by approved advance_booking exception." in adv_results[0].message

    adv_row = _html_row_for_rule_code(markup, "ADV-001")
    assert 'class="outcome outcome-error">error</td>' in adv_row
    assert "outcome-failed" not in adv_row
    assert "Waived by approved advance_booking exception." in adv_row


def test_short_notice_approved_without_fare_evidence_stays_blocked(
    renderer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Waiving ADV-001 does not bypass missing fare comparison evidence."""

    evaluation_date = date(2026, 1, 15)
    _fixed_evaluation_date(monkeypatch, evaluation_date)
    payload = _short_notice_proposal_payload(evaluation_date, ExceptionStatus.APPROVED)
    del payload["fare_evidence_attached"]

    plan = load_trip_plan_input(payload).plan
    check_result = check_trip_plan(plan)
    assert check_result.status == "fail"
    assert {issue.code for issue in check_result.issues if issue.is_blocking} == {"fare_evidence"}
    assert get_policy_snapshot(plan).policy_status == "fail"

    markup, cli_line = _run_local_report(
        renderer, payload, tmp_path, "short-notice-no-fare-evidence", capsys
    )
    assert '<span class="verdict verdict-BLOCKED">BLOCKED</span>' in markup
    assert cli_line.startswith("BLOCKED — wrote")
    fare_row = _html_row_for_rule_code(markup, "fare_evidence")
    assert 'class="outcome outcome-failed">failed</td>' in fare_row
    adv_row = _html_row_for_rule_code(markup, "ADV-001")
    assert "outcome-failed" not in adv_row
    assert "Waived by approved advance_booking exception." in adv_row
    _, policy_results, validation_results = renderer.evaluate_plan(payload)
    assert renderer.verdict_for(policy_results, validation_results) == "BLOCKED"


def test_render_policy_report_evaluate_plan_uses_apply_exception_waivers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local report evaluation passes raw violations through the shared waiver helper."""

    evaluation_date = date(2026, 1, 15)
    _fixed_evaluation_date(monkeypatch, evaluation_date)
    payload = _short_notice_proposal_payload(evaluation_date, ExceptionStatus.APPROVED)
    waiver_helper = Mock(wraps=exception_waivers.apply_exception_waivers)
    monkeypatch.setattr(exception_waivers, "apply_exception_waivers", waiver_helper)
    renderer = _load_module()

    plan, _, validation_results = renderer.evaluate_plan(payload)

    waiver_helper.assert_called_once()
    waiver_plan, _, raw_results = waiver_helper.call_args.args
    assert waiver_plan is plan
    assert [result.code for result in raw_results if result.is_blocking] == ["ADV-001"]
    assert [result.code for result in validation_results] == [result.code for result in raw_results]
    assert not any(result.is_blocking for result in validation_results)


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
