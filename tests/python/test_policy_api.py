import shutil
import subprocess
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

import travel_plan_permission.policy_api as policy_api_module
import travel_plan_permission.validation as validation_module
from travel_plan_permission import (
    ExceptionRequest,
    ExceptionType,
    ExpenseCategory,
    ExpenseItem,
    PlannerCorrelationId,
    PlannerPolicyScoreEffect,
    PlannerPolicyScoreExplanation,
    PlannerPolicySnapshotRequest,
    PlannerProposalEvaluationRequest,
    PlannerProposalEvaluationResult,
    PlannerProposalStatusRequest,
    PlannerProposalSubmissionRequest,
    PolicyCheckResult,
    PolicyContext,
    PolicyEngine,
    PolicyIssue,
    PolicyResult,
    PolicyRule,
    PolicyValidator,
    Receipt,
    ReconciliationResult,
    Severity,
    TripPlan,
    check_trip_plan,
    get_evaluation_result,
    get_policy_snapshot,
    list_allowed_vendors,
    poll_execution_status,
    reconcile,
    submit_proposal,
)
from travel_plan_permission.models import ExceptionStatus
from travel_plan_permission.planner_status import blocking_codes


def test_module_sizes_stay_under_threshold() -> None:
    """Keep new behavior out of the two legacy integration god-modules."""

    source_root = Path(__file__).parents[2] / "src" / "travel_plan_permission"
    limits = {"http_service.py": 2490, "policy_api.py": 1830}
    observed = {
        filename: len((source_root / filename).read_text(encoding="utf-8").splitlines())
        for filename in limits
    }

    assert all(observed[filename] <= limit for filename, limit in limits.items()), observed


@pytest.fixture()
def trip_plan() -> TripPlan:
    return TripPlan(
        trip_id="TRIP-API-001",
        traveler_name="Alex Rivera",
        destination="New York, NY",
        departure_date=date(2024, 9, 15),
        return_date=date(2024, 9, 20),
        purpose="Client workshop",
        estimated_cost=Decimal("1000.00"),
    )


@pytest.fixture()
def over_budget_receipts() -> list[Receipt]:
    return [
        Receipt(
            total=Decimal("500.00"),
            date=date(2024, 9, 16),
            vendor="Metro Cab",
            file_reference="receipt-001.pdf",
            file_size_bytes=1024,
        ),
        Receipt(
            total=Decimal("700.00"),
            date=date(2024, 9, 17),
            vendor="Hotel Central",
            file_reference="receipt-002.png",
            file_size_bytes=2048,
        ),
    ]


@pytest.fixture()
def matching_receipts() -> list[Receipt]:
    return [
        Receipt(
            total=Decimal("250.00"),
            date=date(2024, 9, 16),
            vendor="Metro Cab",
            file_reference="receipt-003.pdf",
            file_size_bytes=512,
        ),
        Receipt(
            total=Decimal("750.00"),
            date=date(2024, 9, 18),
            vendor="Hotel Central",
            file_reference="receipt-004.png",
            file_size_bytes=1024,
        ),
    ]


def test_check_trip_plan_reports_policy_issues(trip_plan: TripPlan) -> None:
    result = check_trip_plan(trip_plan)

    assert isinstance(result, PolicyCheckResult)
    assert result.policy_version
    assert result.status == "fail"
    assert any(issue.code == "fare_evidence" for issue in result.issues)
    for issue in result.issues:
        assert issue.context["rule_id"] == issue.code


