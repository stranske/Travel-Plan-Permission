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