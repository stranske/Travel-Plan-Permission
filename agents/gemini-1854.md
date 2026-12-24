<!-- bootstrap for gemini on issue #1854 run:51622960393-1 -->

## Verification (keepalive)

**Named test**

```bash
pytest tests/python/test_http_service.py::test_expense_review_flags_amount_vs_receipt_total_mismatch -m "not slow" -v
```

Result: PASS (after restore).

**Deliberate-break**

Disabled the `_receipt_review_warnings` expense-vs-receipt total comparison in
`src/travel_plan_permission/expense_review.py`, then re-ran the named test.

Result: FAIL — `assert 'class="callout warn" role="alert"' in exceeds_response.text`.

Restored comparison logic; named test PASS again.

## Task reconciliation (keepalive 2026-12-24)

Verified on branch `gemini/issue-1854` (commits through `a6c4264`):

- `_receipt_review_warnings` compares claimed `expense_amount` to `receipt.total` when a receipt is attached; exceeds-without-explanation → validation error, otherwise reviewer warning naming both amounts.
- `portal_expense.html` renders validation errors and reviewer warnings in `callout warn` blocks above receipt state (`portal_base.html` warn styling).

**Tests**

```bash
pytest tests/python/test_http_service.py::test_expense_review_flags_amount_vs_receipt_total_mismatch -m "not slow" -v
pytest tests/python/test_expense_review.py -m "not slow" -v
black --check --line-length 100 --exclude '(\.workflows-lib|node_modules)' .
```

Results: all PASS (HTTP named test + 6 unit tests); Black check PASS.

PR task checkboxes: 6/6 complete (duplicate “Additional PR tasks” reconciled with primary Tasks).