def test_check_trip_plan_uses_departure_date_for_provider_contract(
    trip_plan: TripPlan,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    today = date.today()
    departure = today + timedelta(days=30)
    providers_path = tmp_path / "providers.yaml"
    providers_path.write_text(
        (
            "version: future-contract\n"
            f"updated_at: {today.isoformat()}\n"
            "approver: Test\n"
            "providers:\n"
            "  - name: Future Air\n"
            "    type: airline\n"
            "    contract_id: future-air-1\n"
            f"    valid_from: {(today + timedelta(days=1)).isoformat()}\n"
            f"    valid_to: {(departure + timedelta(days=30)).isoformat()}\n"
            "    destinations:\n"
            "      - new york\n"
        ),
        encoding="utf-8",
    )
    validator = PolicyValidator(
        [
            validation_module.ProviderApprovalRule(
                name="provider_departure_date",
                code="PROV-DEPARTURE",
                providers_path=str(providers_path),
            )
        ]
    )
    monkeypatch.setattr(
        PolicyValidator,
        "from_runtime_config",
        classmethod(lambda _cls: validator),
    )
    plan = trip_plan.model_copy(
        update={
            "departure_date": departure,
            "return_date": departure + timedelta(days=4),
            "selected_providers": {ExpenseCategory.AIRFARE: "Future Air"},
        }
    )

    verdict = check_trip_plan(plan)
    snapshot = get_policy_snapshot(plan)

    assert "PROV-DEPARTURE" not in {issue.code for issue in verdict.issues}
    assert "PROV-DEPARTURE" not in {trigger.code for trigger in snapshot.approval_triggers}


def test_check_trip_plan_honors_configured_validation_source(
    trip_plan: TripPlan,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real production paths agree on override verdicts, versions, and cache invalidation."""

    plan = trip_plan.model_copy(
        update={
            "fare_evidence_attached": True,
            "selected_fare": Decimal("200"),
            "lowest_fare": Decimal("200"),
            "cabin_class": "economy",
            "flight_duration_hours": 2.0,
            "expenses": [
                ExpenseItem(
                    category=ExpenseCategory.GROUND_TRANSPORT,
                    description="Airport shuttle",
                    amount=Decimal("45"),
                    expense_date=trip_plan.departure_date,
                )
            ],
        }
    )
    config = (
        "rules:\n"
        "  - type: budget_limit\n"
        "    name: configured_budget\n"
        "    code: CONFIG-BUDGET\n"
        "    blocking: true\n"
        "    trip_limit: 2000\n"
    )
    monkeypatch.setenv("POLICY_CONFIG", config)
    allowed = check_trip_plan(plan)
    snapshot = get_policy_snapshot(plan)
    assert allowed.status == snapshot.policy_status == "pass"
    assert not any(issue.code == "CONFIG-BUDGET" for issue in allowed.issues)
    assert allowed.policy_version == snapshot.versioning.policy_version

    # A semantic change at the same configured source must be observed on the next call.
    monkeypatch.setenv("POLICY_CONFIG", config.replace("2000", "500"))
    blocked = check_trip_plan(plan)
    changed_snapshot = get_policy_snapshot(
        plan,
        PlannerPolicySnapshotRequest(
            trip_id=plan.trip_id, known_policy_version=allowed.policy_version
        ),
    )
    assert blocked.status == changed_snapshot.policy_status == "fail"
    assert any(
        issue.code == "CONFIG-BUDGET" and issue.context["blocking"] for issue in blocked.issues
    )
    assert any(
        trigger.code == "CONFIG-BUDGET" and trigger.blocking
        for trigger in changed_snapshot.approval_triggers
    )
    assert blocked.policy_version == changed_snapshot.versioning.policy_version
    assert blocked.policy_version != allowed.policy_version
    assert changed_snapshot.versioning.etag != snapshot.versioning.etag
    assert not changed_snapshot.versioning.compatible_with_planner_cache

    monkeypatch.setenv("POLICY_CONFIG", "# Equivalent configuration\n" + config)
    restored = get_policy_snapshot(plan)
    assert restored.policy_status == "pass"
    assert restored.versioning.policy_version == allowed.policy_version
    assert restored.versioning.etag == snapshot.versioning.etag


@pytest.mark.parametrize("content", ["", " ", "rules: []", "rules: [{type: unknown}]"])
@pytest.mark.parametrize("evaluate", [check_trip_plan, get_policy_snapshot])
def test_production_validation_override_fails_closed(
    trip_plan: TripPlan,
    monkeypatch: pytest.MonkeyPatch,
    content: str,
    evaluate: Callable[[TripPlan], object],
) -> None:
    monkeypatch.setenv("POLICY_CONFIG", content)
    with pytest.raises(ValueError):
        evaluate(trip_plan)


def test_production_validation_defaults_when_override_is_unset(
    trip_plan: TripPlan,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("POLICY_CONFIG", raising=False)
    expected = PolicyValidator.from_file().validate_plan(trip_plan)
    verdict = check_trip_plan(trip_plan)
    snapshot = get_policy_snapshot(trip_plan)
    assert {result.code for result in expected} <= {issue.code for issue in verdict.issues}
    assert {result.code for result in expected} <= {
        trigger.code for trigger in snapshot.approval_triggers
    }
    assert verdict.policy_version == snapshot.versioning.policy_version


def test_check_trip_plan_triggers_fare_comparison_when_inputs_present(
    trip_plan: TripPlan,
) -> None:
    plan = trip_plan.model_copy(
        update={
            "booking_date": date(2024, 8, 1),
            "departure_date": date(2024, 9, 15),
            "return_date": date(2024, 9, 20),
            "selected_fare": Decimal("650.00"),
            "lowest_fare": Decimal("300.00"),
            "cabin_class": "economy",
            "flight_duration_hours": 3.5,
            "fare_evidence_attached": True,
            "driving_cost": Decimal("120.00"),
            "flight_cost": Decimal("200.00"),
            "comparable_hotels": [Decimal("150.00"), Decimal("175.00")],
            "overnight_stay": False,
            "meals_provided": False,
            "meal_per_diem_requested": True,
            "expenses": [
                ExpenseItem(
                    category=ExpenseCategory.GROUND_TRANSPORT,
                    description="Airport shuttle",
                    vendor="City Shuttle",
                    amount=Decimal("45.00"),
                    expense_date=date(2024, 9, 15),
                    receipt_attached=True,
                )
            ],
            "third_party_payments": [{"description": "Sponsor covered ticket", "itemized": True}],
        }
    )

    result = check_trip_plan(plan)

    assert any(issue.code == "fare_comparison" for issue in result.issues)


def test_check_trip_plan_reports_pass_when_no_rules(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(PolicyEngine, "from_file", lambda *_args, **_kwargs: PolicyEngine([]))
    monkeypatch.setattr(PolicyValidator, "from_file", lambda *_args, **_kwargs: PolicyValidator([]))

    result = check_trip_plan(trip_plan)

    assert result.status == "pass"
    assert result.issues == []
    assert result.policy_version


def test_check_trip_plan_passes_with_only_advisories(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    class AdvisoryRule(PolicyRule):
        rule_id = "advisory_only"

        def __init__(self) -> None:
            super().__init__(Severity.ADVISORY)

        def evaluate(self, _context: PolicyContext) -> PolicyResult:
            return PolicyResult(
                rule_id=self.rule_id,
                severity=self.severity,
                passed=False,
                message="Advisory issue.",
            )

        def message(self) -> str:
            return "Advisory issue."

    engine = PolicyEngine([AdvisoryRule()])
    monkeypatch.setattr(PolicyEngine, "from_file", lambda *_args, **_kwargs: engine)
    monkeypatch.setattr(PolicyValidator, "from_file", lambda *_args, **_kwargs: PolicyValidator([]))

    result = check_trip_plan(trip_plan)

    assert result.status == "pass"
    assert len(result.issues) == 1
    assert result.issues[0].code == "advisory_only"
    assert result.issues[0].severity == "warning"


def test_check_trip_plan_fails_with_blocking_and_advisory_rules(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BlockingRule(PolicyRule):
        rule_id = "blocking_rule"

        def __init__(self) -> None:
            super().__init__(Severity.BLOCKING)

        def evaluate(self, _context: PolicyContext) -> PolicyResult:
            return PolicyResult(
                rule_id=self.rule_id,
                severity=self.severity,
                passed=False,
                message="Blocking issue.",
            )

        def message(self) -> str:
            return "Blocking issue."

    class AdvisoryRule(PolicyRule):
        rule_id = "advisory_rule"

        def __init__(self) -> None:
            super().__init__(Severity.ADVISORY)

        def evaluate(self, _context: PolicyContext) -> PolicyResult:
            return PolicyResult(
                rule_id=self.rule_id,
                severity=self.severity,
                passed=False,
                message="Advisory issue.",
            )

        def message(self) -> str:
            return "Advisory issue."

    engine = PolicyEngine([BlockingRule(), AdvisoryRule()])
    monkeypatch.setattr(PolicyEngine, "from_file", lambda *_args, **_kwargs: engine)
    monkeypatch.setattr(PolicyValidator, "from_file", lambda *_args, **_kwargs: PolicyValidator([]))

    result = check_trip_plan(trip_plan)

    assert result.status == "fail"
    assert {issue.code for issue in result.issues} == {"blocking_rule", "advisory_rule"}
    severities = {issue.code: issue.severity for issue in result.issues}
    assert severities["blocking_rule"] == "error"
    assert severities["advisory_rule"] == "warning"


def test_check_trip_plan_passes_when_all_rules_pass(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    class PassingRule(PolicyRule):
        rule_id = "passing_rule"

        def __init__(self) -> None:
            super().__init__(Severity.BLOCKING)

        def evaluate(self, _context: PolicyContext) -> PolicyResult:
            return PolicyResult(
                rule_id=self.rule_id,
                severity=self.severity,
                passed=True,
                message="All good.",
            )

        def message(self) -> str:
            return "All good."

    engine = PolicyEngine([PassingRule()])
    monkeypatch.setattr(PolicyEngine, "from_file", lambda *_args, **_kwargs: engine)
    monkeypatch.setattr(PolicyValidator, "from_file", lambda *_args, **_kwargs: PolicyValidator([]))

    result = check_trip_plan(trip_plan)

    assert result.status == "pass"
    assert result.issues == []


@pytest.fixture()
def evaluation_date(monkeypatch: pytest.MonkeyPatch) -> date:
    today = date(2026, 1, 15)

    class FixedDate(date):
        @classmethod
        def today(cls) -> "FixedDate":
            return cls(today.year, today.month, today.day)

    monkeypatch.setattr(validation_module, "date", FixedDate)
    return today


@pytest.mark.parametrize("custom_policy", [False, True], ids=["default", "custom-yaml"])
def test_check_trip_plan_enforces_validation_blocking_rules(
    trip_plan: TripPlan,
    evaluation_date: date,
    monkeypatch: pytest.MonkeyPatch,
    custom_policy: bool,
) -> None:
    """Every blocking validation.yaml control reaches the planner verdict path."""

    if custom_policy:
        engine = PolicyEngine.from_yaml("rules:\n  fare_comparison:\n    max_over_lowest: 150\n")
        monkeypatch.setattr(PolicyEngine, "from_file", lambda *_args, **_kwargs: engine)

    validator = PolicyValidator.from_file()
    expected_codes = {rule.code for rule in validator.rules if rule.blocking}
    future_departure = evaluation_date + timedelta(days=30)
    proof_plans = [
        trip_plan.model_copy(
            update={
                "departure_date": future_departure,
                "return_date": future_departure + timedelta(days=4),
                "estimated_cost": Decimal("99999.00"),
            }
        ),
        trip_plan.model_copy(
            update={
                "booking_date": evaluation_date,
                "departure_date": evaluation_date + timedelta(days=1),
                "return_date": evaluation_date + timedelta(days=4),
                "estimated_cost": Decimal("1000.00"),
            }
        ),
    ]

    results = [check_trip_plan(plan) for plan in proof_plans]
    observed_codes = {issue.code for result in results for issue in result.issues}

    assert expected_codes <= observed_codes
    advance_issues = [
        issue for issue in results[1].issues if issue.code in {"advance_booking", "ADV-001"}
    ]
    assert [issue.code for issue in advance_issues] == ["ADV-001"]
    assert advance_issues[0].context["source"] == "validation.yaml"
    assert advance_issues[0].severity == "error"
    assert advance_issues[0].context["blocking"] is True
    assert results[1].status == "fail"
    budget_result = results[0]
    assert budget_result.status == "fail"
    assert any(
        issue.code == "BUD-001" and issue.context["source"] == "validation.yaml"
        for issue in budget_result.issues
    )


@pytest.mark.parametrize(
    ("destination", "notice_days", "expected_codes"),
    [
        ("New York, NY", 6, ["ADV-001"]),
        ("New York, NY", 7, []),
        ("Toronto, Canada", 13, ["ADV-001"]),
        ("Toronto, Canada", 14, []),
        ("Conference, international", 13, ["ADV-001"]),
        ("Conference, international", 14, []),
        ("Conference, overseas", 13, ["ADV-001"]),
        ("Conference, overseas", 14, []),
        ("International Falls, MN", 6, ["ADV-001"]),
        ("International Falls, MN", 7, []),
    ],
)
def test_check_trip_plan_uses_validation_notice_thresholds(
    trip_plan: TripPlan,
    evaluation_date: date,
    destination: str,
    notice_days: int,
    expected_codes: list[str],
) -> None:
    departure = evaluation_date + timedelta(days=notice_days)
    plan = trip_plan.model_copy(
        update={
            "destination": destination,
            # Even an early booking cannot override the submission notice gate.
            "booking_date": evaluation_date - timedelta(days=30),
            "departure_date": departure,
            "return_date": departure + timedelta(days=4),
        }
    )
    result = check_trip_plan(plan)
    assert [
        issue.code for issue in result.issues if issue.code in {"advance_booking", "ADV-001"}
    ] == expected_codes


def _exception_request(exception_type: ExceptionType, status: ExceptionStatus) -> ExceptionRequest:
    return ExceptionRequest(
        type=exception_type,
        justification="Urgent invitation received three days prior to the workshop start.",
        requestor="alex.rivera",
    ).model_copy(update={"status": status})


@pytest.mark.parametrize(
    ("status", "waived"),
    [
        (ExceptionStatus.APPROVED, True),
        (ExceptionStatus.PENDING, False),
        (ExceptionStatus.ESCALATED, False),
        (ExceptionStatus.REJECTED, False),
    ],
)
def test_approved_advance_booking_exception_waives_adv_001(
    trip_plan: TripPlan,
    evaluation_date: date,
    status: ExceptionStatus,
    waived: bool,
) -> None:
    plan = trip_plan.model_copy(
        update={
            "departure_date": evaluation_date + timedelta(days=3),
            "return_date": evaluation_date + timedelta(days=5),
            "exception_requests": [_exception_request(ExceptionType.ADVANCE_BOOKING, status)],
        }
    )

    result = check_trip_plan(plan)
    snapshot = get_policy_snapshot(plan)

    advance_issues = [issue for issue in result.issues if issue.code == "ADV-001"]
    assert len(advance_issues) == 1
    assert advance_issues[0].is_blocking is not waived
    assert ("ADV-001" in blocking_codes(result)) is not waived
    # The snapshot verdict must agree with check_trip_plan once ADV-001 is waived.
    assert snapshot.policy_status == ("fail" if blocking_codes(result) else "pass")
    advance_triggers = [
        trigger for trigger in snapshot.approval_triggers if trigger.code == "ADV-001"
    ]
    assert [trigger.blocking for trigger in advance_triggers] == [not waived]
    if waived:
        assert advance_issues[0].message.endswith(
            "provided. Waived by approved advance_booking exception."
        )


def test_approved_exception_does_not_waive_other_blocking_rules(
    trip_plan: TripPlan,
    evaluation_date: date,
) -> None:
    plan = trip_plan.model_copy(
        update={
            "departure_date": evaluation_date + timedelta(days=3),
            "return_date": evaluation_date + timedelta(days=5),
            "estimated_cost": Decimal("99999.00"),
            "exception_requests": [
                _exception_request(ExceptionType.ADVANCE_BOOKING, ExceptionStatus.APPROVED),
                _exception_request(ExceptionType.MEAL_PER_DIEM, ExceptionStatus.APPROVED),
            ],
        }
    )

    result = check_trip_plan(plan)

    assert result.status == "fail"
    assert "ADV-001" not in blocking_codes(result)
    assert "BUD-001" in blocking_codes(result)
    assert get_policy_snapshot(plan).policy_status == "fail"


def test_check_trip_plan_skips_cost_comparison_when_estimates_missing(
    trip_plan: TripPlan,
) -> None:
    plan = trip_plan.model_copy(update={"expense_breakdown": {}})

    result = check_trip_plan(plan)

    issue_codes = {issue.code for issue in result.issues}
    assert "driving_vs_flying" not in issue_codes
    assert "fare_evidence" in issue_codes


def test_list_allowed_vendors_returns_registry_matches(
    trip_plan: TripPlan,
) -> None:
    vendors = list_allowed_vendors(trip_plan)

    assert isinstance(vendors, list)
    assert vendors == [
        "Blue Skies Airlines",
        "Citywide Rides",
        "Downtown Suites",
    ]


def test_list_allowed_vendors_filters_by_destination_and_date(
    trip_plan: TripPlan,
) -> None:
    # Only the airline contract has started; ground transport and lodging start later.
    plan = trip_plan.model_copy(
        update={"destination": "New York, NY", "departure_date": date(2024, 1, 10)}
    )

    vendors = list_allowed_vendors(plan)

    assert vendors == ["Blue Skies Airlines"]


def test_list_allowed_vendors_matches_other_destinations(
    trip_plan: TripPlan,
) -> None:
    plan = trip_plan.model_copy(update={"destination": "San Francisco, CA"})

    vendors = list_allowed_vendors(plan)

    assert vendors == [
        "Blue Skies Airlines",
        "Citywide Rides",
    ]


def test_list_allowed_vendors_handles_empty_destination(
    trip_plan: TripPlan,
) -> None:
    plan = trip_plan.model_copy(update={"destination": ""})

    vendors = list_allowed_vendors(plan)

    assert vendors == ["Citywide Rides"]


def test_list_allowed_vendors_handles_no_active_providers(
    trip_plan: TripPlan,
) -> None:
    plan = trip_plan.model_copy(
        update={"departure_date": date(2028, 1, 10), "return_date": date(2028, 1, 12)}
    )

    vendors = list_allowed_vendors(plan)

    assert vendors == []


def test_reconcile_summarizes_receipts(
    trip_plan: TripPlan, over_budget_receipts: list[Receipt]
) -> None:
    result = reconcile(trip_plan, over_budget_receipts)

    assert result.status == "over_budget"
    assert result.planned_total == Decimal("1000.00")
    assert result.actual_total == Decimal("1200.00")
    assert result.variance == Decimal("200.00")
    assert result.receipt_count == 2
    assert result.receipts_by_type == {".pdf": 1, ".png": 1}
    assert result.expenses_by_category == {ExpenseCategory.OTHER: Decimal("1200.00")}


def test_reconcile_matches_estimated_cost(
    trip_plan: TripPlan, matching_receipts: list[Receipt]
) -> None:
    result = reconcile(trip_plan, matching_receipts)

    assert isinstance(result, ReconciliationResult)
    assert result.status == "on_budget"
    assert result.variance == Decimal("0.00")


def test_reconcile_handles_empty_receipts(trip_plan: TripPlan) -> None:
    result = reconcile(trip_plan, [])

    assert result.status == "under_budget"
    assert result.planned_total == Decimal("1000.00")
    assert result.actual_total == Decimal("0.00")
    assert result.variance == Decimal("-1000.00")
    assert result.receipt_count == 0
    assert result.receipts_by_type == {}


@pytest.mark.parametrize(
    ("payments", "expected_total"),
    [
        ([], Decimal("0")),
        ([False, False], Decimal("1200.30")),
        ([True, True], Decimal("0")),
        ([False, True], Decimal("500.10")),
    ],
    ids=["empty", "self-paid", "sponsor-paid", "mixed"],
)
def test_reconcile_reimbursable_category_totals(
    trip_plan: TripPlan, payments: list[bool], expected_total: Decimal
) -> None:
    receipts = [
        Receipt(
            total=amount,
            date=date(2024, 9, 16),
            vendor="Travel vendor",
            file_reference=f"receipt-{index}.pdf",
            file_size_bytes=100,
            paid_by_third_party=paid,
        )
        for index, (amount, paid) in enumerate(
            zip([Decimal("500.10"), Decimal("700.20")], payments, strict=False)
        )
    ]
    original = [receipt.model_dump() for receipt in receipts]

    result = reconcile(trip_plan, receipts)

    assert result.actual_total == expected_total
    assert result.expenses_by_category == (
        {ExpenseCategory.OTHER: expected_total} if receipts else {}
    )
    assert sum(result.expenses_by_category.values(), Decimal("0")) == result.actual_total
    assert result.variance == expected_total - trip_plan.estimated_cost
    assert result.status == ("over_budget" if expected_total > 1000 else "under_budget")
    assert result.receipt_count == len(receipts)
    assert result.receipts_by_type == ({".pdf": len(receipts)} if receipts else {})
    assert [receipt.model_dump() for receipt in receipts] == original
    assert ReconciliationResult.model_validate_json(result.model_dump_json()) == result


def test_policy_api_documentation_examples_match_models() -> None:
    trip_plan_payload = {
        "trip_id": "TRIP-1001",
        "traveler_name": "Alex Rivera",
        "traveler_role": "Senior Analyst",
        "department": "Finance",
        "destination": "Chicago, IL 60601",
        "origin_city": "Austin, TX",
        "destination_city": "Chicago, IL",
        "departure_date": "2025-06-10",
        "return_date": "2025-06-12",
        "purpose": "Quarterly planning summit",
        "transportation_mode": "air",
        "expected_costs": {"airfare": 420.50, "lodging": 600.00},
        "funding_source": "FIN-OPS",
        "estimated_cost": 1200.50,
        "status": "submitted",
        "expense_breakdown": {"airfare": 420.50, "lodging": 600.00, "meals": 180.00},
        "selected_providers": {"airfare": "Skyway Air", "lodging": "Lakeside Hotel"},
        "validation_results": [],
        "approval_history": [],
        "exception_requests": [],
    }

    plan = TripPlan.model_validate(trip_plan_payload)
    assert plan.trip_id == "TRIP-1001"

    policy_result_payload = {
        "status": "fail",
        "issues": [
            {
                "code": "advance_booking",
                "message": "Flights must be booked 14 days in advance",
                "severity": "warning",
                "context": {"rule_id": "advance_booking", "severity": "advisory"},
            }
        ],
        "policy_version": "d7a6d25a",
    }

    policy_result = PolicyCheckResult.model_validate(policy_result_payload)
    assert policy_result.status == "fail"
    assert policy_result.issues[0].code == "advance_booking"

    reconciliation_payload = {
        "trip_id": "TRIP-1004",
        "report_id": "TRIP-1004-reconciliation",
        "planned_total": 900.00,
        "actual_total": 325.25,
        "variance": -574.75,
        "status": "under_budget",
        "receipt_count": 2,
        "receipts_by_type": {".pdf": 1, ".png": 1},
        "expenses_by_category": {"other": 325.25},
    }

    reconciliation_result = ReconciliationResult.model_validate(reconciliation_payload)
    assert reconciliation_result.receipt_count == 2
    assert reconciliation_result.status == "under_budget"
    assert ExpenseCategory.OTHER in reconciliation_result.expenses_by_category


def test_policy_api_markdown_lint() -> None:
    root = Path(__file__).resolve().parents[2]
    local_bin = root / "node_modules" / ".bin" / "markdownlint-cli2"
    lint_bin = local_bin if local_bin.exists() else shutil.which("markdownlint-cli2")
    if not lint_bin:
        pytest.skip("markdownlint-cli2 is not installed")

    subprocess.run(
        [str(lint_bin), "docs/policy-api.md"],
        check=True,
        cwd=root,
    )


def test_get_policy_snapshot_returns_current_contract(trip_plan: TripPlan) -> None:
    request = PlannerPolicySnapshotRequest(
        trip_id=trip_plan.trip_id,
        requested_at=datetime(2026, 4, 11, 12, 0, tzinfo=UTC),
    )

    snapshot = get_policy_snapshot(trip_plan, request)

    assert snapshot.trip_id == trip_plan.trip_id
    assert snapshot.freshness == "current"
    assert snapshot.versioning.contract_version == "2026-04-11"
    assert snapshot.auth.endpoint == "GET /api/planner/policy-snapshot"
    assert any(rule.code == "fare_evidence" for rule in snapshot.documentation_rules)
    assert any(trigger.code == "fare_evidence" for trigger in snapshot.approval_triggers)


def test_get_policy_snapshot_includes_validation_blocking_triggers(
    trip_plan: TripPlan,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Planner snapshots expose blocking validation.yaml controls, not just policy-lite rules."""

    plan = trip_plan.model_copy(update={"estimated_cost": Decimal("99999.00")})
    validator = PolicyValidator.from_file()
    monkeypatch.setattr(PolicyValidator, "from_file", lambda *_args, **_kwargs: validator)

    snapshot = get_policy_snapshot(plan)

    assert snapshot.policy_status == "fail"
    assert any(
        trigger.code == "BUD-001" and trigger.blocking and trigger.source == "validation_rule"
        for trigger in snapshot.approval_triggers
    )
    baseline_version = snapshot.versioning.policy_version
    baseline_etag = snapshot.versioning.etag

    bud_rule = next(rule for rule in validator.rules if rule.code == "BUD-001")
    rule_index = validator.rules.index(bud_rule)
    validator.rules[rule_index] = bud_rule.model_copy(update={"trip_limit": Decimal("4500")})

    rotated = get_policy_snapshot(plan)

    assert rotated.versioning.policy_version != baseline_version
    assert rotated.versioning.etag != baseline_etag


def test_get_policy_snapshot_reports_stale_cache(trip_plan: TripPlan) -> None:
    request = PlannerPolicySnapshotRequest(
        trip_id=trip_plan.trip_id,
        requested_at=datetime(2026, 4, 12, 12, 0, tzinfo=UTC),
        snapshot_generated_at=datetime(2026, 4, 11, 11, 0, tzinfo=UTC),
    )

    snapshot = get_policy_snapshot(trip_plan, request)

    assert snapshot.freshness == "stale"
    assert snapshot.generated_at == request.requested_at
    assert snapshot.expires_at == request.requested_at + timedelta(hours=24)


def test_get_policy_snapshot_reports_explicit_invalidation(
    trip_plan: TripPlan,
) -> None:
    request = PlannerPolicySnapshotRequest(
        trip_id=trip_plan.trip_id,
        requested_at=datetime(2026, 4, 11, 12, 0, tzinfo=UTC),
        snapshot_generated_at=datetime(2026, 4, 11, 11, 0, tzinfo=UTC),
        known_policy_version="outdated-version",
        invalidate_reason="policy rules rotated after planner cache warmup",
    )

    snapshot = get_policy_snapshot(trip_plan, request)

    assert snapshot.freshness == "invalidated"
    assert snapshot.invalidation_reason == request.invalidate_reason
    assert snapshot.invalidated_at == request.requested_at
    assert snapshot.versioning.compatible_with_planner_cache is False


def test_get_policy_snapshot_rejects_mismatched_trip_id(
    trip_plan: TripPlan,
) -> None:
    request = PlannerPolicySnapshotRequest(
        trip_id="TRIP-OTHER-999",
        requested_at=datetime(2026, 4, 11, 12, 0, tzinfo=UTC),
    )

    with pytest.raises(
        ValueError,
        match="PlannerPolicySnapshotRequest.trip_id does not match plan.trip_id",
    ):
        get_policy_snapshot(trip_plan, request)


def test_get_policy_snapshot_etag_changes_when_plan_changes(
    trip_plan: TripPlan,
) -> None:
    request = PlannerPolicySnapshotRequest(
        trip_id=trip_plan.trip_id,
        requested_at=datetime(2026, 4, 11, 12, 0, tzinfo=UTC),
    )
    changed_plan = trip_plan.model_copy(update={"purpose": "Changed scope"})

    original = get_policy_snapshot(trip_plan, request)
    changed = get_policy_snapshot(changed_plan, request)

    assert original.versioning.etag != changed.versioning.etag


def test_submit_proposal_returns_pending_contract(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        policy_api_module,
        "check_trip_plan",
        lambda _plan: PolicyCheckResult(status="pass", issues=[], policy_version="v1"),
    )
    request = PlannerProposalSubmissionRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-123",
        proposal_version="proposal-v1",
        payload={"selected_options": ["flight-1", "hotel-3"]},
        submitted_at=datetime(2026, 4, 11, 12, 30, tzinfo=UTC),
    )

    response = submit_proposal(trip_plan, request)

    assert response.operation == "submit_proposal"
    assert response.submission_status == "pending"
    assert response.execution_status is not None
    assert response.execution_status.state == "deferred"
    assert response.execution_status.terminal is False
    assert response.retry is not None
    assert response.status_endpoint is not None
    assert response.result_payload["proposal_id"] == request.proposal_id
    assert response.result_payload["submitted_payload_keys"] == ["selected_options"]


def test_submit_proposal_rejects_blocking_policy_verdict(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        policy_api_module,
        "check_trip_plan",
        lambda _plan: PolicyCheckResult(
            status="fail",
            issues=[
                PolicyIssue(
                    code="fare_evidence",
                    message="Fare evidence is required.",
                    severity="error",
                    context={"blocking": True},
                )
            ],
            policy_version="v1",
        ),
    )

    response = submit_proposal(
        trip_plan,
        PlannerProposalSubmissionRequest(
            trip_id=trip_plan.trip_id,
            proposal_id="proposal-blocked",
            proposal_version="proposal-v1",
            service_available=False,
        ),
    )

    assert response.submission_status == "failed"
    assert response.execution_status is not None
    assert response.execution_status.terminal is True
    assert response.error is not None
    assert response.error.code == "proposal_blocked_by_policy"
    assert response.result_payload["queue_state"] == "blocked_by_policy"
    assert response.result_payload["blocking_codes"] == ["fare_evidence"]


def test_submit_proposal_returns_succeeded_contract_for_approved_trip(
    trip_plan: TripPlan,
) -> None:
    approved_plan = trip_plan.model_copy(update={"status": "approved"})
    request = PlannerProposalSubmissionRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-123",
        proposal_version="proposal-v2",
        transport_pattern="sync",
        submitted_at=datetime(2026, 4, 11, 12, 35, tzinfo=UTC),
    )

    response = submit_proposal(approved_plan, request)

    assert response.submission_status == "succeeded"
    assert response.execution_status is not None
    assert response.execution_status.state == "succeeded"
    assert response.execution_status.terminal is True
    assert response.retry is None
    assert response.result_payload["queue_state"] == "completed"
    assert response.result_payload["approval_state"] == "approved"


