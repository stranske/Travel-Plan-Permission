"""Prevent pytest collection breaks from importing tests/python/conftest."""

from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_FORBIDDEN_SNIPPETS = (
    "from .conftest import",
    "from tests.python.conftest import",
)


def test_test_modules_do_not_import_python_conftest() -> None:
    offenders: list[str] = []
    for path in sorted(_TEST_DIR.glob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        text = path.read_text(encoding="utf-8")
        if any(snippet in text for snippet in _FORBIDDEN_SNIPPETS):
            offenders.append(path.name)
    assert not offenders, (
        "Import portal helpers from portal_postgres_fixtures, not conftest: "
        + ", ".join(offenders)
    )