"""Tests for the approval engine."""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from travel_plan_permission.approval import ApprovalEngine
from travel_plan_permission.models import (
    ApprovalStatus,
    ExpenseCategory,
    ExpenseItem,
    ExpenseReport,
)


def test_load_rules_from_file() -> None:
    """ApprovalEngine should load configuration from YAML file."""

    engine = ApprovalEngine.from_file()

    assert len(engine.rules) >= 1
    assert engine.rules[0].name == "meals_manager_review"


def test_load_rules_from_environment() -> None:
    """Approval rules can be loaded from environment variables."""

    env_rules = """
rules:
  - name: env_default
    threshold: 50
    action: auto_approve
    approver: ops
"""
    os.environ["APPROVAL_RULES"] = env_rules
    engine = ApprovalEngine.from_environment()

    expense = ExpenseItem(
        category=ExpenseCategory.OTHER,
        description="USB cable",
        amount=Decimal("10.00"),
        expense_date=date(2025, 1, 1),
    )

    decision = engine.evaluate_expense(expense)
    assert decision.status == ApprovalStatus.AUTO_APPROVED
    os.environ.pop("APPROVAL_RULES", None)


def test_auto_approve_under_threshold() -> None:
    """Expenses under $100 are auto-approved by default rule."""

    engine = ApprovalEngine.from_file()
    expense = ExpenseItem(
        category=ExpenseCategory.AIRFARE,
        description="Shuttle",
        amount=Decimal("50.00"),
        expense_date=date(2025, 1, 1),
    )

    decision = engine.evaluate_expense(expense)
    assert decision.status == ApprovalStatus.AUTO_APPROVED
    assert decision.rule_name == "default_under_100"


def test_flag_over_5000_requires_manager() -> None:
    """Expenses over $5000 require manager approval and are flagged."""

    engine = ApprovalEngine.from_file()
    expense = ExpenseItem(
        category=ExpenseCategory.LODGING,
        description="Luxury suite",
        amount=Decimal("7500.00"),
        expense_date=date(2025, 1, 1),
    )

    decision = engine.evaluate_expense(expense)
    assert decision.status == ApprovalStatus.FLAGGED
    assert decision.rule_name == "high_amount_flag"
    assert decision.approver == "manager"


def test_category_specific_rule_overrides_default() -> None:
    """Category-specific rules can override default thresholds."""

    engine = ApprovalEngine.from_file()
    expense = ExpenseItem(
        category=ExpenseCategory.MEALS,
        description="Team dinner",
        amount=Decimal("350.00"),
        expense_date=date(2025, 1, 1),
    )

    decision = engine.evaluate_expense(expense)
    assert decision.status == ApprovalStatus.FLAGGED
    assert decision.rule_name == "meals_manager_review"


def test_decisions_logged_with_timestamp_and_rule() -> None:
    """Approval decisions should log timestamp and rule details."""

    engine = ApprovalEngine.from_file()
    report = ExpenseReport(
        report_id="EXP-LOG-001",
        trip_id="TRIP-LOG-001",
        traveler_name="Logger",
        expenses=[
            ExpenseItem(
                category=ExpenseCategory.AIRFARE,
                description="Flight",
                amount=Decimal("80.00"),
                expense_date=date(2025, 1, 1),
            )
        ],
    )

    evaluated = engine.evaluate_report(report)

    assert evaluated.approval_status == ApprovalStatus.AUTO_APPROVED
    assert len(evaluated.approval_decisions) == 1
    decision = evaluated.approval_decisions[0]
    assert decision.rule_name == "default_under_100"
    assert decision.timestamp.tzinfo is not None


def test_approval_rules_runtime_config_honors_environment_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime config uses APPROVAL_RULES override instead of default auto-approve."""

    monkeypatch.setenv(
        "APPROVAL_RULES",
        """
rules:
  - name: override_manager_review
    threshold: 25
    action: require_approval
    approver: manager
""",
    )
    expense = ExpenseItem(
        category=ExpenseCategory.LODGING,
        description="Airport hotel shuttle",
        amount=Decimal("50.00"),
        expense_date=date(2025, 10, 9),
    )

    decision = ApprovalEngine.from_runtime_config().evaluate_expense(expense)

    assert decision.status == ApprovalStatus.FLAGGED
    assert decision.rule_name == "override_manager_review"
    assert decision.approver == "manager"


def test_approval_rules_runtime_config_uses_file_and_package_defaults_when_unset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When APPROVAL_RULES is absent, runtime config keeps file and package defaults."""

    monkeypatch.delenv("APPROVAL_RULES", raising=False)
    rules_path = tmp_path / "approval_rules.yaml"
    rules_path.write_text(
        "rules:\n"
        "  - name: file_manager_review\n"
        "    threshold: 25\n"
        "    action: require_approval\n"
        "    approver: manager\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("travel_plan_permission.approval._default_rules_path", lambda: rules_path)
    expense = ExpenseItem(
        category=ExpenseCategory.LODGING,
        description="Airport hotel shuttle",
        amount=Decimal("50.00"),
        expense_date=date(2025, 10, 9),
    )

    file_decision = ApprovalEngine.from_runtime_config().evaluate_expense(expense)
    assert file_decision.status == ApprovalStatus.FLAGGED
    assert file_decision.rule_name == "file_manager_review"

    monkeypatch.setattr("travel_plan_permission.approval._default_rules_path", lambda: None)
    package_decision = ApprovalEngine.from_runtime_config().evaluate_expense(expense)
    assert package_decision.status == ApprovalStatus.AUTO_APPROVED
    assert package_decision.rule_name == "default_under_100"


@pytest.mark.parametrize(
    "content",
    [
        "",
        "   ",
        "rules: []",
        "rules: 1",
        "- not-a-mapping",
        "rules: [unterminated",
        "rules:\n  - name: bad\n    threshold: -1\n    action: require_approval\n    approver: manager\n",
    ],
)
def test_approval_rules_runtime_config_fails_closed_on_invalid_override(
    monkeypatch: pytest.MonkeyPatch,
    content: str,
) -> None:
    """An explicitly set but empty or invalid APPROVAL_RULES override must fail closed."""

    monkeypatch.setenv("APPROVAL_RULES", content)

    with pytest.raises(ValueError):
        ApprovalEngine.from_runtime_config()