def test_submit_proposal_returns_failed_contract_for_rejected_trip(
    trip_plan: TripPlan,
) -> None:
    rejected_plan = trip_plan.model_copy(update={"status": "rejected"})
    request = PlannerProposalSubmissionRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-123",
        proposal_version="proposal-v3",
        submitted_at=datetime(2026, 4, 11, 12, 40, tzinfo=UTC),
    )

    response = submit_proposal(rejected_plan, request)

    assert response.submission_status == "failed"
    assert response.execution_status is not None
    assert response.execution_status.state == "failed"
    assert response.error is not None
    assert response.error.code == "proposal_rejected"
    assert response.retry is None
    assert response.result_payload["approval_state"] == "rejected"


def test_submit_proposal_returns_unavailable_contract_when_service_down(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        policy_api_module,
        "check_trip_plan",
        lambda _plan: PolicyCheckResult(status="pass", issues=[], policy_version="v1"),
    )
    request = PlannerProposalSubmissionRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-123",
        proposal_version="proposal-v4",
        service_available=False,
        submitted_at=datetime(2026, 4, 11, 12, 45, tzinfo=UTC),
    )

    response = submit_proposal(trip_plan, request)

    assert response.submission_status == "unavailable"
    assert response.execution_status is None
    assert response.result_payload["queue_state"] == "unavailable"
    assert response.error is not None
    assert response.error.code == "planner_transport_unavailable"
    assert response.error.category == "availability"
    assert response.retry is not None
    assert response.retry.retryable is True


