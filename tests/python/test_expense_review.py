"""Unit tests for expense-review policy and warning helpers."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pytest
import yaml

from travel_plan_permission import expense_review
from travel_plan_permission.expense_review import (
    _build_report_with_non_reimbursable_policy,
    _evaluate_non_reimbursable_rule,
    _receipt_review_warnings,
)
from travel_plan_permission.models import ApprovalStatus, ExpenseCategory, ExpenseItem
from travel_plan_permission.policy import PolicyEngine
from travel_plan_permission.receipts import Receipt, ReceiptExtractionResult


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

    assert report.approval_status == ApprovalStatus.FLAGGED
    assert artifacts == {}
    assert any("Policy configuration is unavailable" in error for error in validation_errors)
    assert review_warnings == []


def test_build_report_records_error_when_policy_config_invalid_yaml(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_yaml(_: object = None) -> PolicyEngine:
        raise yaml.YAMLError("invalid policy yaml")

    monkeypatch.setattr(expense_review.PolicyEngine, "from_file", staticmethod(_raise_yaml))
    validation_errors: list[str] = []

    _report, artifacts = _build_report_with_non_reimbursable_policy(
        draft_id="draft-policy-invalid",
        expense=_reimbursable_meal_expense(),
        answers={"trip_id": "TRIP-1", "traveler_name": "Traveler", "cost_center": ""},
        validation_errors=validation_errors,
        review_warnings=[],
        artifact_builder=lambda **_: {"csv": "unexpected"},
    )

    assert _report.approval_status == ApprovalStatus.FLAGGED
    assert artifacts == {}
    assert any("not valid YAML" in error for error in validation_errors)


def test_build_report_records_error_when_policy_config_has_invalid_decimal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_invalid(_: object = None) -> PolicyEngine:
        raise InvalidOperation("invalid fare_comparison threshold")

    monkeypatch.setattr(expense_review.PolicyEngine, "from_file", staticmethod(_raise_invalid))
    validation_errors: list[str] = []

    report, artifacts = _build_report_with_non_reimbursable_policy(
        draft_id="draft-policy-bad-decimal",
        expense=_reimbursable_meal_expense(),
        answers={"trip_id": "TRIP-1", "traveler_name": "Traveler", "cost_center": ""},
        validation_errors=validation_errors,
        review_warnings=[],
        artifact_builder=lambda **_: {"csv": "unexpected"},
    )

    assert report.approval_status == ApprovalStatus.FLAGGED
    assert artifacts == {}
    assert any("invalid numeric values" in error for error in validation_errors)


def test_build_report_adds_advisory_warning_for_non_blocking_non_reimbursable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy_yaml = """
rules:
  non_reimbursable:
    blocked_keywords: [liquor]
    severity: advisory
"""
    advisory_engine = PolicyEngine.from_yaml(policy_yaml)

    def _from_file(_: object = None) -> PolicyEngine:
        return advisory_engine

    monkeypatch.setattr(expense_review.PolicyEngine, "from_file", staticmethod(_from_file))
    liquor_expense = ExpenseItem(
        category=ExpenseCategory.MEALS,
        description="Hotel bar wine and liquor",
        amount=Decimal("19.00"),
        expense_date=date.today(),
    )
    review_warnings: list[str] = []

    report, artifacts = _build_report_with_non_reimbursable_policy(
        draft_id="draft-advisory",
        expense=liquor_expense,
        answers={"trip_id": "TRIP-1", "traveler_name": "Traveler", "cost_center": ""},
        validation_errors=[],
        review_warnings=review_warnings,
        artifact_builder=lambda **_: {"csv": "ok"},
    )

    assert artifacts == {"csv": "ok"}
    assert any("Policy warning (non_reimbursable)" in warning for warning in review_warnings)
    assert not any("Policy block (non_reimbursable)" in warning for warning in review_warnings)


def test_build_report_respects_configured_non_reimbursable_keywords(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy_yaml = """
rules:
  non_reimbursable:
    blocked_keywords: [souvenir]
    severity: blocking
