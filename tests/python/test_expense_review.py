from __future__ import annotations

from datetime import date
from decimal import Decimal

from travel_plan_permission.expense_review import (
    _build_report_with_non_reimbursable_policy,
    _evaluate_non_reimbursable_rule,
)
from travel_plan_permission.models import ApprovalStatus, ExpenseCategory, ExpenseItem


def test_evaluate_non_reimbursable_rule_blocks_keywords_from_policy_yaml() -> None:
    expense = ExpenseItem(
        category=ExpenseCategory.MEALS,
        description="Hotel bar wine and liquor",
        amount=Decimal("19.00"),
        expense_date=date.today(),
    )

    result = _evaluate_non_reimbursable_rule([expense])

    assert result is not None
    assert not result.passed
    assert "liquor" in result.message.lower()


def test_evaluate_non_reimbursable_rule_passes_reimbursable_meal() -> None:
    expense = ExpenseItem(
        category=ExpenseCategory.MEALS,
        description="Team lunch at airport cafe",
        amount=Decimal("24.50"),
        expense_date=date.today(),
    )

    result = _evaluate_non_reimbursable_rule([expense])

    assert result is not None
    assert result.passed


def test_evaluate_non_reimbursable_rule_blocks_alcohol_from_policy_yaml() -> None:
    """Blocked keywords must come from config/policy.yaml via PolicyEngine, not local lists."""

    expense = ExpenseItem(
        category=ExpenseCategory.MEALS,
        description="Conference dinner with alcohol tasting",
        amount=Decimal("62.00"),
        expense_date=date.today(),
    )

    result = _evaluate_non_reimbursable_rule([expense])

    assert result is not None
    assert not result.passed
    assert "alcohol" in result.message.lower()


def test_build_report_suppresses_artifacts_when_policy_blocks() -> None:
    expense = ExpenseItem(
        category=ExpenseCategory.MEALS,
        description="Personal spa massage",
        amount=Decimal("45.00"),
        expense_date=date.today(),
    )
    validation_errors: list[str] = []
    review_warnings: list[str] = []
    answers = {
        "trip_id": "TRIP-TEST-1",
        "traveler_name": "Traveler",
        "cost_center": "",
    }

    def artifact_builder(**_: object) -> dict[str, object]:
        raise AssertionError("export artifacts must not be built for blocked expenses")

    report, artifacts = _build_report_with_non_reimbursable_policy(
        draft_id="draft-1",
        expense=expense,
        answers=answers,
        validation_errors=validation_errors,
        review_warnings=review_warnings,
        artifact_builder=artifact_builder,
    )

    assert report.approval_status == ApprovalStatus.FLAGGED
    assert artifacts == {}
    assert any("non-reimbursable" in error.lower() for error in validation_errors)
    assert any("Policy block (non_reimbursable)" in warning for warning in review_warnings)
