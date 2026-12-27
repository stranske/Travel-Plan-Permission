"""Keep repository-owned CI callers on the owner's tested Python standard."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
RUNTIME_KEYS = {
    "python-version",
    "python-versions",
    "primary-python-version",
    "coverage-python-version",
    "PYTHON_VERSION",
    "COVERAGE_REFERENCE_RUNTIME",
}


def _runtime_pins(node: Any, location: str) -> Iterator[tuple[str, Any]]:
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{location}.{key}"
            if key in RUNTIME_KEYS:
                yield path, value
            yield from _runtime_pins(value, path)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _runtime_pins(value, f"{location}[{index}]")


def _contains_old_runtime(value: Any) -> bool:
    if isinstance(value, list):
        return any(_contains_old_runtime(item) for item in value)
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            pass
        else:
            if decoded != value:
                return _contains_old_runtime(decoded)
    return str(value) == "3.12" or str(value).startswith("3.12.")


def test_ci_coverage_payloads_are_not_tracked_in_git() -> None:
    """Autofix must not commit pytest/coverage outputs; they confuse CI artifact caches."""
    tracked = subprocess.run(
        ["git", "ls-files", "coverage.json", "coverage.xml", "pytest-junit.xml"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=True,
    )
    paths = [line for line in tracked.stdout.splitlines() if line.strip()]
    assert not paths, f"Remove generated CI payloads from git tracking: {paths}"


def test_workflow_python_pins_follow_standard() -> None:
    workflows = {
        path.name: yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in sorted(WORKFLOWS.iterdir())
        if path.is_file() and path.suffix in {".yml", ".yaml"}
    }
    assert workflows, "No workflow YAML was inspected"
    offenders = [
        location
        for filename, workflow in workflows.items()
        for location, value in _runtime_pins(workflow, filename)
        if _contains_old_runtime(value)
    ]
    assert not offenders, f"Python 3.12 runtime pins remain: {offenders}"
    for filename, job in (("ci.yml", "python"), ("pr-00-gate.yml", "python-ci")):
        config = workflows[filename]["jobs"][job]
        assert json.loads(config["with"]["python-versions"]) == ["3.13", "3.14", "3.15"]
        assert config["with"]["primary-python-version"] == "3.14"
        assert not config.get("continue-on-error", False)

    for workflow_name, job_name in (
        ("portal-postgres-integration.yml", "postgres-integration"),
        ("pr-00-gate.yml", "postgres-integration"),
    ):
        integration_steps = workflows[workflow_name]["jobs"][job_name]["steps"]
        runtimes = [
            step["with"]["python-version"]
            for step in integration_steps
            if "python-version" in step.get("with", {})
        ]
        assert runtimes == ["3.15"], (
            f"{workflow_name} {job_name} must run portal acceptance on Python 3.15"
        )


class _UniqueKeyLoader(yaml.SafeLoader):
    """Reject duplicate explicit keys while retaining SafeLoader semantics."""

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._checked_mappings: set[int] = set()

    def _check_mapping_for_duplicate_keys(self, node: yaml.nodes.MappingNode) -> None:
        if id(node) in self._checked_mappings:
            return
        self._checked_mappings.add(id(node))
        seen: set[Any] = set()
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                if isinstance(value_node, yaml.nodes.MappingNode):
                    self._check_mapping_for_duplicate_keys(value_node)
                elif isinstance(value_node, yaml.nodes.SequenceNode):
                    for item in value_node.value:
                        if isinstance(item, yaml.nodes.MappingNode):
                            self._check_mapping_for_duplicate_keys(item)
                continue
            key = self.construct_object(key_node, deep=False)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"duplicate key {key!r}",
                    key_node.start_mark,
                )
            seen.add(key)

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        if isinstance(node, yaml.nodes.MappingNode):
            self._check_mapping_for_duplicate_keys(node)
        return super().construct_mapping(node, deep=deep)


def test_workflow_yaml_has_no_duplicate_keys() -> None:
    for path in sorted(WORKFLOWS.iterdir()):
        if path.is_file() and path.suffix in {".yml", ".yaml"}:
            yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)


def test_duplicate_key_validation_rejects_hidden_runtime_pin() -> None:
    fixture = Path(__file__).parent / "fixtures" / "ci_python_standard" / "duplicate-runtime.yml"
    with pytest.raises(yaml.constructor.ConstructorError, match="duplicate key 'python-version'"):
        yaml.load(fixture.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)


def test_duplicate_key_validation_allows_explicit_merge_overrides() -> None:
    document = "base: &base {python-version: '3.13'}\njob: {<<: *base, python-version: '3.14'}"
    loaded = yaml.load(document, Loader=_UniqueKeyLoader)
    assert loaded["job"]["python-version"] == "3.14"


@pytest.mark.parametrize(
    "operand",
    [
        "&base {python-version: '3.12', python-version: '3.14'}",
        "[&base {python-version: '3.12', python-version: '3.14'}]",
    ],
)
def test_duplicate_key_validation_rejects_merge_operand(operand: str) -> None:
    with pytest.raises(yaml.constructor.ConstructorError, match="duplicate key 'python-version'"):
        yaml.load("job: {<<: " + operand + "}", Loader=_UniqueKeyLoader)


@pytest.mark.parametrize("reuse", ["*override", "[*override]"])
def test_duplicate_key_validation_allows_reused_flattened_anchor(reuse: str) -> None:
    document = (
        "base: &base {python-version: '3.13'}\n"
        "override: &override {<<: *base, python-version: '3.14'}\n"
        "job: {<<: " + reuse + "}\n"
    )
    loaded = yaml.load(document, Loader=_UniqueKeyLoader)
    assert loaded["job"]["python-version"] == "3.14"
