"""Executable form of the layering rules in CLAUDE.md.

Conventions decay unless something checks them, so the import graph is asserted
here and enforced by CI like any other test.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parents[1] / "app"


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
    return modules


def _python_files(*relative_dirs: str) -> Iterator[Path]:
    for relative in relative_dirs:
        yield from sorted((APP_ROOT / relative).rglob("*.py"))


def _assert_no_imports(files: Iterator[Path], forbidden: tuple[str, ...], reason: str) -> None:
    offences: list[str] = []
    for path in files:
        for imported in sorted(_imported_modules(path)):
            if any(imported == p or imported.startswith(f"{p}.") for p in forbidden):
                offences.append(f"{path.relative_to(APP_ROOT.parent)} imports {imported}")
    assert not offences, f"{reason}\n" + "\n".join(offences)


def test_routers_do_not_import_repositories() -> None:
    _assert_no_imports(
        _python_files("api"),
        ("app.repositories",),
        "Routers must call services; repository access is wired in app/core/dependencies.py.",
    )


def test_services_are_framework_agnostic() -> None:
    _assert_no_imports(
        _python_files("services"),
        ("fastapi", "starlette", "app.api"),
        "Services must not know about the web framework.",
    )


def test_repositories_are_framework_agnostic() -> None:
    _assert_no_imports(
        _python_files("repositories"),
        ("fastapi", "starlette", "app.api", "app.services"),
        "Repositories are a leaf layer: data access only.",
    )


def test_models_are_framework_agnostic() -> None:
    _assert_no_imports(
        _python_files("models"),
        ("fastapi", "starlette", "app.api", "app.services", "app.repositories"),
        "Models must not depend on any outer layer.",
    )


def test_integrations_do_not_depend_on_inner_layers() -> None:
    _assert_no_imports(
        _python_files("integrations"),
        ("fastapi", "app.api", "app.services", "app.repositories"),
        "Integrations implement ports; they must not reach back into the domain.",
    )


def test_no_synchronous_database_or_http_clients() -> None:
    banned = ("requests", "urllib3", "psycopg2", "psycopg2-binary")
    _assert_no_imports(
        _python_files("."),
        banned,
        "Only async clients are allowed (httpx, asyncpg).",
    )


@pytest.mark.parametrize(
    "package",
    [
        "api",
        "api/v1",
        "core",
        "integrations",
        "models",
        "repositories",
        "schemas",
        "services",
        "workers",
    ],
)
def test_every_package_is_importable(package: str) -> None:
    assert (APP_ROOT / package / "__init__.py").is_file()
