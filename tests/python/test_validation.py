"""Tests for trip plan validation rules."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from travel_plan_permission.canonical import load_trip_plan_input
from travel_plan_permission.models import ExpenseCategory, TripPlan
from travel_plan_permission.providers import ProviderRegistry, ProviderType
from travel_plan_permission.validation import (
    AdvanceBookingRule,
    BudgetLimitRule,
    DurationLimitRule,
    PolicyValidator,
    ProviderApprovalRule,
    ValidationResult,
    ValidationSeverity,
    _destination_components,
)


def _build_plan(
    *,
    departure: date,
    return_date: date,
    destination: str = "Chicago, IL",
    estimated_cost: Decimal = Decimal("1000"),
    expense_breakdown: dict[ExpenseCategory, Decimal] | None = None,
) -> TripPlan:
    return TripPlan(
        trip_id="TRIP-100",
        traveler_name="Alex Doe",
        destination=destination,
        departure_date=departure,
        return_date=return_date,
        purpose="Conference",
        estimated_cost=estimated_cost,
        expense_breakdown=expense_breakdown or {},
    )


class TestAdvanceBookingRule:
    """Advance booking rule behavior."""

    def test_blocks_when_notice_too_short(self) -> None:
        rule = AdvanceBookingRule(
            name="advance_domestic",
            code="ADV-DOM",
            min_days_domestic=7,
            min_days_international=14,
            international_destinations=["paris"],
        )
        plan = _build_plan(
            departure=date(2025, 5, 5),
            return_date=date(2025, 5, 10),
            destination="New York, NY",
        )

        results = rule.evaluate(plan, reference_date=date(2025, 5, 1))

        assert results == [
            ValidationResult(
                code="ADV-DOM",
                message="Trips must be booked at least 7 days in advance; only 4 days provided",
                severity=ValidationSeverity.ERROR,
                rule_name="advance_domestic",
                blocking=True,
            )
        ]

    def test_international_notice_uses_international_threshold(self) -> None:
        rule = AdvanceBookingRule(
            name="advance_international",
            code="ADV-INTL",
            min_days_domestic=7,
            min_days_international=14,
            international_destinations=["paris"],
        )
        plan = _build_plan(
            departure=date(2025, 5, 20),
            return_date=date(2025, 5, 26),
            destination="Paris, France",
        )

        results = rule.evaluate(plan, reference_date=date(2025, 5, 10))

        assert results and results[0].message.startswith("Trips must be booked at least 14")

    def test_passes_when_notice_is_sufficient(self) -> None:
        rule = AdvanceBookingRule(
            name="advance_ok",
            code="ADV-OK",
            min_days_domestic=7,
            international_destinations=["london"],
        )
        plan = _build_plan(
            departure=date(2025, 6, 1),
            return_date=date(2025, 6, 5),
            destination="Chicago, IL",
        )

        results = rule.evaluate(plan, reference_date=date(2025, 5, 20))

        assert results == []


@pytest.mark.parametrize(
    "destination",
    [
        "Toronto, Canada",
        "London, United Kingdom",
        "Tokyo, Japan",
        "Paris, France",
        "Berlin, Germany",
        "  Toronto ,  cAnAdA  ",
        "London, United Kingdom 98101",
        "Toronto, Canada 98101-1234",
        "international",
        "overseas",
    ],
)
def test_shipped_advance_booking_rule_treats_foreign_destinations_as_international(
    destination: str,
) -> None:
    validator = PolicyValidator.from_file()
    plan = _build_plan(
        departure=date(2026, 1, 11),
        return_date=date(2026, 1, 15),
        destination=destination,
    )

    results = validator.validate_plan(plan, reference_date=date(2026, 1, 1))

    advance_results = [result for result in results if result.code == "ADV-001"]
    assert len(advance_results) == 1
    assert advance_results[0].is_blocking
    assert "at least 14 days" in advance_results[0].message


@pytest.mark.parametrize(
    ("destination", "expected_components"),
    [
        ("Toronto, ON, Canada 80202", {"toronto", "on", "canada"}),
        ("Tokyo, Japan 10001", {"tokyo", "japan"}),
        ("International Falls, MN 56649", {"international falls", "mn"}),
        ("New Canada, ME 04426", {"new canada", "me"}),
    ],
)
def test_destination_components_strip_trailing_zip_from_segments(
    destination: str, expected_components: set[str]
) -> None:
    assert _destination_components(destination) == expected_components


def test_canonical_foreign_destination_with_zip_triggers_adv_001() -> None:
    validator = PolicyValidator.from_file()
    reference_date = date(2026, 1, 1)
    departure = date(2026, 1, 11)
    return_date = date(2026, 1, 15)

    def validate_canonical(city_state: str, destination_zip: str) -> list[ValidationResult]:
        payload: dict[str, object] = {
            "type": "trip",
            "traveler_name": "Alex Doe",
            "business_purpose": "Conference",
            "destination_zip": destination_zip,
            "city_state": city_state,
            "depart_date": departure.isoformat(),
            "return_date": return_date.isoformat(),
        }
        plan = load_trip_plan_input(payload).plan
        return validator.validate_plan(plan, reference_date=reference_date)

    for city_state, destination_zip in (
        ("Toronto, ON, Canada", "80202"),
        ("Tokyo, Japan", "10001"),
    ):
        results = validate_canonical(city_state, destination_zip)
        advance_results = [result for result in results if result.code == "ADV-001"]
        assert len(advance_results) == 1
        assert advance_results[0].is_blocking
        assert "at least 14 days" in advance_results[0].message

    domestic_results = validate_canonical("International Falls, MN", "56649")
    assert all(result.code != "ADV-001" for result in domestic_results)


@pytest.mark.parametrize(
    "destination",
    ["International Falls, MN", "Chicago, IL", "New Canada, ME", "International Falls, MN 56649"],
)
def test_shipped_advance_booking_rule_does_not_flag_international_falls_mn(
    destination: str,
) -> None:
    validator = PolicyValidator.from_file()
    plan = _build_plan(
        departure=date(2026, 1, 11),
        return_date=date(2026, 1, 15),
        destination=destination,
    )

    results = validator.validate_plan(plan, reference_date=date(2026, 1, 1))

    assert all(result.code != "ADV-001" for result in results)


def test_shipped_validation_config_matches_packaged_copy() -> None:
    root = Path(__file__).resolve().parents[2]
    assert (root / "config/validation.yaml").read_bytes() == (
        root / "src/travel_plan_permission/config/validation.yaml"
    ).read_bytes()


class TestBudgetLimitRule:
    """Budget limit rule behavior."""

    def test_trip_and_category_limits(self) -> None:
        rule = BudgetLimitRule(
            name="budget_rule",
            code="BUD-001",
            trip_limit=Decimal("1500"),
            category_limits={"lodging": Decimal("500"), "meals": Decimal("200")},
        )
        plan = _build_plan(
            departure=date(2025, 4, 1),
            return_date=date(2025, 4, 3),
            estimated_cost=Decimal("1800"),
            expense_breakdown={
                ExpenseCategory.LODGING: Decimal("650"),
                ExpenseCategory.MEALS: Decimal("220"),
            },
        )

        results = rule.evaluate(plan)

        messages = {result.message for result in results}
        assert len(results) == 3
        assert "Estimated cost 1800 exceeds trip limit 1500" in messages
        assert "Planned lodging spend 650 exceeds limit 500" in messages
        assert "Planned meals spend 220 exceeds limit 200" in messages

    def test_passes_when_within_limits(self) -> None:
        rule = BudgetLimitRule(
            name="budget_ok",
            code="BUD-OK",
            trip_limit=Decimal("2000"),
            category_limits={"lodging": Decimal("800")},
        )
        plan = _build_plan(
            departure=date(2025, 4, 10),
            return_date=date(2025, 4, 12),
            estimated_cost=Decimal("1500"),
            expense_breakdown={ExpenseCategory.LODGING: Decimal("600")},
        )

        assert rule.evaluate(plan) == []


class TestDurationLimitRule:
    """Duration limit rule behavior."""

    def test_blocks_when_duration_exceeds_max(self) -> None:
        rule = DurationLimitRule(
            name="duration_limit",
            code="DUR-001",
            max_consecutive_days=5,
        )
        plan = _build_plan(
            departure=date(2025, 3, 1),
            return_date=date(2025, 3, 8),
        )

        results = rule.evaluate(plan)

        assert results == [
            ValidationResult(
                code="DUR-001",
                message="Trip duration 8 days exceeds maximum of 5",
                severity=ValidationSeverity.ERROR,
                rule_name="duration_limit",
                blocking=True,
            )
        ]

    def test_allows_duration_within_limit(self) -> None:
        rule = DurationLimitRule(
            name="duration_limit",
            code="DUR-001",
            max_consecutive_days=10,
        )
        plan = _build_plan(
            departure=date(2025, 3, 1),
            return_date=date(2025, 3, 5),
        )

        assert rule.evaluate(plan) == []


class TestProviderApprovalRule:
    """Provider approval rule behavior."""

    def test_defaults_contract_activity_to_trip_departure(self, tmp_path: Path) -> None:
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
        rule = ProviderApprovalRule(
            name="provider_warning",
            code="PROV-TEST",
            providers_path=str(providers_path),
        )
        plan = _build_plan(
            departure=departure,
            return_date=departure + timedelta(days=4),
            destination="New York, NY",
        )
        plan.selected_providers = {ExpenseCategory.AIRFARE: "Future Air"}

        assert rule.evaluate(plan) == []
        assert rule.evaluate(plan, reference_date=today)

    def test_warns_when_provider_not_approved(self) -> None:
        rule = ProviderApprovalRule(
            name="provider_warning",
            code="PROV-TEST",
            providers_path="config/providers.yaml",
        )
        plan = _build_plan(
            departure=date(2024, 6, 10),
            return_date=date(2024, 6, 15),
            destination="New York, NY",
        )
        plan.selected_providers = {ExpenseCategory.AIRFARE: "Unlisted Air"}

        results = rule.evaluate(plan, reference_date=date(2024, 6, 1))

        assert results == [
            ValidationResult(
                code="PROV-TEST",
                message=(
                    "Provider 'Unlisted Air' is not in the approved airline list for destination "
                    "'New York, NY'."
                ),
                severity=ValidationSeverity.WARNING,
                rule_name="provider_warning",
                blocking=False,
            )
        ]

    def test_skips_when_provider_is_approved_for_destination(self) -> None:
        registry = ProviderRegistry.from_file("config/providers.yaml")
        approved = registry.lookup(
            ProviderType.AIRLINE, "San Francisco, CA", reference_date=date(2024, 6, 1)
        )
        assert approved, "Expected at least one approved airline for San Francisco"

        rule = ProviderApprovalRule(
            name="provider_warning",
            code="PROV-TEST",
            providers_path="config/providers.yaml",
        )
        plan = _build_plan(
            departure=date(2024, 7, 10),
            return_date=date(2024, 7, 12),
            destination="San Francisco, CA",
        )
        plan.selected_providers = {ExpenseCategory.AIRFARE: approved[0].name}

        assert rule.evaluate(plan, reference_date=date(2024, 6, 1)) == []


class TestPolicyValidator:
    """End-to-end validation integration tests."""

    def test_validate_plan_runs_all_rules(self) -> None:
        rules = [
            AdvanceBookingRule(
                name="advance",
                code="ADV",
                min_days_domestic=5,
                min_days_international=14,
                international_destinations=["berlin"],
            ),
            DurationLimitRule(name="duration", code="DUR", max_consecutive_days=10),
        ]
        plan = _build_plan(
            departure=date(2025, 7, 10),
            return_date=date(2025, 7, 25),
            destination="Berlin, Germany",
        )
        validator = PolicyValidator(rules)

        results = validator.validate_plan(plan, reference_date=date(2025, 7, 1))

        codes = {result.code for result in results}
        assert codes == {"ADV", "DUR"}
        assert not validator.can_submit(plan, reference_date=date(2025, 7, 1))

    def test_trip_plan_validate_updates_results(self) -> None:
        rule = DurationLimitRule(name="duration", code="DUR", max_consecutive_days=3)
        validator = PolicyValidator([rule])
        plan = _build_plan(
            departure=date(2025, 8, 1),
            return_date=date(2025, 8, 5),
        )

        results = plan.run_validation(validator=validator)

        assert plan.validation_results == results
        assert results[0].is_blocking is True

    def test_provider_rule_warns_for_unapproved_selection(self) -> None:
        plan = _build_plan(
            departure=date(2024, 6, 20),
            return_date=date(2024, 6, 25),
            destination="New York, NY",
            estimated_cost=Decimal("1200"),
            expense_breakdown={ExpenseCategory.LODGING: Decimal("400")},
        )
        plan.selected_providers = {ExpenseCategory.LODGING: "Unknown Suites"}

        validator = PolicyValidator.from_file()
        results = validator.validate_plan(plan, reference_date=date(2024, 6, 1))

        provider_results = [result for result in results if result.code == "PROV-001"]
        assert len(provider_results) == 1
        assert provider_results[0].severity == ValidationSeverity.WARNING
        assert provider_results[0].blocking is False


@pytest.mark.parametrize("selected_count", [0, 1, 3])
def test_provider_rule_reports_a_stale_registry_once_not_per_provider(
    tmp_path: Path, selected_count: int
) -> None:
    providers_path = tmp_path / "providers.yaml"
    providers_path.write_text(
        """version: expired-sample
