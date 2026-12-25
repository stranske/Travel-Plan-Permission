"""Approved exception requests that release blocking validation rules."""

from __future__ import annotations

from collections.abc import Sequence

from .models import ExceptionStatus, ExceptionType, TripPlan
from .validation import PolicyValidator, ValidationResult

# Approved exceptions of these types release the matching validation.yaml rule type.
_EXCEPTION_WAIVABLE_VALIDATION_RULE_TYPES: dict[ExceptionType, str] = {
    ExceptionType.ADVANCE_BOOKING: "advance_booking",
}


def apply_exception_waivers(
    plan: TripPlan,
    validator: PolicyValidator,
    validation_results: Sequence[ValidationResult],
) -> list[ValidationResult]:
    """Downgrade blocking results whose rule is waived by an approved exception.

    Only approved exceptions waive, and only the rule type mapped to the
    exception type; pending, escalated or rejected exceptions leave the
    violation blocking.  Waived results stay visible as non-blocking issues.
    """

    waived_rule_types = {
        _EXCEPTION_WAIVABLE_VALIDATION_RULE_TYPES[request.type]: request.type
        for request in plan.exception_requests
        if request.status == ExceptionStatus.APPROVED
        and request.type in _EXCEPTION_WAIVABLE_VALIDATION_RULE_TYPES
    }
    if not waived_rule_types:
        return list(validation_results)
    waived_codes = {
        rule.code: waived_rule_types[rule_type]
        for rule in validator.rules
        if (rule_type := getattr(rule, "type", None)) in waived_rule_types
    }
    return [
        (
            result.model_copy(
                update={
                    "blocking": False,
                    "message": (
                        f"{result.message.rstrip('.')}. Waived by approved "
                        f"{waived_codes[result.code].value} exception."
                    ),
                }
            )
            if result.is_blocking and result.code in waived_codes
            else result
        )
        for result in validation_results
    ]
