"""Validation rules for trip plan business logic."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from enum import StrEnum
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config_loader import YamlConfigLoaderMixin, load_rules
from .models import ExpenseCategory
from .providers import ProviderRegistry, provider_type_for_category

if TYPE_CHECKING:
    from .models import TripPlan

# US ZIP (5 or 5+4) appended to a comma-separated destination segment after canonical formatting.
_DESTINATION_COMPONENT_ZIP_SUFFIX = re.compile(r"\s+(?P<zip>[0-9]{5}(-[0-9]{4})?)$")


def _destination_components(destination: str) -> set[str]:
    """Return case-folded comma-separated destination parts, with trailing US ZIP stripped."""

    components: set[str] = set()
    for part in destination.split(","):
        normalized = part.strip()
        if not normalized:
            continue
        normalized = _DESTINATION_COMPONENT_ZIP_SUFFIX.sub("", normalized).strip()
        if normalized:
            components.add(normalized.casefold())
    return components


def _package_validation_resource() -> resources.abc.Traversable | None:
    """Return the validation config shipped inside the installed package, if present."""

    try:
        resource = resources.files("travel_plan_permission").joinpath("config", "validation.yaml")
    except ModuleNotFoundError:
        return None
    return resource if resource.is_file() else None


class ValidationSeverity(StrEnum):
    """Severity for validation results."""

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


def is_blocking_violation(severity: str, *, blocking: bool) -> bool:
    """Return whether a violation vetoes proposal submission."""

    return blocking and severity == ValidationSeverity.ERROR


class ValidationResult(BaseModel):
    """Outcome of running a validation rule."""

    code: str = Field(..., description="Stable validation code")
    message: str = Field(..., description="Human-readable explanation")
    severity: ValidationSeverity = Field(..., description="Severity level")
    rule_name: str = Field(..., description="Rule that produced the result")
    blocking: bool = Field(
        default=True,
        description="Whether the rule should prevent submission when violated",
    )

    @property
    def is_blocking(self) -> bool:
        """Return True when the result should block submission."""

        return is_blocking_violation(self.severity, blocking=self.blocking)


class ValidationRule(BaseModel):
    """Base class for validation rules."""

    name: str = Field(..., description="Unique rule name")
    code: str = Field(..., description="Stable validation code")
    severity: ValidationSeverity = Field(
        default=ValidationSeverity.ERROR, description="Severity of a violation"
    )
    blocking: bool = Field(
        default=True,
        description="Whether a violation prevents submission",
    )

    model_config = ConfigDict(extra="forbid")

    def evaluate(
        self, plan: TripPlan, *, reference_date: date | None = None
    ) -> list[ValidationResult]:
        """Evaluate a plan and return any validation results."""

        raise NotImplementedError

    def _result(self, *, message: str) -> ValidationResult:
        return ValidationResult(
            code=self.code,
            message=message,
            severity=self.severity,
            rule_name=self.name,
            blocking=self.blocking,
        )


class AdvanceBookingRule(ValidationRule):
    """Ensure trips are booked with sufficient notice."""

    type: Literal["advance_booking"] = Field(
        default="advance_booking", description="Rule type discriminator"
    )
    min_days_domestic: int | None = Field(
        default=None, ge=0, description="Minimum days notice for domestic trips"
    )
    min_days_international: int | None = Field(
        default=None, ge=0, description="Minimum days notice for international trips"
    )
    international_destinations: list[str] = Field(
        default_factory=list,
        description="Destinations treated as international (case-insensitive comma-separated component match)",
    )

    def _is_international(self, plan: TripPlan) -> bool:
        components = _destination_components(plan.destination)
        return any(
            keyword.strip() and keyword.strip().casefold() in components
            for keyword in self.international_destinations
        )

    def _required_notice(self, plan: TripPlan) -> int | None:
        if self._is_international(plan):
            return self.min_days_international
        return self.min_days_domestic

    def evaluate(
        self, plan: TripPlan, *, reference_date: date | None = None
    ) -> list[ValidationResult]:
        today = reference_date or date.today()
        required_notice = self._required_notice(plan)
        if required_notice is None:
            return []

        notice_days = (plan.departure_date - today).days
        if notice_days < required_notice:
            return [
                self._result(
                    message=(
                        "Trips must be booked at least "
                        f"{required_notice} days in advance; only {notice_days} days provided"
                    )
                )
            ]
        return []


class BudgetLimitRule(ValidationRule):
    """Validate trip cost against configured limits."""

    type: Literal["budget_limit"] = Field(default="budget_limit", description="Rule type")
    trip_limit: Decimal | None = Field(
        default=None, ge=0, description="Maximum allowed estimated trip cost"
    )
    category_limits: dict[ExpenseCategory, Decimal] = Field(
        default_factory=dict, description="Maximum planned spend per category"
    )

    @field_validator("category_limits", mode="before")
    @classmethod
    def _coerce_category_keys(cls, value: object) -> dict[ExpenseCategory, Decimal]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise TypeError("category_limits must be a mapping")
        return {ExpenseCategory(key): Decimal(str(limit)) for key, limit in value.items()}

    def evaluate(
        self,
        plan: TripPlan,
        *,
        reference_date: date | None = None,  # noqa: ARG002
    ) -> list[ValidationResult]:
        results: list[ValidationResult] = []
        if self.trip_limit is not None and plan.estimated_cost > self.trip_limit:
            results.append(
                self._result(
                    message=(
                        f"Estimated cost {plan.estimated_cost} exceeds trip limit {self.trip_limit}"
                    )
                )
            )

        for category, limit in self.category_limits.items():
            planned_amount = plan.expense_breakdown.get(category, Decimal("0"))
            if planned_amount > limit:
                results.append(
                    self._result(
                        message=(
                            f"Planned {category.value} spend {planned_amount} exceeds limit {limit}"
                        )
                    )
                )
        return results


class DurationLimitRule(ValidationRule):
    """Restrict maximum consecutive travel days."""

    type: Literal["duration_limit"] = Field(default="duration_limit", description="Rule type")
    max_consecutive_days: int = Field(
        ..., gt=0, description="Maximum allowed trip duration in days"
    )

    def evaluate(
        self,
        plan: TripPlan,
        *,
        reference_date: date | None = None,  # noqa: ARG002
    ) -> list[ValidationResult]:
        duration = plan.duration_days()
        if duration > self.max_consecutive_days:
            return [
                self._result(
                    message=(
                        f"Trip duration {duration} days exceeds maximum of {self.max_consecutive_days}"
                    )
                )
            ]
        return []


class ProviderApprovalRule(ValidationRule):
    """Warn when travelers select providers outside the approved registry."""

    type: Literal["provider_approval"] = Field(default="provider_approval", description="Rule type")
    providers_path: str | None = Field(
        default=None,
        description="Optional override path to providers.yaml; defaults to package config",
    )
    severity: ValidationSeverity = Field(
        default=ValidationSeverity.WARNING,
        description="Provider selection should emit warnings",
    )
    blocking: bool = Field(
        default=False,
        description="Warnings should not block submission for unapproved providers",
    )

    def evaluate(
        self,
        plan: TripPlan,
        *,
        reference_date: date | None = None,
    ) -> list[ValidationResult]:
        # Provider contracts govern the travel date by default. Explicit dates remain
        # available to callers that need to evaluate a historical or proposed policy state.
        provider_reference_date = reference_date or plan.departure_date
        registry = ProviderRegistry.from_file(self.providers_path)
        try:
            registry.assert_has_active_providers(reference_date=provider_reference_date)
        except ValueError as exc:
            return [self._result(message=str(exc))]
        destination = plan.destination
        results: list[ValidationResult] = []

        for category, provider_name in plan.selected_providers.items():
            provider_type = provider_type_for_category(
                category.value if isinstance(category, ExpenseCategory) else str(category)
            )
            if provider_type is None:
                continue
            if registry.is_approved(
                provider_name,
                provider_type,
                destination,
                reference_date=provider_reference_date,
            ):
                continue
            readable_type = provider_type.value.replace("_", " ")
            results.append(
                self._result(
                    message=(
                        f"Provider '{provider_name}' is not in the approved {readable_type} list for "
                        f"destination '{destination}'."
                    )
                )
            )

        return results


_RULE_TYPES = {
    "advance_booking": AdvanceBookingRule,
    "budget_limit": BudgetLimitRule,
    "duration_limit": DurationLimitRule,
    "provider_approval": ProviderApprovalRule,
}


def _default_policy_path() -> Path | None:
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "config" / "validation.yaml"
        if candidate.exists():
            return candidate
    return None


def _build_rule(raw_rule: dict[str, object]) -> ValidationRule:
    rule_type = raw_rule.get("type")
    if not isinstance(rule_type, str):
        raise ValueError("Each rule must include a string 'type'")
    rule_cls = _RULE_TYPES.get(rule_type)
    if rule_cls is None:
        raise ValueError(f"Unsupported rule type: {rule_type}")
    rule_instance: ValidationRule = rule_cls.model_validate(raw_rule)  # type: ignore[attr-defined]
    return rule_instance


class PolicyValidator(YamlConfigLoaderMixin):
    """Evaluate a trip plan against configured policy rules."""

    def __init__(self, rules: Iterable[ValidationRule]):
        self.rules = list(rules)

    @classmethod
    def from_yaml(cls, content: str) -> PolicyValidator:
        data = cls._load_yaml_mapping(content)
        raw_rules = data.get("rules")
        if not raw_rules:
            raise ValueError("Policy configuration must include a 'rules' list")
        return cls(load_rules(raw_rules, _build_rule))

    @staticmethod
    def _default_config_path() -> Path | None:
        return _default_policy_path()

    @staticmethod
    def _read_default_config_resource() -> str | None:
        resource = _package_validation_resource()
        return resource.read_text(encoding="utf-8") if resource is not None else None

    @staticmethod
    def _missing_config_message() -> str:
        return "No validation.yaml file found"

    @classmethod
    def from_environment(cls, env_var: str = "POLICY_CONFIG") -> PolicyValidator:
        return super().from_environment(env_var)

    def published_budget_rules(self) -> dict[str, object]:
        """The spend limits this validator enforces, in the shape planners read.

        Only what the configuration defines is published. A policy with no budget limit
        publishes nothing, and a planner must then say the cap cannot be checked rather
        than assume one. Policy amounts carry no currency; the planner integration submits
        USD, so the limits are published under USD keys.
        """

        for rule in self.rules:
            if not isinstance(rule, BudgetLimitRule):
                continue
            published: dict[str, object] = {
                "rule_id": rule.code,
                "blocking": is_blocking_violation(rule.severity, blocking=rule.blocking),
            }
            if rule.trip_limit is not None:
                published["max_trip_total_usd"] = float(rule.trip_limit)
            if rule.category_limits:
                published["category_limits_usd"] = {
                    category.value: float(limit) for category, limit in rule.category_limits.items()
                }
            return published
        return {}

    @classmethod
    def from_runtime_config(cls) -> PolicyValidator:
        """Load inline POLICY_CONFIG YAML, or the default validation configuration.

        An explicitly set override replaces the default rules. Empty or invalid
        overrides raise instead of silently evaluating a different policy.
        """

        if "POLICY_CONFIG" in os.environ:
            return cls.from_environment()
        return cls.from_file()

    def validate_plan(
        self, plan: TripPlan, *, reference_date: date | None = None
    ) -> list[ValidationResult]:
        results: list[ValidationResult] = []
        for rule in self.rules:
            results.extend(rule.evaluate(plan, reference_date=reference_date))
        return results

    def can_submit(self, plan: TripPlan, *, reference_date: date | None = None) -> bool:
        return not any(
            result.is_blocking for result in self.validate_plan(plan, reference_date=reference_date)
        )