updated_at: 2020-01-01
approver: Test
providers:
  - name: Expired Airline
    type: airline
    contract_id: expired-1
    valid_from: 2020-01-01
    valid_to: 2020-12-31
""",
        encoding="utf-8",
    )
    rule = ProviderApprovalRule(
        name="provider_warning", code="PROV-001", providers_path=str(providers_path)
    )
    plan = _build_plan(departure=date(2026, 9, 10), return_date=date(2026, 9, 12))
    selections = [
        (ExpenseCategory.AIRFARE, "Airline"),
        (ExpenseCategory.LODGING, "Hotel"),
        (ExpenseCategory.GROUND_TRANSPORT, "Taxi"),
    ]
    plan.selected_providers = dict(selections[:selected_count])

    results = rule.evaluate(plan, reference_date=date(2026, 9, 7))

    assert results == [
        ValidationResult(
            code="PROV-001",
            message=(
                "Provider registry is stale: version expired-sample, updated_at 2020-01-01; "
                "1 providers checked, 0 active."
            ),
            severity=ValidationSeverity.WARNING,
            rule_name="provider_warning",
            blocking=False,
        )
    ]


def test_duration_rule_is_not_reached_for_inverted_dates() -> None:
    # DUR-001 only checks the upper bound; construction enforces a duration >= 1.
    with pytest.raises(ValidationError, match="2026-02-01.*2026-02-03"):
        _build_plan(departure=date(2026, 2, 3), return_date=date(2026, 2, 1))
