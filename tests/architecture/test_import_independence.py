"""The lower layers can be used without importing the layers above them.

The static rules in ``test_layers.py`` keep imports pointing downward. These
tests check what actually gets loaded, in a fresh interpreter, because the
package ``__init__`` runs whenever any submodule is imported.
"""

import subprocess
import sys

import pytest

import lettia


def loaded_after(statement: str) -> set[str]:
    """The ``lettia`` modules a fresh interpreter has loaded after ``statement``."""
    code = (
        f"{statement}\n"
        "import sys\n"
        "print('\\n'.join(sorted(m for m in sys.modules if m.startswith('lettia'))))"
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    return set(done.stdout.split())


@pytest.mark.parametrize(
    "statement", ["import lettia.core", "from lettia.core import App, Router"]
)
def test_core_loads_without_the_contract_layer(statement: str) -> None:
    modules = loaded_after(statement)

    assert "lettia.core" in modules
    assert not {m for m in modules if m.startswith(("lettia.contract", "lettia.app"))}


def test_middleware_loads_without_the_contract_layer() -> None:
    modules = loaded_after("import lettia.middleware")

    assert "lettia.middleware" in modules
    assert not {m for m in modules if m.startswith(("lettia.contract", "lettia.app"))}


def test_importing_the_top_level_package_loads_nothing_else() -> None:
    assert loaded_after("import lettia") == {"lettia"}


def test_a_public_name_loads_the_layer_it_comes_from_on_first_use() -> None:
    modules = loaded_after("from lettia import App")

    assert {"lettia.app", "lettia.contract"} <= modules


def test_every_public_name_resolves() -> None:
    for name in lettia.__all__:
        assert getattr(lettia, name) is not None, name


def test_public_names_are_listed_by_dir() -> None:
    assert set(lettia.__all__) <= set(dir(lettia))


def test_an_unknown_name_is_an_attribute_error() -> None:
    with pytest.raises(AttributeError, match="no_such_name"):
        lettia.no_such_name  # type: ignore[attr-defined]  # noqa: B018


def third_party_loaded_after(statement: str) -> set[str]:
    """Top-level third-party packages newly loaded in a fresh interpreter."""
    code = (
        "import sys\n"
        "before = set(sys.modules)\n"
        f"{statement}\n"
        "added = set(sys.modules) - before\n"
        "stdlib = sys.stdlib_module_names | set(sys.builtin_module_names)\n"
        "third_party = {\n"
        "    m.split('.')[0]\n"
        "    for m in added\n"
        "    if m.split('.')[0] not in stdlib\n"
        "    and m.split('.')[0] != 'lettia'\n"
        "    and not m.startswith('_')\n"
        "}\n"
        "print('\\n'.join(sorted(third_party)))\n"
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    return set(done.stdout.split())


@pytest.mark.parametrize(
    "statement",
    [
        "import lettia",
        "import lettia.core",
        "import lettia.middleware",
        "import lettia.contract",
        "from lettia import App",
    ],
)
def test_core_and_contract_depend_only_on_msgspec(statement: str) -> None:
    import tomllib
    from pathlib import Path

    pyproject = tomllib.loads(
        (Path(__file__).parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    )
    deps: list[str] = pyproject["project"]["dependencies"]
    assert len(deps) == 1 and deps[0].startswith("msgspec")

    # msgspec itself optionally imports typing_extensions when present in a dev venv.
    msgspec_deps = third_party_loaded_after("import msgspec")
    third_party = third_party_loaded_after(statement)

    assert third_party <= {"msgspec", *msgspec_deps}, (
        f"{statement!r} loaded unexpected third-party packages: {third_party}"
    )
    assert not (third_party & {"httpx", "rodi", "yaml", "starlette"})
