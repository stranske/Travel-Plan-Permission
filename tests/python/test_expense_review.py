from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from travel_plan_permission import expense_review
from travel_plan_permission.expense_review import (
    _build_report_with_non_reimbursable_policy,
    _evaluate_non_reimbursable_rule,
)
from travel_plan_permission.models import ApprovalStatus, ExpenseCategory, ExpenseItem
from travel_plan_permission.policy import PolicyEngine


def test_expense_review_does_not_duplicate_blocked_keyword_config() -> None:
    """Blocked keywords must live in PolicyEngine / policy.yaml, not expense_review."""

    source = Path(expense_review.__file__).read_text(encoding="utf-8")
    assert "blocked_keywords" not in source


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


def _reimbursable_meal_expense() -> ExpenseItem:
    return ExpenseItem(
        category=ExpenseCategory.MEALS,
        description="Team lunch at airport cafe",
        amount=Decimal("24.50"),
        expense_date=date.today(),
    )


def test_build_report_records_error_when_policy_config_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_missing(_: object = None) -> PolicyEngine:
        raise FileNotFoundError("policy.yaml missing")

    monkeypatch.setattr(expense_review.PolicyEngine, "from_file", staticmethod(_raise_missing))
    validation_errors: list[str] = []
    review_warnings: list[str] = []

    report, artifacts = _build_report_with_non_reimbursable_policy(
        draft_id="draft-policy-missing",
        expense=_reimbursable_meal_expense(),
        answers={"trip_id": "TRIP-1", "traveler_name": "Traveler", "cost_center": ""},
        validation_errors=validation_errors,
        review_warnings=review_warnings,
        artifact_builder=lambda **_: {"csv": "ok"},
    )

    assert report.approval_status in {ApprovalStatus.AUTO_APPROVED, ApprovalStatus.FLAGGED}
    assert artifacts == {"csv": "ok"}
    assert any("Policy configuration is unavailable" in error for error in validation_errors)
    assert review_warnings == []


def test_build_report_records_error_when_policy_config_invalid_yaml(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_yaml(_: object = None) -> PolicyEngine:
        raise yaml.YAMLError("invalid policy yaml")

    monkeypatch.setattr(expense_review.PolicyEngine, "from_file", staticmethod(_raise_yaml))
    validation_errors: list[str] = []

    _build_report_with_non_reimbursable_policy(
        draft_id="draft-policy-invalid",
        expense=_reimbursable_meal_expense(),
        answers={"trip_id": "TRIP-1", "traveler_name": "Traveler", "cost_center": ""},
        validation_errors=validation_errors,
        review_warnings=[],
        artifact_builder=lambda **_: {},
    )

    assert any("not valid YAML" in error for error in validation_errors)