def test_poll_unavailable_proposal_then_retry_same_proposal(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        policy_api_module,
        "check_trip_plan",
        lambda _plan: PolicyCheckResult(status="pass", issues=[], policy_version="v1"),
    )
    submitted_plan = trip_plan.model_copy(update={"status": "submitted"})
    request = PlannerProposalSubmissionRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-unavailable",
        proposal_version="v1",
        service_available=False,
    )
    unavailable = submit_proposal(submitted_plan, request)
    execution_id = unavailable.result_payload["execution_id"]
    poll = poll_execution_status(
        submitted_plan,
        PlannerProposalStatusRequest(
            trip_id=request.trip_id,
            proposal_id=request.proposal_id,
            proposal_version=request.proposal_version,
            execution_id=str(execution_id),
            service_available=False,
        ),
    )

    assert poll.operation == "poll_execution_status"
    assert poll.submission_status == "unavailable"
    assert poll.result_payload == unavailable.result_payload
    assert "approval_state" not in poll.result_payload
    assert "result_endpoint" not in poll.result_payload
    assert poll.execution_status is None
    assert poll.proposal_status is None
    assert poll.retry is not None and poll.retry.retryable

    accepted = submit_proposal(
        submitted_plan, request.model_copy(update={"service_available": True})
    )
    assert accepted.submission_status == "pending"
    assert accepted.result_payload["queue_state"] == "awaiting_approval"
    assert accepted.result_payload["execution_id"] == execution_id
    assert accepted.request_id == unavailable.request_id
    assert accepted.correlation_id == unavailable.correlation_id


