"""Tests for core models."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from travel_plan_permission.models import (
    ApprovalOutcome,
    ExpenseCategory,
    ExpenseItem,
    ExpenseReport,
    TripPlan,
    TripStatus,
)
from travel_plan_permission.receipts import Receipt


class TestTripPlan:
    """Tests for TripPlan model."""

    def test_create_trip_plan(self) -> None:
        """Test creating a basic trip plan."""
        plan = TripPlan(
            trip_id="TRIP-001",
            traveler_name="John Doe",
            destination="New York, NY",
            departure_date=date(2025, 1, 15),
            return_date=date(2025, 1, 18),
            purpose="Client meeting",
            estimated_cost=Decimal("1500.00"),
        )

        assert plan.trip_id == "TRIP-001"
        assert plan.traveler_name == "John Doe"
        assert plan.status == TripStatus.DRAFT

    def test_trip_duration_days(self) -> None:
        """Test calculating trip duration."""
        plan = TripPlan(
            trip_id="TRIP-002",
            traveler_name="Jane Smith",
            destination="Chicago, IL",
            departure_date=date(2025, 2, 1),
            return_date=date(2025, 2, 3),
            purpose="Conference",
            estimated_cost=Decimal("2000.00"),
        )

        assert plan.duration_days() == 3

    def test_trip_plan_optional_fields(self) -> None:
        """Trip plan accepts optional orchestration fields."""
        plan = TripPlan(
            trip_id="TRIP-002B",
            traveler_name="Jane Smith",
            traveler_role="Engineer",
            department="Platform Engineering",
            destination="Chicago, IL",
            origin_city="Seattle, WA",
            destination_city="Chicago, IL",
            departure_date=date(2025, 2, 1),
            return_date=date(2025, 2, 3),
            purpose="Conference",
            transportation_mode="air",
            expected_costs={"airfare": Decimal("300.00")},
            funding_source="R&D budget",
            estimated_cost=Decimal("2000.00"),
        )

        payload = plan.model_dump()
        assert payload["traveler_role"] == "Engineer"
        assert payload["department"] == "Platform Engineering"
        assert payload["origin_city"] == "Seattle, WA"
        assert payload["destination_city"] == "Chicago, IL"
        assert payload["transportation_mode"] == "air"
        assert payload["expected_costs"]["airfare"] == Decimal("300.00")
        assert payload["funding_source"] == "R&D budget"

    def test_trip_plan_json_roundtrip(self) -> None:
        """Trip plan JSON serialization round-trips optional fields."""
        plan = TripPlan(
            trip_id="TRIP-002C",
            traveler_name="Jamie Lee",
            traveler_role="Engineer",
            department="Platform Engineering",
            destination="Chicago, IL",
            origin_city="Seattle, WA",
            destination_city="Chicago, IL",
            departure_date=date(2025, 2, 1),
            return_date=date(2025, 2, 3),
            purpose="Conference",
            transportation_mode="air",
            expected_costs={"airfare": Decimal("300.00")},
            funding_source="R&D budget",
            estimated_cost=Decimal("2000.00"),
        )

        payload = plan.model_dump_json()
        restored = TripPlan.model_validate_json(payload)

        assert restored.traveler_role == "Engineer"
        assert restored.department == "Platform Engineering"
        assert restored.origin_city == "Seattle, WA"
        assert restored.destination_city == "Chicago, IL"
        assert restored.transportation_mode == "air"
        assert restored.expected_costs["airfare"] == Decimal("300.00")
        assert restored.funding_source == "R&D budget"

    def test_trip_single_day(self) -> None:
        """Test single-day trip duration."""
        plan = TripPlan(
            trip_id="TRIP-003",
            traveler_name="Bob Wilson",
            destination="Boston, MA",
            departure_date=date(2025, 3, 10),
            return_date=date(2025, 3, 10),
            purpose="Day trip meeting",
            estimated_cost=Decimal("500.00"),
        )

        assert plan.duration_days() == 1

    def test_record_approval_history(self) -> None:
        """Trip plan records immutable approval history."""
        plan = TripPlan(
            trip_id="TRIP-004",
            traveler_name="Alice Manager",
            destination="Austin, TX",
            departure_date=date(2025, 4, 1),
            return_date=date(2025, 4, 3),
            purpose="Sales pitch",
            estimated_cost=Decimal("900.00"),
        )

        event = plan.record_approval_decision(
            approver_id="mgr-123",
            level="manager",
            outcome=ApprovalOutcome.APPROVED,
            justification="Budget within limits",
            timestamp=datetime(2025, 3, 1, tzinfo=UTC),
        )

        assert plan.status == TripStatus.APPROVED
        assert event.previous_status == TripStatus.DRAFT
        assert len(plan.approval_history) == 1
        assert plan.approval_history[0].new_status == TripStatus.APPROVED

        with pytest.raises(ValueError):
            plan.record_approval_decision(
                approver_id="board-1",
                level="board",
                outcome=ApprovalOutcome.OVERRIDDEN,
            )

        assert not hasattr(plan.approval_history, "append")


class TestExpenseReport:
    """Tests for ExpenseReport model."""

    def test_create_expense_report(self) -> None:
        """Test creating an expense report."""
        report = ExpenseReport(
            report_id="EXP-001",
            trip_id="TRIP-001",
            traveler_name="John Doe",
        )

        assert report.report_id == "EXP-001"
        assert report.expenses == []
        assert report.total_amount() == Decimal("0")

    def test_expense_report_total(self) -> None:
        """Test calculating total expenses."""
        report = ExpenseReport(
            report_id="EXP-002",
            trip_id="TRIP-001",
            traveler_name="John Doe",
            expenses=[
                ExpenseItem(
                    category=ExpenseCategory.AIRFARE,
                    description="Round trip flight",
                    amount=Decimal("450.00"),
                    expense_date=date(2025, 1, 15),
                ),
                ExpenseItem(
                    category=ExpenseCategory.LODGING,
                    description="Hotel - 3 nights",
                    amount=Decimal("600.00"),
                    expense_date=date(2025, 1, 15),
                ),
                ExpenseItem(
                    category=ExpenseCategory.MEALS,
                    description="Dinner with client",
                    amount=Decimal("85.50"),
                    expense_date=date(2025, 1, 16),
                ),
            ],
        )

        assert report.total_amount() == Decimal("1135.50")

    def test_expenses_by_category(self) -> None:
        """Test grouping expenses by category."""
        report = ExpenseReport(
            report_id="EXP-003",
            trip_id="TRIP-002",
            traveler_name="Jane Smith",
            expenses=[
                ExpenseItem(
                    category=ExpenseCategory.MEALS,
                    description="Breakfast",
                    amount=Decimal("25.00"),
                    expense_date=date(2025, 2, 1),
                ),
                ExpenseItem(
                    category=ExpenseCategory.MEALS,
                    description="Lunch",
                    amount=Decimal("35.00"),
                    expense_date=date(2025, 2, 1),
                ),
                ExpenseItem(
                    category=ExpenseCategory.GROUND_TRANSPORT,
                    description="Taxi to airport",
                    amount=Decimal("50.00"),
                    expense_date=date(2025, 2, 1),
                ),
            ],
        )

        by_category = report.expenses_by_category()

        assert by_category[ExpenseCategory.MEALS] == Decimal("60.00")
        assert by_category[ExpenseCategory.GROUND_TRANSPORT] == Decimal("50.00")
        assert ExpenseCategory.AIRFARE not in by_category

    @pytest.mark.parametrize(
        ("payments", "expected"),
        [
            ([], {}),
            (
                [False, False, False],
                {
                    ExpenseCategory.MEALS: Decimal("60.30"),
                    ExpenseCategory.LODGING: Decimal("100"),
                },
            ),
            (
                [True, True, True],
                {
                    ExpenseCategory.MEALS: Decimal("0"),
                    ExpenseCategory.LODGING: Decimal("0"),
                },
            ),
            (
                [False, True, True],
                {
                    ExpenseCategory.MEALS: Decimal("25.10"),
                    ExpenseCategory.LODGING: Decimal("0"),
                },
            ),
        ],
        ids=["empty", "self-paid", "sponsor-paid", "mixed"],
    )
    def test_reimbursable_category_totals(
        self, payments: list[bool], expected: dict[ExpenseCategory, Decimal]
    ) -> None:
        entries = [
            (ExpenseCategory.MEALS, Decimal("25.10")),
            (ExpenseCategory.MEALS, Decimal("35.20")),
            (ExpenseCategory.LODGING, Decimal("100")),
        ]
        expenses = [
            ExpenseItem(
                category=category,
                description="Travel expense",
                amount=amount,
                expense_date=date(2025, 2, 1),
                receipt_references=[
                    Receipt(
                        total=amount,
                        date=date(2025, 2, 1),
                        vendor="Travel vendor",
                        file_reference=f"receipt-{index}.pdf",
                        file_size_bytes=100,
                        paid_by_third_party=paid,
                    )
                ],
                third_party_paid_explanation="Paid by sponsor" if paid else None,
            )
            for index, ((category, amount), paid) in enumerate(zip(entries, payments, strict=False))
        ]
        report = ExpenseReport(
            report_id="EXP-SPONSOR",
            trip_id="TRIP-SPONSOR",
            traveler_name="Jane Smith",
            expenses=expenses,
        )
        original = report.model_dump()

        assert report.expenses_by_category() == expected
        assert sum(expected.values(), Decimal("0")) == report.total_amount()
        assert report.model_dump() == original


class TestExpenseItem:
    """Tests for ExpenseItem model."""

    def test_expense_item_with_receipt(self) -> None:
        """Test expense item with receipt attached."""
        item = ExpenseItem(
            category=ExpenseCategory.LODGING,
            description="Hotel stay",
            amount=Decimal("200.00"),
            expense_date=date(2025, 1, 15),
            receipt_attached=True,
        )

        assert item.receipt_attached is True

    def test_expense_item_default_no_receipt(self) -> None:
        """Test expense item defaults to no receipt."""
        item = ExpenseItem(
            category=ExpenseCategory.MEALS,
            description="Coffee",
            amount=Decimal("5.00"),
            expense_date=date(2025, 1, 15),
        )

        assert item.receipt_attached is False

    def test_expense_item_defaults_currency_to_usd(self) -> None:
        """Legacy callers omitting currency should retain USD semantics."""

        item = ExpenseItem(
            category=ExpenseCategory.MEALS,
            description="Coffee",
            amount=Decimal("5.00"),
            expense_date=date(2025, 1, 15),
        )

        assert item.currency == "USD"

    def test_expense_item_normalizes_currency_code(self) -> None:
        """Portal input may supply lowercase ISO codes."""

        item = ExpenseItem(
            category=ExpenseCategory.MEALS,
            description="Lunch",
            amount=Decimal("12.00"),
            expense_date=date(2025, 1, 15),
            currency="cad",
        )

        assert item.currency == "CAD"

    def test_expense_item_rejects_invalid_currency_code(self) -> None:
        """Currency must be a three-letter ISO 4217 code."""

        with pytest.raises(ValidationError):
            ExpenseItem(
                category=ExpenseCategory.OTHER,
                description="Invalid",
                amount=Decimal("1.00"),
                expense_date=date(2025, 1, 15),
                currency="US",
            )

    def test_expense_amount_must_be_non_negative(self) -> None:
        """Test that expense amount cannot be negative."""
        with pytest.raises(ValueError):
            ExpenseItem(
                category=ExpenseCategory.OTHER,
                description="Invalid",
                amount=Decimal("-10.00"),
                expense_date=date(2025, 1, 15),
            )

    def test_expense_amount_beyond_the_export_limit_is_rejected(self) -> None:
        """Expense amounts must fit the two-decimal export representation."""
        maximum = Decimal("99999999999999999999999999.99")

        with pytest.raises(ValidationError) as error:
            ExpenseItem(
                category=ExpenseCategory.OTHER,
                description="Beyond export precision",
                amount=Decimal("1E+40"),
                expense_date=date(2025, 1, 15),
            )

        assert str(maximum) in str(error.value)
        accepted = ExpenseItem(
            category=ExpenseCategory.OTHER,
            description="At export limit",
            amount=maximum,
            expense_date=date(2025, 1, 15),
        )
        assert accepted.amount == maximum


@pytest.mark.parametrize("return_date", [date(2026, 2, 1), date(2026, 2, 2)])
def test_trip_plan_rejects_return_before_departure(return_date: date) -> None:
    with pytest.raises(ValidationError) as error:
        TripPlan(
            trip_id="DATE-ORDER",
            traveler_name="Alex",
            destination="Boston, MA",
            departure_date=date(2026, 2, 3),
            return_date=return_date,
            purpose="Meeting",
            estimated_cost=Decimal("100"),
        )
    assert "2026-02-03" in str(error.value)
    assert return_date.isoformat() in str(error.value)


def test_trip_plan_accepts_same_day_return() -> None:
    plan = TripPlan(
        trip_id="SAME-DAY",
        traveler_name="Alex",
        destination="Boston, MA",
        departure_date=date(2026, 2, 3),
        return_date=date(2026, 2, 3),
        purpose="Meeting",
        estimated_cost=Decimal("100"),
    )
    assert plan.duration_days() == 1
