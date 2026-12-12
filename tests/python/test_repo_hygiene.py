"""Repository hygiene guard tests.

This module targets accidental shell redirect filenames identified in prior audits.
Specifically, it guards against zero-byte artifacts created by botched shell
redirections (e.g., `**Source:**` and `=` at the repository root) that break
naive globbing and confuse repository hygiene scans.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_repository_root_has_no_shell_redirect_artifacts() -> None:
    """Assert neither **Source:** nor = exists at the repository root."""
    forbidden_paths = [
        REPO_ROOT / "**Source:**",
        REPO_ROOT / "=",
    ]

    for path in forbidden_paths:
        assert not path.exists(), f"Shell redirect artifact found at repository root: {path}"


def test_llm_slots_has_no_unmarked_gpt_5_4_pin() -> None:
    """Guard stale OpenAI pin text unless explicitly marked model-pin: not-a-pin."""
    slots_path = REPO_ROOT / "config" / "llm_slots.json"
    marker = "model-pin: not-a-pin"
    stale_pin = "gpt-5.4"
    for line_no, line in enumerate(
        slots_path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        if stale_pin in line and marker not in line:
            raise AssertionError(f"{slots_path}:{line_no}: found {stale_pin!r} without {marker!r}")
