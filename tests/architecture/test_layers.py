"""Lower layers must not know upper layers (design principle 2)."""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).parents[2] / "src" / "lettia"

# layer -> top-level lettia sub-packages it must never import
FORBIDDEN = {
    "core": {"contract", "middleware", "testing", "cli", "extensions"},
    "middleware": {"contract", "testing", "cli", "extensions"},
    "contract": {"middleware", "testing", "cli", "extensions"},
    "cli": {"testing", "middleware", "extensions"},
    "testing": {"cli", "middleware", "extensions"},
    "extensions": {"cli", "testing"},
}


def imported_lettia_modules(path: Path) -> set[str]:
    """Dotted names (``lettia`` and below) a file imports."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names if a.name.split(".")[0] == "lettia")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split(".")[0] == "lettia":
                found.add(node.module)
                found.update(f"{node.module}.{a.name}" for a in node.names)
    return found


def layer_files(layer: str) -> list[Path]:
    return sorted((SRC / layer).rglob("*.py"))


@pytest.mark.parametrize("layer", sorted(FORBIDDEN))
def test_layer_does_not_import_forbidden_layers(layer: str) -> None:
    offenders = {
        f"{path.relative_to(SRC)} -> {name}"
        for path in layer_files(layer)
        for name in imported_lettia_modules(path)
        if len(parts := name.split(".")) > 1 and parts[1] in FORBIDDEN[layer]
    }

    assert offenders == set()


@pytest.mark.parametrize("layer", sorted(FORBIDDEN))
def test_layer_does_not_import_the_public_entry_point(layer: str) -> None:
    # ``from lettia import X`` would pull in every layer above this one.
    offenders = {
        str(path.relative_to(SRC))
        for path in layer_files(layer)
        if "lettia" in imported_lettia_modules(path)
    }

    assert offenders == set()


def test_layer_rules_cover_every_subpackage_that_exists() -> None:
    present = {p.name for p in SRC.iterdir() if p.is_dir() and p.name != "__pycache__"}

    assert present == set(FORBIDDEN)


def test_docs_pages_have_no_internal_dependencies() -> None:
    pages_path = SRC / "extensions" / "docs" / "pages.py"
    imported = imported_lettia_modules(pages_path)
    assert imported == set(), (
        f"pages.py must not import any lettia modules, got {imported}"
    )


def test_top_level_app_does_not_import_forbidden_layers() -> None:
    app_path = SRC / "app.py"
    imported = imported_lettia_modules(app_path)
    forbidden = {"middleware", "testing", "cli"}
    offenders = {
        name
        for name in imported
        if (len(parts := name.split(".")) > 1 and parts[1] in forbidden)
        or name == "lettia"
    }
    assert offenders == set(), (
        f"app.py must not import forbidden modules, got {offenders}"
    )


def _references_get_type_hints(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(
            alias.name == "get_type_hints" for alias in node.names
        ):
            return True
        if isinstance(node, ast.Name) and node.id == "get_type_hints":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "get_type_hints":
            return True
    return False


def test_get_type_hints_is_restricted_to_registration_and_mount_modules() -> None:
    found = {
        path.relative_to(SRC).as_posix()
        for path in sorted(SRC.rglob("*.py"))
        if _references_get_type_hints(path)
    }

    assert found == {
        "contract/annotations.py",
        "extensions/di/container.py",
    }