def test_poll_execution_status_returns_pending_contract_for_async_trip(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        policy_api_module,
        "check_trip_plan",
        lambda _plan: PolicyCheckResult(status="pass", issues=[], policy_version="v1"),
    )
    submit_request = PlannerProposalSubmissionRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-123",
        proposal_version="proposal-v5",
        transport_pattern="async",
        submitted_at=datetime(2026, 4, 11, 12, 49, tzinfo=UTC),
    )
    submit_response = submit_proposal(trip_plan, submit_request)
    request = PlannerProposalStatusRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-123",
        proposal_version="proposal-v5",
        execution_id=str(submit_response.result_payload["execution_id"]),
        transport_pattern="async",
        requested_at=datetime(2026, 4, 11, 12, 50, tzinfo=UTC),
    )

    response = poll_execution_status(trip_plan, request)

    assert response.operation == "poll_execution_status"
    assert response.submission_status == "pending"
    assert response.execution_status is not None
    # Not "running": the evaluation is already done; the request waits for an approver.
    assert response.execution_status.state == "deferred"
    assert response.retry is not None
    assert response.result_payload["result_endpoint"].endswith(
        f"/{submit_response.result_payload['execution_id']}/evaluation-result"
    )


def test_poll_execution_status_preserves_blocking_policy_verdict(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocking = PolicyCheckResult(
        status="fail",
        issues=[
            PolicyIssue(
                code="fare_evidence",
                message="Fare evidence is required.",
                severity="error",
                context={"blocking": True},
            )
        ],
        policy_version="v1",
    )
    monkeypatch.setattr(policy_api_module, "check_trip_plan", lambda _plan: blocking)
    request = PlannerProposalStatusRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-blocked",
        proposal_version="v1",
        execution_id=policy_api_module._proposal_execution_id(
            trip_id=trip_plan.trip_id,
            proposal_id="proposal-blocked",
            proposal_version="v1",
        ),
    )

    response = poll_execution_status(trip_plan, request)

    assert response.submission_status == "failed"
    assert response.execution_status is not None
    assert response.execution_status.terminal is True
    assert response.result_payload["queue_state"] == "blocked_by_policy"
    assert response.result_payload["evaluation_state"] == "completed"
    assert response.result_payload["blocking_codes"] == ["fare_evidence"]
    assert response.result_payload.get("approval_state") is None
    assert response.error is not None
    assert response.error.code == "proposal_blocked_by_policy"


