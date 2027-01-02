import ast
import re
from itertools import takewhile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from travel_plan_permission.http_service import PlannerProposalStore, create_app

CONTRACT = Path(__file__).resolve().parents[2] / "docs" / "PRODUCT_CONTRACT.md"
HTTP_SERVICE_TESTS = Path(__file__).resolve().parent / "test_http_service.py"


def _leading_whitespace(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def _assert_table_line_not_indented_code_block(line: str) -> None:
    if not line.lstrip().startswith("|"):
        return
    leading = _leading_whitespace(line)
    assert (
        "\t" not in leading and len(leading) < 4
    ), "Core functions table lines must not be indented as a Markdown code block"


def _assert_product_contract(text: str) -> None:
    # A blank line ends the Markdown table, so detached rows must not count.
    table = text.split("## Core functions\n", 1)[1]
    table_lines = list(takewhile(lambda line: bool(line.strip()), table.splitlines()))
    assert len(table_lines) >= 2, "Core functions must have a table header and delimiter"
    for line in table_lines:
        _assert_table_line_not_indented_code_block(line)
    header = [cell.strip() for cell in table_lines[0].strip().strip("|").split("|")]
    delimiter = [cell.strip() for cell in table_lines[1].strip().strip("|").split("|")]
    assert len(header) == len(delimiter) == 5, "Core functions table needs five columns"
    assert header[0] == "id", "Core functions table must start with the id column"
    assert (
        header[-1] == "status (live probe)"
    ), "Core functions status header must use the neutral live probe label"
    assert all(
        re.fullmatch(r":?-+:?", cell) for cell in delimiter
    ), "Core functions table delimiter must contain hyphens and optional colons"
    rows = [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in table_lines
        if line.lstrip().startswith("| PP")
    ]
    assert [cells[0] for cells in rows] == [
        f"PP{number}" for number in range(1, 10)
    ], "Core functions must list PP1 through PP9 exactly once, in order"
    assert all(len(cells) == 5 for cells in rows)
    assert {cells[0]: cells[-1] for cells in rows} == {
        "PP1": "WORKS",
        "PP2": "WORKS",
        "PP3": "WORKS",
        "PP4": "WORKS",
        "PP5": "WORKS",
        "PP6": "WORKS",
        "PP7": "WORKS",
        "PP8": "WORKS",
        "PP9": "WORKS",
    }
    assert "`GET /portal/admin`" in rows[3][2]
    correction = rows[5]
    for route in (
        "POST /portal/draft",
        "GET /portal/draft/{draft_id}/edit",
        "POST /portal/draft/{draft_id}/edit",
        "POST /portal/review/{draft_id}/submit",
    ):
        assert f"`{route}`" in correction[2], f"PP6 must name the correction route: {route}"
    assert "legacy ownerless" in correction[1].casefold()
    assert "immutable receipt" in correction[1].casefold()
    assert (
        'pytest tests/python/test_http_service.py -k "draft_correction or test_manager_review_resubmit_refreshes_trip_plan"'
        in correction[3]
    ), "PP6 must name the focused supported-runtime HTTP regression command"
    assert (
        "`tests/python/test_http_service.py::test_manager_review_resubmit_refreshes_trip_plan`"
        in correction[3]
    ), "PP6 must name the HTTP correction lifecycle test"
    assert (
        "`tests/python/test_portal_receipt_api.py::test_receipt_bound_draft_rejects_in_place_correction_even_after_request_changes`"
        in correction[3]
    ), "PP6 must name the receipt-bound immutability test"
    assert (
        "without direct `portal_drafts_by_id` mutation" in correction[3]
    ), "PP6 must document that lifecycle coverage avoids direct store injection"
    gaps = text.split("## Known gaps at draft time", 1)[1]
    assert "legacy ownerless" in gaps.casefold()
    assert "immutable receipt-bound" in gaps.casefold()
    assert "`GET /api/planner/policy-snapshot`" in rows[7][2]
    expense = rows[8]
    for route in (
        "GET /portal/expenses/new",
        "POST /portal/expenses/review",
        "GET /portal/expenses/{draft_id}/artifacts/expense-csv",
        "GET /portal/expenses/{draft_id}/artifacts/expense-xlsx",
    ):
        assert f"`{route}`" in expense[2], f"PP9 must name the expense route: {route}"
    for outcome in ("CSV", "XLSX"):
        assert outcome in expense[1], f"PP9 must describe the {outcome} artifact outcome"
    assert (
        "approved versus rejected/changes_requested manager-review linkage" in expense[3]
    ), "PP9 must vary approved and unapproved manager-review linkage"
    assert (
        ": approved yields CSV/XLSX artifacts" in expense[3]
    ), "PP9 must describe the approved-linkage outcome"
    assert (
        "unapproved returns 400 without saving an expense draft" in expense[3]
    ), "PP9 must describe the rejected-linkage outcome"
    assert (
        "non-reimbursable keywords return 400 without CSV/XLSX" in expense[3]
    ), "PP9 must describe non-reimbursable export blocking"
    assert (
        "non-reimbursable" in expense[1].casefold()
    ), "PP9 must describe non-reimbursable expense blocking"
    for test_name in (
        "test_expense_portal_generates_exports_and_policy_warning",
        "test_expense_portal_blocks_export_when_linkage_not_approved",
        "test_expense_review_blocks_non_reimbursable_items",
    ):
        assert (
            f"`tests/python/test_http_service.py::{test_name}`" in expense[3]
        ), f"PP9 must name its runtime evidence: {test_name}"


def test_product_contract_lists_pp1_through_pp9_with_current_statuses() -> None:
    _assert_product_contract(CONTRACT.read_text(encoding="utf-8"))


def test_product_contract_rejects_dated_status_header() -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    dated_header = text.replace("| status (live probe) |", "| status 2026-09-20 |", 1)

    with pytest.raises(AssertionError, match="Core functions status header must use the neutral"):
        _assert_product_contract(dated_header)


def test_pp6_lifecycle_test_avoids_direct_portal_draft_store_mutation() -> None:
    """Acceptance: correction lifecycle coverage must exercise HTTP routes, not store injection."""
    module = ast.parse(HTTP_SERVICE_TESTS.read_text(encoding="utf-8"))
    lifecycle = next(
        node
        for node in module.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "test_manager_review_resubmit_refreshes_trip_plan"
    )
    forbidden_assign_targets = [
        node
        for node in ast.walk(lifecycle)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Attribute)
            and target.value.attr == "portal_drafts_by_id"
            for target in node.targets
        )
    ]
    assert not forbidden_assign_targets
    source = HTTP_SERVICE_TESTS.read_text(encoding="utf-8")
    lifecycle_source = ast.get_source_segment(source, lifecycle) or ""
    assert "edit_url" in lifecycle_source
    assert "client.post" in lifecycle_source and "edit_url" in lifecycle_source


