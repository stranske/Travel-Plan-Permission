"""Unit tests for expense-review warning helpers."""

from datetime import date
from decimal import Decimal

from travel_plan_permission.expense_review import _receipt_review_warnings
from travel_plan_permission.receipts import Receipt, ReceiptExtractionResult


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
