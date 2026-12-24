<!-- bootstrap for cursor on issue #1847 run:51440599762-1 -->

Explicit portal exception decisions (#1847)
===========================================

- [x] Validate `decision` in `portal_exception_decision` before `decide_portal_exception`.
- [x] Pass validated boolean to `decide_portal_exception` with unchanged notes handling.
- [x] Parameterized invalid-decision regression in `tests/python/test_http_service.py`.
- [x] Assert pending status, unchanged audit trail, and store reopen after each invalid post.
- [x] Finish invalid-decision regression with explicit approve (303, approver id).
- [x] Document invalid-input behavior in `docs/exception-policy.md`.
- [x] Receipt API decision fixtures send explicit `decision` values.

Acceptance verification
-----------------------

```text
python -m pytest -q tests/python/test_http_service.py -k "exception_decision" -m "not slow"
python -m pytest -q tests/python/test_http_service.py::test_exception_decision_is_terminal -m "not slow"
python -m pytest -q tests/python/test_http_service.py::test_exception_approval_enforces_tier -m "not slow"
python -m pytest -q tests/python/test_exception_decisions.py tests/python/test_portal_receipt_api.py -k "exception_decision" -m "not slow"
```

Deliberate break (reverted): replacing `validated_portal_exception_decision(parsed)` with
`parsed.get("decision", ["reject"])[-1].strip() == "approve"` made
`test_exception_decision_rejects_invalid_input` fail with `303` on the missing-decision case
instead of `422`.