@pytest.mark.parametrize("function_id", [f"PP{number}" for number in range(1, 10)])
def test_product_contract_rejects_changed_status(function_id: str) -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if line.startswith(f"| {function_id} |"))
    cells = row.rsplit("|", 2)
    cells[1] = " PARTIAL "
    broken = text.replace(row, "|".join(cells), 1)

    with pytest.raises(AssertionError):
        _assert_product_contract(broken)


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("/portal/admin", id="PP4"),
        pytest.param("/api/planner/policy-snapshot", id="PP8"),
    ],
)
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_product_contract_read_routes_reject_mutating_requests(path: str, method: str) -> None:
    client = TestClient(create_app(PlannerProposalStore()))

    response = client.request(method, path)

    assert response.status_code == 405
    allowed_methods = {verb.strip() for verb in response.headers["Allow"].split(",")}
    assert allowed_methods in ({"GET"}, {"GET", "HEAD"})


@pytest.mark.parametrize(
    "separator",
    [
        pytest.param(None, id="missing"),
        pytest.param("\n", id="blank-line-before-row"),
        pytest.param(" \n", id="space-only-line-before-row"),
        pytest.param("\t\n", id="tab-only-line-before-row"),
    ],
)
@pytest.mark.parametrize("function_id", [f"PP{number}" for number in range(1, 10)])
def test_product_contract_rejects_missing_or_detached_row(
    function_id: str,
    separator: str | None,
) -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    row = next(
        line
        for line in text.splitlines(keepends=True)
        if line.lstrip().startswith(f"| {function_id} |")
    )
    broken = text.replace(row, "" if separator is None else separator + row, 1)

    with pytest.raises(AssertionError, match="Core functions must list PP1 through PP9"):
        _assert_product_contract(broken)


