"""Expense-review state construction, isolated from HTTP route wiring."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

import yaml
from pydantic import ValidationError

from .approval import ApprovalEngine
from .models import ApprovalStatus, ExpenseCategory, ExpenseItem, ExpenseReport
from .policy import PolicyContext, PolicyEngine, PolicyResult, Severity
from .receipts import Receipt, ReceiptExtractionResult, ReceiptProcessor


def _evaluate_non_reimbursable_rule(expenses: list[ExpenseItem]) -> PolicyResult | None:
    """Run the configured non-reimbursable policy rule against expense items."""

    engine = PolicyEngine.from_file()
    for rule in engine.rules:
        if rule.rule_id == "non_reimbursable":
            return rule.evaluate(PolicyContext(expenses=expenses))
    return None


def _expense_currency_from_answers(answers: dict[str, object]) -> str:
    """Resolve the expense currency, defaulting to USD for legacy callers."""

    raw = answers.get("expense_currency")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "USD"
    return str(raw).strip().upper()


def _parse_decimal_input(value: object) -> Decimal:
    """Parse one user-entered decimal without masking later arithmetic failures."""

    try:
        return Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(
            "One or more currency amounts are not valid decimal values."
        ) from exc


def _format_currency_amount(amount: Decimal) -> str:
    """Format a decimal amount with two decimal places unless extra precision is needed."""

    if not amount.is_finite() or abs(amount.adjusted()) > 20:
        return str(amount)
    quantized = amount.quantize(Decimal("0.01"))
    if quantized == amount:
        return f"{quantized:.2f}"
    return f"{amount:f}"


def _amount_discrepancy_explanation(answers: dict[str, object]) -> str:
    """Return reviewer notes that explain a claimed amount above the receipt total."""

    for key in ("manager_disposition", "accounting_disposition"):
        value = answers.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _receipt_review_warnings(
    *,
    expense_amount: Decimal,
    receipt: Receipt,
    receipt_extraction: ReceiptExtractionResult | None,
    amount_discrepancy_explanation: str | None = None,
) -> tuple[list[str], list[str]]:
    """Collect reviewer warnings and validation errors for an attached receipt."""

    warnings: list[str] = []
    validation_errors: list[str] = []
    if receipt_extraction is not None:
        mismatches = [
            name
            for name, extracted, actual in (
                ("vendor", receipt_extraction.vendor, receipt.vendor),
                ("total", receipt_extraction.total, receipt.total),
                ("date", receipt_extraction.date, receipt.date),
            )
            if extracted is not None and extracted != actual
        ]
        if mismatches:
            warnings.append(
                "Manual receipt entry overrides OCR values for "
                + ", ".join(mismatches)
                + "."
            )
    if (
        expense_amount.is_finite()
        and receipt.total.is_finite()
        and expense_amount != receipt.total
    ):
        relation = "exceeds" if expense_amount > receipt.total else "is less than"
        message = (
            "Amount mismatch: claimed expense amount "
            f"({_format_currency_amount(expense_amount)}) {relation} "
            f"attached receipt total ({_format_currency_amount(receipt.total)}); "
            "verify the discrepancy before reimbursement."
        )
        if (
            expense_amount > receipt.total
            and not (amount_discrepancy_explanation or "").strip()
        ):
            validation_errors.append(message)
        else:
            warnings.append(message)
    return warnings, validation_errors


def _build_report_with_non_reimbursable_policy(
    *,
    draft_id: str,
    expense: ExpenseItem,
    answers: dict[str, object],
    validation_errors: list[str],
    review_warnings: list[str],
    artifact_builder: Callable[..., dict[str, Any]],
) -> tuple[ExpenseReport, dict[str, object]]:
    """Evaluate approval and non-reimbursable policy, then build export artifacts."""

    expenses = [expense]
    non_reimbursable_result: PolicyResult | None
    policy_load_failed = False
    try:
        non_reimbursable_result = _evaluate_non_reimbursable_rule(expenses)
    except FileNotFoundError:
        validation_errors.append(
            "Policy configuration is unavailable; expense policy review cannot be completed."
        )
        non_reimbursable_result = None
        policy_load_failed = True
    except yaml.YAMLError:
        validation_errors.append(
            "Policy configuration is not valid YAML; expense policy review cannot be completed."
        )
        non_reimbursable_result = None
        policy_load_failed = True
    except InvalidOperation:
        validation_errors.append(
            "Policy configuration contains invalid numeric values; expense policy review cannot be completed."
        )
        non_reimbursable_result = None
        policy_load_failed = True

    policy_blocks_export = (
        non_reimbursable_result is not None
        and not non_reimbursable_result.passed
        and non_reimbursable_result.severity == Severity.BLOCKING
    )

    expense_report = ApprovalEngine.from_runtime_config().evaluate_report(
        ExpenseReport(
            report_id=f"EXP-{draft_id.upper()}",
            trip_id=str(answers["trip_id"]),
            traveler_name=str(answers["traveler_name"]),
            cost_center=str(answers.get("cost_center") or "") or None,
            expenses=expenses,
        )
    )
    if policy_load_failed:
        flagged_report = expense_report.model_copy(
            update={"approval_status": ApprovalStatus.FLAGGED}
        )
        return flagged_report, {}

    if policy_blocks_export:
        assert non_reimbursable_result is not None
        validation_errors.append(non_reimbursable_result.message)
        review_warnings.append(
            "Policy block (non_reimbursable): " + non_reimbursable_result.message
        )
        flagged_report = expense_report.model_copy(
            update={"approval_status": ApprovalStatus.FLAGGED}
        )
        return flagged_report, {}

    if (
        non_reimbursable_result is not None
        and not non_reimbursable_result.passed
        and non_reimbursable_result.severity != Severity.BLOCKING
    ):
        review_warnings.append(
            "Policy warning (non_reimbursable): " + non_reimbursable_result.message
        )

    if expense_report.approval_status == ApprovalStatus.FLAGGED:
        review_warnings.append(
            "Policy warning: manager or accounting review is required before reimbursement."
        )
    artifacts = artifact_builder(draft_id=draft_id, expense_report=expense_report)
    return expense_report, artifacts


def build_expense_review_state[StoreT](
    draft_id: str,
    answers: dict[str, object],
    *,
    proposal_store: StoreT | None,
    required_fields: tuple[str, ...],
    linkage_validator: Callable[[StoreT | None, dict[str, object]], Any],
    artifact_builder: Callable[..., dict[str, Any]],
    state_factory: Callable[..., object],
) -> object:
    """Build expense validation, report, and export state without route coupling."""

    missing_fields = [
        field_name for field_name in required_fields if not answers.get(field_name)
    ]
    validation_errors: list[str] = []
    review_warnings: list[str] = []
    receipt_state = "missing"
    receipt_extraction: ReceiptExtractionResult | None = None
    expense_report: ExpenseReport | None = None
    artifacts: dict[str, object] = {}
    linkage_validation = linkage_validator(proposal_store, {})

    ocr_text = answers.get("receipt_ocr_text")
    if isinstance(ocr_text, str) and ocr_text.strip():
        receipt_extraction = ReceiptProcessor.extract_from_text(ocr_text)

    if not missing_fields:
        linkage_validation = linkage_validator(proposal_store, answers)
        validation_errors.extend(linkage_validation.errors)
        try:
            category = ExpenseCategory(str(answers["expense_category"]))
            expense_amount = _parse_decimal_input(answers["expense_amount"])
            expense_date = date.fromisoformat(str(answers["expense_date"]))
            receipt_reference = answers.get("receipt_file_reference")
            receipt: Receipt | None = None
            if receipt_reference:
                if not all(
                    answers.get(name)
                    for name in (
                        "receipt_file_size_bytes",
                        "receipt_total",
                        "receipt_date",
                        "receipt_vendor",
                    )
                ):
                    validation_errors.append(
                        "Receipt uploads require file size, total, date, and vendor details."
                    )
                    receipt_state = "incomplete"
                else:
                    receipt = Receipt.from_manual_entry(
                        total=_parse_decimal_input(answers["receipt_total"]),
                        date=date.fromisoformat(str(answers["receipt_date"])),
                        vendor=str(answers["receipt_vendor"]),
                        file_reference=str(receipt_reference),
                        file_size_bytes=int(str(answers["receipt_file_size_bytes"])),
                        paid_by_third_party=bool(
                            answers.get("receipt_paid_by_third_party")
                        ),
                    )
                    receipt_state = "attached"
                    receipt_warnings, receipt_errors = _receipt_review_warnings(
                        expense_amount=expense_amount,
                        receipt=receipt,
                        receipt_extraction=receipt_extraction,
                        amount_discrepancy_explanation=_amount_discrepancy_explanation(
                            answers
                        ),
                    )
                    review_warnings.extend(receipt_warnings)
                    validation_errors.extend(receipt_errors)
            else:
                review_warnings.append(
                    "Receipt missing: reviewers should hold reimbursement until the traveler uploads support."
                )

            if not linkage_validation.blocks_export:
                expense = ExpenseItem(
                    category=category,
                    description=str(answers["expense_description"]),
                    vendor=str(answers.get("expense_vendor") or "") or None,
                    amount=expense_amount,
                    currency=_expense_currency_from_answers(answers),
                    expense_date=expense_date,
                    receipt_attached=receipt is not None,
                    receipt_url=str(receipt_reference) if receipt_reference else None,
                    receipt_references=[receipt] if receipt is not None else [],
                    third_party_paid_explanation=(
                        str(answers["third_party_paid_explanation"])
                        if answers.get("third_party_paid_explanation")
                        else None
                    ),
                )
                expense_report, artifacts = _build_report_with_non_reimbursable_policy(
                    draft_id=draft_id,
                    expense=expense,
                    answers=answers,
                    validation_errors=validation_errors,
                    review_warnings=review_warnings,
                    artifact_builder=artifact_builder,
                )
        except ValidationError as exc:
            validation_errors.extend(
                f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                for error in exc.errors()
            )
        except FileNotFoundError:
            validation_errors.append(
                "Approval rules configuration is unavailable; expense policy review cannot be completed."
            )
        except yaml.YAMLError:
            validation_errors.append(
                "Approval rules configuration is not valid YAML; expense policy review cannot be completed."
            )
        except ValueError as exc:
            validation_errors.append(str(exc))

    return state_factory(
        draft_id=draft_id,
        answers=answers,
        missing_fields=missing_fields,
        validation_errors=validation_errors,
        receipt_state=receipt_state,
        receipt_extraction=receipt_extraction,
        expense_report=expense_report,
        review_warnings=review_warnings,
        artifacts=artifacts,
    )