def test_non_blocking_error_remains_accepted_during_status_poll(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    advisory = PolicyCheckResult(
        status="pass",
        issues=[
            PolicyIssue(
                code="advisory_error",
                message="An error-level advisory requires attention.",
                severity="error",
                context={"blocking": False},
            )
        ],
        policy_version="v1",
    )
    monkeypatch.setattr(policy_api_module, "check_trip_plan", lambda _plan: advisory)
    submitted = submit_proposal(
        trip_plan,
        PlannerProposalSubmissionRequest(
            trip_id=trip_plan.trip_id,
            proposal_id="proposal-advisory",
            proposal_version="v1",
            transport_pattern="async",
        ),
    )

    response = poll_execution_status(
        trip_plan,
        PlannerProposalStatusRequest(
            trip_id=trip_plan.trip_id,
            proposal_id="proposal-advisory",
            proposal_version="v1",
            execution_id=str(submitted.result_payload["execution_id"]),
            transport_pattern="async",
        ),
    )

    assert submitted.submission_status == "pending"
    assert response.submission_status == "pending"
    assert response.result_payload["queue_state"] == "awaiting_approval"
    assert response.error is None


@pytest.mark.parametrize("transport_pattern", ["sync", "async"])
def test_status_names_approval_as_pending_once_the_evaluation_exists(
    trip_plan: TripPlan, transport_pattern: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 1591: the status said "Proposal queued for evaluation." while the evaluation
    result endpoint already returned the verdict, and kept saying it until a person
    approved the trip."""

    monkeypatch.setattr(
        policy_api_module,
        "check_trip_plan",
        lambda _plan: PolicyCheckResult(status="pass", issues=[], policy_version="v1"),
    )
    submitted = submit_proposal(
        trip_plan,
        PlannerProposalSubmissionRequest(
            trip_id=trip_plan.trip_id,
            proposal_id="proposal-591",
            proposal_version="v1",
            transport_pattern=transport_pattern,
        ),
    )
    execution_id = str(submitted.result_payload["execution_id"])
    status = poll_execution_status(
        trip_plan,
        PlannerProposalStatusRequest(
            trip_id=trip_plan.trip_id,
            proposal_id="proposal-591",
            proposal_version="v1",
            execution_id=execution_id,
            transport_pattern=transport_pattern,
        ),
    )
    result = get_evaluation_result(
        trip_plan,
        PlannerProposalEvaluationRequest(
            trip_id=trip_plan.trip_id,
            proposal_id="proposal-591",
            proposal_version="v1",
            execution_id=execution_id,
        ),
    )

    assert result.outcome  # the verdict exists now
    assert status.execution_status is not None
    assert "queued for evaluation" not in status.execution_status.summary.lower()
    assert "approver" in status.execution_status.summary
    assert status.result_payload["queue_state"] == "awaiting_approval"
    assert status.result_payload["evaluation_state"] == "completed"
    assert status.result_payload["approval_state"] == "pending"
    assert status.execution_status.terminal is False


def test_poll_execution_status_preserves_supplied_correlation_id(
    trip_plan: TripPlan,
) -> None:
    submit_request = PlannerProposalSubmissionRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-abc",
        proposal_version="proposal-v6",
    )
    submit_response = submit_proposal(trip_plan, submit_request)
    request = PlannerProposalStatusRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-abc",
        proposal_version="proposal-v6",
        execution_id=str(submit_response.result_payload["execution_id"]),
        correlation_id=PlannerCorrelationId(value="corr-custom-123"),
        requested_at=datetime(2026, 4, 11, 12, 55, tzinfo=UTC),
    )

    response = poll_execution_status(trip_plan, request)

    assert response.correlation_id.value == "corr-custom-123"


def test_poll_execution_status_rejects_mismatched_execution_id(
    trip_plan: TripPlan,
) -> None:
    request = PlannerProposalStatusRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-bad",
        proposal_version="proposal-v7",
        execution_id="exec-wrong",
        requested_at=datetime(2026, 4, 11, 13, 0, tzinfo=UTC),
    )

    with pytest.raises(
        ValueError,
        match="PlannerProposalStatusRequest.execution_id does not match",
    ):
        poll_execution_status(trip_plan, request)


def test_get_evaluation_result_returns_non_compliant_contract(
    trip_plan: TripPlan,
) -> None:
    plan = trip_plan.model_copy(
        update={
            "selected_fare": Decimal("650.00"),
            "lowest_fare": Decimal("300.00"),
            "fare_evidence_attached": False,
            "comparable_hotels": [Decimal("140.00"), Decimal("165.00")],
            "selected_providers": {"airfare": "Blue Skies Airlines"},
        }
    )
    submit_response = submit_proposal(
        plan,
        PlannerProposalSubmissionRequest(
            trip_id=plan.trip_id,
            proposal_id="proposal-123",
            proposal_version="proposal-v8",
        ),
    )
    request = PlannerProposalEvaluationRequest(
        trip_id=plan.trip_id,
        proposal_id="proposal-123",
        proposal_version="proposal-v8",
        execution_id=str(submit_response.result_payload["execution_id"]),
        requested_at=datetime(2026, 4, 11, 13, 5, tzinfo=UTC),
    )

    result = get_evaluation_result(plan, request)

    assert isinstance(result, PlannerProposalEvaluationResult)
    assert result.outcome == "non_compliant"
    assert {issue.code for issue in result.blocking_issues} >= {
        "fare_comparison",
        "fare_evidence",
    }
    assert any(
        alternative.category == "airfare" and alternative.suggested_value == "300.00"
        for alternative in result.preferred_alternatives
    )
    assert any(guidance.code == "lower_trip_cost" for guidance in result.reoptimization_guidance)
    assert result.score_explanation.hard_blocked is True
    assert result.score_explanation.final_preference_score == 0
    assert any(
        effect.category == "hard_block" and effect.code == "fare_comparison"
        for effect in result.score_explanation.effects
    )


@pytest.mark.parametrize(
    ("severity", "blocking", "vetoes", "score", "categories"),
    [
        pytest.param("error", True, True, 0, ["hard_block"], id="blocking-error"),
        pytest.param("error", False, False, 95, ["preference_tradeoff"], id="non-blocking-error"),
        pytest.param(
            "warning",
            True,
            False,
            85,
            ["soft_penalty", "preference_tradeoff"],
            id="warning-with-blocking-flag",
        ),
        pytest.param(
            "warning",
            False,
            False,
            85,
            ["soft_penalty", "preference_tradeoff"],
            id="non-blocking-warning",
        ),
        pytest.param(
            "info", True, False, 95, ["preference_tradeoff"], id="info-with-blocking-flag"
        ),
    ],
)
def test_get_evaluation_result_uses_effective_blocking_for_eligibility_and_scoring(
    trip_plan: TripPlan,
    monkeypatch: pytest.MonkeyPatch,
    severity: policy_api_module.PolicyIssueSeverity,
    blocking: bool,
    vetoes: bool,
    score: int,
    categories: list[str],
) -> None:
    issue = PolicyIssue(
        code="advance_booking",
        message="Booked inside the preferred advance window.",
        severity=severity,
        context={"rule_id": "advance_booking", "blocking": blocking},
    )
    monkeypatch.setattr(
        policy_api_module,
        "check_trip_plan",
        lambda _plan: PolicyCheckResult(
            status="fail" if vetoes else "pass",
            issues=[issue],
            policy_version="v1",
        ),
    )
    plan = trip_plan.model_copy(
        update={"selected_fare": Decimal("325.00"), "lowest_fare": Decimal("300.00")}
    )
    submit_response = submit_proposal(
        plan,
        PlannerProposalSubmissionRequest(
            trip_id=plan.trip_id,
            proposal_id="proposal-123",
            proposal_version="proposal-v8-validation",
        ),
    )
    execution_id = str(submit_response.result_payload["execution_id"])
    status_response = poll_execution_status(
        plan,
        PlannerProposalStatusRequest(
            trip_id=plan.trip_id,
            proposal_id="proposal-123",
            proposal_version="proposal-v8-validation",
            execution_id=execution_id,
            requested_at=datetime(2026, 4, 11, 13, 6, tzinfo=UTC),
        ),
    )
    request = PlannerProposalEvaluationRequest(
        trip_id=plan.trip_id,
        proposal_id="proposal-123",
        proposal_version="proposal-v8-validation",
        execution_id=execution_id,
        requested_at=datetime(2026, 4, 11, 13, 6, tzinfo=UTC),
    )

    result = get_evaluation_result(plan, request)

    assert submit_response.submission_status == ("failed" if vetoes else "pending")
    assert status_response.submission_status == ("failed" if vetoes else "pending")
    assert status_response.result_payload.get("blocking_codes", []) == (
        [issue.code] if vetoes else []
    )
    assert result.outcome == ("non_compliant" if vetoes else "compliant")
    assert result.policy_result.issues == [issue]
    assert [item.code for item in result.blocking_issues] == ([issue.code] if vetoes else [])
    assert result.score_explanation.hard_blocked is vetoes
    assert result.score_explanation.final_preference_score == score
    assert [effect.category for effect in result.score_explanation.effects] == categories


@pytest.mark.parametrize(
    ("severity", "blocking", "vetoes"),
    [
        pytest.param("error", True, True, id="blocking-error"),
        pytest.param("error", False, False, id="non-blocking-error"),
        pytest.param("warning", True, False, id="warning-with-blocking-flag"),
        pytest.param("warning", False, False, id="non-blocking-warning"),
        pytest.param("info", True, False, id="info-with-blocking-flag"),
    ],
)
def test_policy_snapshot_and_check_trip_plan_use_effective_blocking(
    trip_plan: TripPlan,
    monkeypatch: pytest.MonkeyPatch,
    severity: policy_api_module.PolicyIssueSeverity,
    blocking: bool,
    vetoes: bool,
) -> None:
    monkeypatch.setenv(
        "POLICY_CONFIG",
        "rules:\n"
        "  - type: budget_limit\n"
        "    name: effective_blocking_budget\n"
        "    code: BUD-EFFECTIVE\n"
        f"    severity: {severity}\n"
        f"    blocking: {str(blocking).lower()}\n"
        "    trip_limit: 1\n",
    )
    compliant_plan = trip_plan.model_copy(
        update={
            "selected_fare": Decimal("325.00"),
            "lowest_fare": Decimal("300.00"),
            "cabin_class": "economy",
            "flight_duration_hours": 3.0,
            "fare_evidence_attached": True,
            "expenses": [],
        }
    )
    policy_result = check_trip_plan(compliant_plan)
    snapshot = get_policy_snapshot(compliant_plan)

    budget_issues = [issue for issue in policy_result.issues if issue.code == "BUD-EFFECTIVE"]
    budget_triggers = [
        trigger for trigger in snapshot.approval_triggers if trigger.code == "BUD-EFFECTIVE"
    ]
    assert policy_result.status == ("fail" if vetoes else "pass")
    assert snapshot.policy_status == ("fail" if vetoes else "pass")
    assert len(budget_issues) == 1
    assert len(budget_triggers) == 1
    assert budget_issues[0].severity == severity
    assert budget_issues[0].is_blocking is vetoes
    assert budget_triggers[0].blocking is vetoes
    assert budget_triggers[0].summary == budget_issues[0].message
    assert snapshot.budget_rules["blocking"] is vetoes


def test_get_evaluation_result_omits_preference_tradeoffs_when_hard_blocked(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        policy_api_module,
        "check_trip_plan",
        lambda _plan: PolicyCheckResult(
            status="fail",
            issues=[
                PolicyIssue(
                    code="advance_booking",
                    message="Booked too close to departure for business travel.",
                    severity="error",
                    context={"rule_id": "advance_booking"},
                )
            ],
            policy_version="v1",
        ),
    )
    plan = trip_plan.model_copy(
        update={"selected_fare": Decimal("325.00"), "lowest_fare": Decimal("300.00")}
    )
    submit_response = submit_proposal(
        plan,
        PlannerProposalSubmissionRequest(
            trip_id=plan.trip_id,
            proposal_id="proposal-123",
            proposal_version="proposal-v8-hard-tradeoff",
        ),
    )
    request = PlannerProposalEvaluationRequest(
        trip_id=plan.trip_id,
        proposal_id="proposal-123",
        proposal_version="proposal-v8-hard-tradeoff",
        execution_id=str(submit_response.result_payload["execution_id"]),
        requested_at=datetime(2026, 4, 11, 13, 7, tzinfo=UTC),
    )

    result = get_evaluation_result(plan, request)

    assert result.score_explanation.hard_blocked is True
    assert result.score_explanation.final_preference_score == 0
    assert all(
        effect.category != "preference_tradeoff" for effect in result.score_explanation.effects
    )


def test_get_evaluation_result_scores_mixed_preference_tradeoff(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        policy_api_module,
        "check_trip_plan",
        lambda _plan: PolicyCheckResult(status="pass", issues=[], policy_version="v1"),
    )
    plan = trip_plan.model_copy(
        update={"selected_fare": Decimal("325.00"), "lowest_fare": Decimal("300.00")}
    )
    submit_response = submit_proposal(
        plan,
        PlannerProposalSubmissionRequest(
            trip_id=plan.trip_id,
            proposal_id="proposal-123",
            proposal_version="proposal-v8-tradeoff",
        ),
    )
    request = PlannerProposalEvaluationRequest(
        trip_id=plan.trip_id,
        proposal_id="proposal-123",
        proposal_version="proposal-v8-tradeoff",
        execution_id=str(submit_response.result_payload["execution_id"]),
        requested_at=datetime(2026, 4, 11, 13, 7, tzinfo=UTC),
    )

    result = get_evaluation_result(plan, request)

    assert result.outcome == "compliant"
    assert result.preferred_alternatives[0].category == "airfare"
    assert result.score_explanation.final_preference_score == 95
    assert result.score_explanation.effects[0].category == "preference_tradeoff"


def test_policy_score_models_are_public_exports() -> None:
    assert policy_api_module.PlannerPolicyScoreEffect is PlannerPolicyScoreEffect
    assert policy_api_module.PlannerPolicyScoreExplanation is PlannerPolicyScoreExplanation
    assert "PlannerPolicyScoreEffect" in policy_api_module.__all__
    assert "PlannerPolicyScoreExplanation" in policy_api_module.__all__


def test_get_evaluation_result_returns_compliant_contract(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        policy_api_module,
        "check_trip_plan",
        lambda _plan: PolicyCheckResult(status="pass", issues=[], policy_version="v1"),
    )
    submit_response = submit_proposal(
        trip_plan,
        PlannerProposalSubmissionRequest(
            trip_id=trip_plan.trip_id,
            proposal_id="proposal-123",
            proposal_version="proposal-v9",
        ),
    )
    request = PlannerProposalEvaluationRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-123",
        proposal_version="proposal-v9",
        execution_id=str(submit_response.result_payload["execution_id"]),
        requested_at=datetime(2026, 4, 11, 13, 10, tzinfo=UTC),
    )

    result = get_evaluation_result(trip_plan, request)

    assert result.outcome == "compliant"
    assert result.blocking_issues == []
    assert result.exception_requirements == []
    assert result.reoptimization_guidance == []


def test_get_evaluation_result_returns_exception_required_contract(
    trip_plan: TripPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        policy_api_module,
        "check_trip_plan",
        lambda _plan: PolicyCheckResult(status="pass", issues=[], policy_version="v1"),
    )
    plan = trip_plan.model_copy(
        update={
            "exception_requests": [
                ExceptionRequest(
                    type=ExceptionType.DRIVING_VS_FLYING,
                    justification=(
                        "Driving keeps the traveler aligned with on-site equipment "
                        "handoff timing and avoids an otherwise disconnected arrival."
                    ),
                    requestor="alex.rivera",
                    amount=Decimal("180.00"),
                )
            ]
        }
    )
    submit_response = submit_proposal(
        plan,
        PlannerProposalSubmissionRequest(
            trip_id=plan.trip_id,
            proposal_id="proposal-123",
            proposal_version="proposal-v10",
        ),
    )
    request = PlannerProposalEvaluationRequest(
        trip_id=plan.trip_id,
        proposal_id="proposal-123",
        proposal_version="proposal-v10",
        execution_id=str(submit_response.result_payload["execution_id"]),
        requested_at=datetime(2026, 4, 11, 13, 15, tzinfo=UTC),
    )

    result = get_evaluation_result(plan, request)

    assert result.outcome == "exception_required"
    assert len(result.exception_requirements) == 1
    assert result.exception_requirements[0].type == "driving_vs_flying"
    assert any(
        guidance.code == "route_exception_workflow" for guidance in result.reoptimization_guidance
    )


def test_colon_delimited_identity_components_no_longer_collide_in_stable_ids() -> None:
    left = ("x", "a:b", "c")
    right = ("x:a", "b", "c")
    assert ":".join(left) == ":".join(right)
    assert policy_api_module._proposal_execution_id(
        trip_id=left[0], proposal_id=left[1], proposal_version=left[2]
    ) != policy_api_module._proposal_execution_id(
        trip_id=right[0], proposal_id=right[1], proposal_version=right[2]
    )


def test_canonical_identity_tuple_bytes_length_prefix_avoids_join_collisions() -> None:
    left = ("x", "a:b", "c")
    right = ("x:a", "b", "c")
    assert ":".join(left) == ":".join(right)
    assert policy_api_module._canonical_identity_tuple_bytes(
        *left
    ) != policy_api_module._canonical_identity_tuple_bytes(*right)


def test_assert_matching_proposal_execution_identity_rejects_identity_change() -> None:
    stored = PlannerProposalSubmissionRequest(
        trip_id="trip-a",
        proposal_id="prop-b",
        proposal_version="v1",
    )
    incoming = PlannerProposalSubmissionRequest(
        trip_id="trip-a",
        proposal_id="prop-b-swapped",
        proposal_version="v1",
    )
    execution_id = policy_api_module._proposal_execution_id(
        trip_id=stored.trip_id,
        proposal_id=stored.proposal_id,
        proposal_version=stored.proposal_version,
    )

    with pytest.raises(ValueError, match="Cannot replace an existing proposal execution"):
        policy_api_module.assert_matching_proposal_execution_identity(
            execution_id,
            stored=stored,
            incoming=incoming,
        )


def test_distinct_valid_identity_tuples_produce_distinct_operation_ids() -> None:
    first = PlannerProposalSubmissionRequest(
        trip_id="trip:one",
        proposal_id="prop:alpha",
        proposal_version="v1",
    )
    second = PlannerProposalSubmissionRequest(
        trip_id="trip",
        proposal_id="one:prop:alpha",
        proposal_version="v1",
    )
    assert ":".join((first.trip_id, first.proposal_id, first.proposal_version)) == ":".join(
        (second.trip_id, second.proposal_id, second.proposal_version)
    )

    first_execution = policy_api_module._proposal_execution_id(
        trip_id=first.trip_id,
        proposal_id=first.proposal_id,
        proposal_version=first.proposal_version,
    )
    second_execution = policy_api_module._proposal_execution_id(
        trip_id=second.trip_id,
        proposal_id=second.proposal_id,
        proposal_version=second.proposal_version,
    )
    assert first_execution != second_execution

    first_request = policy_api_module._proposal_request_id(
        "submit_proposal",
        trip_id=first.trip_id,
        proposal_id=first.proposal_id,
        proposal_version=first.proposal_version,
        provided=None,
    )
    second_request = policy_api_module._proposal_request_id(
        "submit_proposal",
        trip_id=second.trip_id,
        proposal_id=second.proposal_id,
        proposal_version=second.proposal_version,
        provided=None,
    )
    assert first_request != second_request

    first_correlation = policy_api_module._proposal_correlation_id(
        trip_id=first.trip_id,
        proposal_id=first.proposal_id,
        proposal_version=first.proposal_version,
        provided=None,
    )
    second_correlation = policy_api_module._proposal_correlation_id(
        trip_id=second.trip_id,
        proposal_id=second.proposal_id,
        proposal_version=second.proposal_version,
        provided=None,
    )
    assert first_correlation.value != second_correlation.value


def test_proposal_submission_content_matches_ignores_transport_metadata() -> None:
    submitted_at = datetime(2026, 4, 11, 12, 0, tzinfo=UTC)
    stored = PlannerProposalSubmissionRequest(
        trip_id="trip-a",
        proposal_id="prop-b",
        proposal_version="v1",
        payload={"selected_options": ["flight-1"]},
        submitted_at=submitted_at,
        request_id="req-1",
    )
    incoming = stored.model_copy(
        update={
            "submitted_at": datetime(2026, 4, 11, 13, 0, tzinfo=UTC),
            "request_id": "req-2",
            "transport_pattern": "sync",
        }
    )
    from travel_plan_permission.planner_execution_lookup import planner_submission_content_matches

    assert planner_submission_content_matches(stored, incoming)


def test_record_submission_replays_stored_response_for_matching_identity_tuple(
    trip_plan: TripPlan,
) -> None:
    from travel_plan_permission import http_service

    store = http_service.PlannerProposalStore()
    try:
        first_submitted_at = datetime(2026, 4, 11, 10, 0, tzinfo=UTC)
        request = PlannerProposalSubmissionRequest(
            trip_id=trip_plan.trip_id,
            proposal_id="proposal-store-replay",
            proposal_version="proposal-v1",
            submitted_at=first_submitted_at,
        )
        first_response = submit_proposal(trip_plan, request)
        replayed = store.record_submission(trip_plan, request, first_response)
        assert replayed.model_dump(mode="json") == first_response.model_dump(mode="json")

        retry_request = request.model_copy(
            update={"submitted_at": datetime(2026, 4, 11, 11, 30, tzinfo=UTC)}
        )
        fresh_response = submit_proposal(trip_plan, retry_request)
        assert fresh_response.model_dump(mode="json") != first_response.model_dump(mode="json")

        replayed = store.record_submission(trip_plan, retry_request, fresh_response)
        assert replayed.model_dump(mode="json") == first_response.model_dump(mode="json")
        stored = store.lookup_submission(str(first_response.result_payload["execution_id"]))
        assert stored is not None
        assert stored.response.model_dump(mode="json") == first_response.model_dump(mode="json")
    finally:
        store.close()


def test_repeated_identity_tuple_preserves_stable_submission_ids(
    trip_plan: TripPlan,
) -> None:
    request = PlannerProposalSubmissionRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-repeat",
        proposal_version="proposal-v1",
    )
    first = submit_proposal(trip_plan, request)
    second = submit_proposal(trip_plan, request)

    assert first.result_payload["execution_id"] == second.result_payload["execution_id"]
    assert first.request_id == second.request_id
    assert first.correlation_id == second.correlation_id
    assert first.model_dump(mode="json") == second.model_dump(mode="json")


@pytest.mark.parametrize(
    ("trip_id", "encoded_trip_id"),
    [("", b"\x00\x00\x00\x00"), ("trip\x00id", b"\x00\x00\x00\x07trip\x00id")],
    ids=["empty", "nul"],
)
def test_canonical_identity_tuple_bytes_preserves_legacy_components(
    trip_id: str, encoded_trip_id: bytes
) -> None:
    request = PlannerProposalSubmissionRequest(
        trip_id=trip_id, proposal_id="proposal-123", proposal_version="v1"
    )
    encoded = policy_api_module._canonical_identity_tuple_bytes(
        request.trip_id, request.proposal_id, request.proposal_version
    )
    assert encoded == encoded_trip_id + b"\x00\x00\x00\x0cproposal-123\x00\x00\x00\x02v1"


def test_poll_execution_status_accepts_legacy_execution_id_encoding(
    trip_plan: TripPlan,
) -> None:
    request = PlannerProposalSubmissionRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-legacy",
        proposal_version="proposal-v3",
    )
    submit_response = submit_proposal(trip_plan, request)
    legacy_execution_id = policy_api_module._legacy_stable_operation_id(
        "exec",
        request.trip_id,
        request.proposal_id,
        request.proposal_version,
    )
    status_request = PlannerProposalStatusRequest(
        trip_id=request.trip_id,
        proposal_id=request.proposal_id,
        proposal_version=request.proposal_version,
        execution_id=legacy_execution_id,
        requested_at=datetime(2026, 4, 11, 13, 10, tzinfo=UTC),
    )

    response = poll_execution_status(trip_plan, status_request)

    assert response.operation == "poll_execution_status"
    assert legacy_execution_id != submit_response.result_payload["execution_id"]
    assert response.result_payload["execution_id"] == submit_response.result_payload["execution_id"]


def test_get_evaluation_result_accepts_legacy_execution_id_encoding(
    trip_plan: TripPlan,
) -> None:
    request = PlannerProposalSubmissionRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-legacy-eval",
        proposal_version="proposal-v4",
    )
    submit_response = submit_proposal(trip_plan, request)
    legacy_execution_id = policy_api_module._legacy_stable_operation_id(
        "exec",
        request.trip_id,
        request.proposal_id,
        request.proposal_version,
    )
    evaluation_request = PlannerProposalEvaluationRequest(
        trip_id=request.trip_id,
        proposal_id=request.proposal_id,
        proposal_version=request.proposal_version,
        execution_id=legacy_execution_id,
        requested_at=datetime(2026, 4, 11, 13, 25, tzinfo=UTC),
    )

    response = get_evaluation_result(trip_plan, evaluation_request)

    assert response.proposal_id == request.proposal_id
    assert legacy_execution_id != submit_response.result_payload["execution_id"]


def test_get_evaluation_result_rejects_mismatched_execution_id(
    trip_plan: TripPlan,
) -> None:
    request = PlannerProposalEvaluationRequest(
        trip_id=trip_plan.trip_id,
        proposal_id="proposal-bad",
        proposal_version="proposal-v11",
        execution_id="exec-wrong",
        requested_at=datetime(2026, 4, 11, 13, 20, tzinfo=UTC),
    )

    with pytest.raises(
        ValueError,
        match="PlannerProposalEvaluationRequest.execution_id does not match",
    ):
        get_evaluation_result(trip_plan, request)


@pytest.mark.parametrize(
    ("proposal_id", "expected_segment"),
    [
        ("proposal-123", "proposal-123"),
        ("April 1", "April%201"),
        ("April #1", "April%20%231"),
        ("April?v=1", "April%3Fv%3D1"),
    ],
    ids=["ordinary", "space", "fragment", "query"],
)
def test_submit_proposal_percent_encodes_status_endpoint(
    trip_plan: TripPlan,
    proposal_id: str,
    expected_segment: str,
) -> None:
    request = PlannerProposalSubmissionRequest(
        trip_id=trip_plan.trip_id,
        proposal_id=proposal_id,
        proposal_version="proposal-v1",
        submitted_at=datetime(2026, 4, 11, 12, 30, tzinfo=UTC),
    )

    response = submit_proposal(trip_plan, request)
    execution_id = response.result_payload["execution_id"]

    assert response.status_endpoint == (
        f"GET /api/planner/proposals/{expected_segment}/executions/{execution_id}"
    )


@pytest.mark.parametrize(
    "proposal_id",
    ["regional/123", "regional\\123", "", "   ", ".", "..", "proposal\n1", "proposal\x001"],
    ids=["slash", "backslash", "empty", "whitespace", "dot", "dotdot", "newline", "nul"],
)
def test_submit_proposal_rejects_unsupported_proposal_id(
    trip_plan: TripPlan,
    proposal_id: str,
) -> None:
    request = PlannerProposalSubmissionRequest(
        trip_id=trip_plan.trip_id,
        proposal_id=proposal_id,
        proposal_version="proposal-v1",
        submitted_at=datetime(2026, 4, 11, 12, 30, tzinfo=UTC),
    )

    with pytest.raises(ValueError, match="Unsupported proposal_id"):
        submit_proposal(trip_plan, request)


def test_runtime_config_files_are_packaged() -> None:
    """Every runtime YAML the default engines need must live inside the package.

    The parent-directory search each engine performs only succeeds in a source
    checkout, so a file present solely at the repository root is absent from a
    built wheel and the engine cannot construct. See issue #1434.
    """

    from importlib import resources

    package_config = resources.files("travel_plan_permission").joinpath("config")
    for filename in (
        "policy.yaml",
        "validation.yaml",
        "providers.yaml",
        "approval_rules.yaml",
    ):
        assert package_config.joinpath(filename).is_file(), (
            f"{filename} is not packaged; a built wheel would omit it and the "
            "corresponding engine would raise FileNotFoundError"
        )


def test_default_engines_construct_from_installed_wheel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default engines must construct with no source-tree config available.

    This simulates an installed distribution by disabling the parent-directory
    search, leaving the packaged resource as the only possible source.
    """

    from travel_plan_permission import policy as policy_module
    from travel_plan_permission import providers as providers_module
    from travel_plan_permission import validation as validation_module

    monkeypatch.setattr(policy_module, "_default_policy_path", lambda: None)
    monkeypatch.setattr(
        validation_module.PolicyValidator,
        "_default_config_path",
        staticmethod(lambda: None),
    )
    monkeypatch.setattr(
        providers_module.ProviderRegistry,
        "_default_config_path",
        staticmethod(lambda: None),
    )

    assert policy_module.PolicyEngine.from_file() is not None
    assert validation_module.PolicyValidator.from_file() is not None
    assert providers_module.ProviderRegistry.from_file() is not None


def test_planner_verdict_path_works_without_source_tree_config(
    monkeypatch: pytest.MonkeyPatch, trip_plan: TripPlan
) -> None:
    """check_trip_plan must not raise FileNotFoundError in an installed distribution.

    It constructs both PolicyEngine and PolicyValidator, so it needs two packaged
    files. This is the entry point that was unusable from a wheel.
    """

    from travel_plan_permission import policy as policy_module
    from travel_plan_permission import validation as validation_module

    monkeypatch.setattr(policy_module, "_default_policy_path", lambda: None)
    monkeypatch.setattr(
        validation_module.PolicyValidator,
        "_default_config_path",
        staticmethod(lambda: None),
    )

    result = check_trip_plan(trip_plan)
    assert result.status in {"pass", "fail"}


@pytest.mark.parametrize("input_kind", ["copied", "mutated"])
def test_check_trip_plan_rejects_inverted_dates(
    trip_plan: TripPlan, input_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    early_return = trip_plan.departure_date - timedelta(days=1)
    if input_kind == "copied":
        plan = trip_plan.model_copy(update={"return_date": early_return})
    else:
        plan = trip_plan
        plan.return_date = early_return

    def unexpected_context(_plan: TripPlan) -> PolicyContext:
        pytest.fail("Inverted dates must be rejected before policy costing")

    monkeypatch.setattr(policy_api_module, "_context_from_plan", unexpected_context)
    with pytest.raises(ValidationError) as error:
        check_trip_plan(plan)
    assert early_return.isoformat() in str(error.value)
    assert plan.departure_date.isoformat() in str(error.value)


@pytest.mark.parametrize("nights", [0, 1, 3])
def test_plan_field_values_preserves_valid_trip_nights(trip_plan: TripPlan, nights: int) -> None:
    plan = trip_plan.model_copy(
        update={
            "return_date": trip_plan.departure_date + timedelta(days=nights),
            "expected_costs": {"parking_estimate": Decimal("30")},
        }
    )
    fields = policy_api_module._plan_field_values(plan)
    assert fields["parking_daily_rate"] == Decimal("30") / Decimal(nights or 1)
