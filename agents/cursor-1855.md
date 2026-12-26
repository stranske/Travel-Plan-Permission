<!-- bootstrap for cursor on issue #1855 run:51628060558-1 -->

## Deliberate-break evidence (issue #1855)

Bypass: in `build_expense_review_state`, the call to
`_build_report_with_non_reimbursable_policy(...)` was temporarily replaced with the
ApprovalEngine-only path (`ApprovalEngine.from_runtime_config().evaluate_report(...)`
followed by `artifact_builder(...)`), skipping the PolicyEngine `non_reimbursable` rule.

`pytest tests/python/test_http_service.py::test_expense_review_blocks_non_reimbursable_items -q -m 'not slow'`
with the bypass:

```
E   assert 303 == 400
FAILED ...test_expense_review_blocks_non_reimbursable_items[Hotel bar wine and liquor-19.00]
FAILED ...test_expense_review_blocks_non_reimbursable_items[Personal spa massage-45.00]
2 failed
```

Bypass reverted (file restored byte-for-byte); same command: `2 passed`.
