"""Repository hygiene guard tests.

This module targets accidental shell redirect filenames identified in prior audits.
Specifically, it guards against zero-byte artifacts created by botched shell
redirections (e.g., `**Source:**` and `=` at the repository root) that break
naive globbing and confuse repository hygiene scans.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestShellRedirectArtifacts:
    """Tests for shell redirect artifacts at repository root."""

    def test_repository_root_has_no_shell_redirect_artifacts(self) -> None:
        """Assert neither **Source:** nor = exists at the repository root."""
        forbidden_paths = [
            REPO_ROOT / "**Source:**",
            REPO_ROOT / "=",
        ]

        for path in forbidden_paths:
            assert not path.exists(), (
                f"Shell redirect artifact found at repository root: {path}"
            )
