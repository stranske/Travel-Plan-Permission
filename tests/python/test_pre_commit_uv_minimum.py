"""The lock-refresh hook must not run a uv that ignores the release-age limit."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "scripts" / "git-hooks" / "pre-commit"


def _run_hook(tmp_path: Path, uv_version: str) -> tuple[subprocess.CompletedProcess[str], bool]:
    """Run the hook in a scratch repo with a stand-in uv. Returns the result and whether it compiled."""
    repo, bin_dir = tmp_path / "repo", tmp_path / "bin"
    repo.mkdir()
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/bin/bash\n"
        f'if [ "$1" = "--version" ]; then echo "uv {uv_version} (abc 2026-01-01)"; exit 0; fi\n'
        "touch compiled\n"
        "echo fresh > requirements.check\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    (repo / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (repo / "requirements.lock").write_text("old\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "pyproject.toml"], cwd=repo, check=True)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(
        ["bash", str(HOOK)], cwd=repo, env=env, capture_output=True, text=True, check=False
    )
    return result, (repo / "compiled").exists()


@pytest.mark.parametrize("version", ["0.9.24", "0.8.30"])
def test_hook_does_not_lock_with_a_uv_that_ignores_the_age_limit(
    tmp_path: Path, version: str
) -> None:
    result, compiled = _run_hook(tmp_path, version)
    assert result.returncode == 0, result.stderr
    assert not compiled
    assert "older than 0.9.25" in result.stdout
    assert (tmp_path / "repo" / "requirements.lock").read_text(encoding="utf-8") == "old\n"


@pytest.mark.parametrize("version", ["0.9.25", "0.10.3", "1.0.0"])
def test_hook_refreshes_the_lock_with_a_current_uv(tmp_path: Path, version: str) -> None:
    result, compiled = _run_hook(tmp_path, version)
    assert result.returncode == 0, result.stderr
    assert compiled
    assert (tmp_path / "repo" / "requirements.lock").read_text(encoding="utf-8") == "fresh\n"