"""
    custom_engine = PolicyEngine.from_yaml(policy_yaml)

    def _from_file(_: object = None) -> PolicyEngine:
        return custom_engine

    monkeypatch.setattr(expense_review.PolicyEngine, "from_file", staticmethod(_from_file))
    answers = {"trip_id": "TRIP-1", "traveler_name": "Traveler", "cost_center": ""}

    souvenir_expense = ExpenseItem(
        category=ExpenseCategory.MEALS,
        description="Conference souvenir mug",
        amount=Decimal("12.00"),
        expense_date=date.today(),
    )
    blocked_report, blocked_artifacts = _build_report_with_non_reimbursable_policy(
        draft_id="draft-souvenir",
        expense=souvenir_expense,
        answers=answers,
        validation_errors=[],
        review_warnings=[],
        artifact_builder=lambda **_: {"csv": "blocked"},
    )
    assert blocked_report.approval_status == ApprovalStatus.FLAGGED
    assert blocked_artifacts == {}

    liquor_expense = ExpenseItem(
        category=ExpenseCategory.MEALS,
        description="Hotel bar wine and liquor",
        amount=Decimal("19.00"),
        expense_date=date.today(),
    )
    allowed_report, allowed_artifacts = _build_report_with_non_reimbursable_policy(
        draft_id="draft-liquor",
        expense=liquor_expense,
        answers=answers,
        validation_errors=[],
        review_warnings=[],
        artifact_builder=lambda **_: {"csv": "allowed"},
    )
    assert allowed_artifacts == {"csv": "allowed"}
    assert allowed_report.approval_status == ApprovalStatus.AUTO_APPROVED


def _receipt(*, total: str) -> Receipt:
    return Receipt.from_manual_entry(
        total=Decimal(total),
        date=date(2025, 10, 9),
        vendor="Pine Street Suites",
        file_reference="receipt.pdf",
        file_size_bytes=1024,
    )


def test_receipt_review_warnings_flags_expense_over_receipt_total() -> None:
    warnings, errors = _receipt_review_warnings(
        expense_amount=Decimal("477.00"),
        receipt=_receipt(total="47.70"),
        receipt_extraction=None,
        amount_discrepancy_explanation="Manager approved partial lodging bundle.",
    )

    assert errors == []
    assert warnings == [
        "Amount mismatch: claimed expense amount (477.00) exceeds "
        "attached receipt total (47.70); verify the discrepancy before reimbursement."
    ]


def test_receipt_review_warnings_warning_when_expense_exceeds_with_accounting_disposition() -> None:
    warnings, errors = _receipt_review_warnings(
        expense_amount=Decimal("477.00"),
        receipt=_receipt(total="47.70"),
        receipt_extraction=None,
        amount_discrepancy_explanation="Accounting noted bundled taxes not on receipt scan.",
    )

    assert errors == []
    assert warnings == [
        "Amount mismatch: claimed expense amount (477.00) exceeds "
        "attached receipt total (47.70); verify the discrepancy before reimbursement."
    ]


def test_receipt_review_warnings_validation_error_when_expense_exceeds_without_explanation() -> (
    None
):
    warnings, errors = _receipt_review_warnings(
        expense_amount=Decimal("477.00"),
        receipt=_receipt(total="47.70"),
        receipt_extraction=None,
        amount_discrepancy_explanation=None,
    )

    assert warnings == []
    assert errors == [
        "Amount mismatch: claimed expense amount (477.00) exceeds "
        "attached receipt total (47.70); verify the discrepancy before reimbursement."
    ]


def test_receipt_review_warnings_validation_error_when_explanation_is_whitespace_only() -> None:
    warnings, errors = _receipt_review_warnings(
        expense_amount=Decimal("477.00"),
        receipt=_receipt(total="47.70"),
        receipt_extraction=None,
        amount_discrepancy_explanation="   \t  ",
    )

    assert warnings == []
    assert errors == [
        "Amount mismatch: claimed expense amount (477.00) exceeds "
        "attached receipt total (47.70); verify the discrepancy before reimbursement."
    ]


def test_receipt_review_warnings_flags_expense_under_receipt_total() -> None:
    warnings, errors = _receipt_review_warnings(
        expense_amount=Decimal("50.00"),
        receipt=_receipt(total="80.00"),
        receipt_extraction=None,
    )

    assert errors == []
    assert warnings == [
        "Amount mismatch: claimed expense amount (50.00) is less than "
        "attached receipt total (80.00); verify the discrepancy before reimbursement."
    ]


def test_receipt_review_warnings_skips_amount_mismatch_when_claimed_amount_not_finite() -> None:
    warnings, errors = _receipt_review_warnings(
        expense_amount=Decimal("NaN"),
        receipt=_receipt(total="47.70"),
        receipt_extraction=None,
    )

    assert warnings == []
    assert errors == []


def test_receipt_review_warnings_silent_when_amounts_match() -> None:
    warnings, errors = _receipt_review_warnings(
        expense_amount=Decimal("80.00"),
        receipt=_receipt(total="80.00"),
        receipt_extraction=ReceiptExtractionResult(
            text="Pine Street Suites\nTotal: 80.00\n2025-10-09",
            total=Decimal("80.00"),
            date=date(2025, 10, 9),
            vendor="Pine Street Suites",
        ),
    )

    assert warnings == []
    assert errors == []


def test_receipt_review_warnings_ocr_override_without_amount_mismatch() -> None:
    warnings, errors = _receipt_review_warnings(
        expense_amount=Decimal("80.00"),
        receipt=_receipt(total="80.00"),
        receipt_extraction=ReceiptExtractionResult(
            text="Pine Street Suites\nTotal: 47.70\n2025-10-09",
            total=Decimal("47.70"),
            date=date(2025, 10, 9),
            vendor="Pine Street Suites",
        ),
    )

    assert errors == []
    assert len(warnings) == 1
    assert warnings[0].startswith("Manual receipt entry overrides OCR values for total.")
    assert "Amount mismatch" not in warnings[0]