def test_product_contract_rejects_duplicate_expense_row() -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    row = next(line for line in text.splitlines(keepends=True) if line.startswith("| PP9 |"))
    broken = text.replace(row, row + row, 1)

    with pytest.raises(AssertionError, match="Core functions must list PP1 through PP9"):
        _assert_product_contract(broken)


@pytest.mark.parametrize(
    "required_content",
    [
        "GET /portal/expenses/new",
        "POST /portal/expenses/review",
        "GET /portal/expenses/{draft_id}/artifacts/expense-csv",
        "GET /portal/expenses/{draft_id}/artifacts/expense-xlsx",
        "CSV",
        "XLSX",
        "approved versus rejected/changes_requested manager-review linkage",
        "approved yields CSV/XLSX artifacts",
        "unapproved returns 400 without saving an expense draft",
        "tests/python/test_http_service.py::test_expense_portal_generates_exports_and_policy_warning",
        "tests/python/test_http_service.py::test_expense_portal_blocks_export_when_linkage_not_approved",
        "tests/python/test_http_service.py::test_expense_review_blocks_non_reimbursable_items",
        "non-reimbursable keywords return 400 without CSV/XLSX",
    ],
)
def test_product_contract_rejects_missing_expense_content(required_content: str) -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if line.startswith("| PP9 |"))
    broken = text.replace(row, row.replace(required_content, ""), 1)

    with pytest.raises(AssertionError, match="PP9 must"):
        _assert_product_contract(broken)


@pytest.mark.parametrize(
    "delimiter", ["", "| broken |", "| - | - | - | - |", "| - | - | x | - | - |"]
)
def test_product_contract_rejects_invalid_table_delimiter(delimiter: str) -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    original = next(line for line in text.splitlines() if line.startswith("|---"))
    with pytest.raises(AssertionError):
        _assert_product_contract(text.replace(original, delimiter, 1))


def test_product_contract_accepts_short_aligned_table_delimiter() -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    original = next(line for line in text.splitlines() if line.startswith("|---"))
    _assert_product_contract(text.replace(original, "| - | :- | -: | :-: | - |", 1))


@pytest.mark.parametrize("padding", [" ", "  "])
def test_product_contract_accepts_whitespace_around_table_lines(padding: str) -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    padded = "\n".join(
        padding + line + padding if line.startswith("|") else line for line in text.splitlines()
    )
    _assert_product_contract(padded)


@pytest.mark.parametrize("padding", ["\t", "    ", "  \t"])
def test_product_contract_rejects_codeblock_indented_table_lines(padding: str) -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    padded = "\n".join(
        padding + line if line.startswith("|") else line for line in text.splitlines()
    )
    with pytest.raises(AssertionError, match="code block"):
        _assert_product_contract(padded)


def test_product_contract_rejects_inverted_approved_outcome() -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if line.startswith("| PP9 |"))
    inverted = row.replace(
        ": approved yields CSV/XLSX artifacts",
        ": unapproved yields CSV/XLSX artifacts",
        1,
    )
    with pytest.raises(AssertionError, match="PP9 must describe the approved-linkage outcome"):
        _assert_product_contract(text.replace(row, inverted, 1))


def test_product_contract_rejects_not_approved_outcome_phrasing() -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if line.startswith("| PP9 |"))
    broken = row.replace(
        ": approved yields CSV/XLSX artifacts",
        ": not approved yields CSV/XLSX artifacts",
        1,
    )
    with pytest.raises(AssertionError, match="PP9 must describe the approved-linkage outcome"):
        _assert_product_contract(text.replace(row, broken, 1))
