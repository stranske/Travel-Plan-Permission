"""Unit tests for portal exception decision validation."""

import pytest
from fastapi import HTTPException

from travel_plan_permission.exception_decisions import validated_portal_exception_decision


@pytest.mark.parametrize(
    ("parsed", "expected"),
    [
        ({"decision": ["approve"]}, True),
        ({"decision": ["reject"]}, False),
        ({"decision": [" approve "]}, True),
        ({"decision": [" reject "]}, False),
        ({"decision": ["approve", "approve"]}, True),
        ({"decision": ["approve", " approve "]}, True),
        ({"decision": ["reject", " reject "]}, False),
    ],
)
def test_validated_portal_exception_decision_accepts_single_value(
    parsed: dict[str, list[str]], expected: bool
) -> None:
    assert validated_portal_exception_decision(parsed) is expected


@pytest.mark.parametrize(
    "parsed",
    [
        {},
        {"decision": []},
        {"decision": [""]},
        {"decision": [" "]},
        {"decision": ["aprove"]},
        {"decision": ["approve", "reject"]},
        {"decision": ["reject", "approve"]},
    ],
)
def test_validated_portal_exception_decision_rejects_invalid_input(
    parsed: dict[str, list[str]],
) -> None:
    with pytest.raises(HTTPException) as exc_info:
        validated_portal_exception_decision(parsed)
    assert exc_info.value.status_code == 422
