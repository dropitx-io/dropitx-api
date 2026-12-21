"""Regression tests: the three dependency lists must say the same.

Finding 3 of the 20 Dec 2026 sandbox run: `asyncpg`, `dnspython`, `qrcode`
and `boto3` were named in `requirements.txt` only, so `uv sync` alone gave
an environment in which `import app.main` failed. These tests keep
`requirements.txt`, `pyproject.toml` and `uv.lock` in agreement.

All three files are read with paths relative to this test file, so the
tests run from any working directory.
"""

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _normalise(requirement: str) -> str:
    """Reduce a PEP 508 requirement line to its bare package name.

    `qrcode[pil]>=8.0` and `pyjwt[crypto]>=2.15.0` both become their name
    in lower case: extras, version specifiers, environment markers and
    whitespace are dropped. A URL requirement (`pkg @ https://...`) loses
    everything from the space before `@`.
    """
    name = requirement.split(";", 1)[0]
    for separator in (" ", "[", "<", ">", "=", "!", "~", "@"):
        name = name.split(separator, 1)[0]
    return name.strip().lower()


def _requirements_names() -> list[str]:
    lines = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    return [
        _normalise(line)
        for line in lines
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _pyproject() -> dict:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _pyproject_names() -> list[str]:
    return [_normalise(dep) for dep in _pyproject()["project"]["dependencies"]]


def _uv_lock() -> dict:
    return tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))


def test_a_requirements_and_pyproject_name_the_same_packages():
    requirements = set(_requirements_names())
    pyproject = set(_pyproject_names())
    missing_in_pyproject = requirements - pyproject
    missing_in_requirements = pyproject - requirements
    assert not missing_in_pyproject, (
        f"in requirements.txt but not in pyproject.toml: {sorted(missing_in_pyproject)}"
    )
    assert not missing_in_requirements, (
        f"in pyproject.toml but not in requirements.txt: {sorted(missing_in_requirements)}"
    )


def test_b_every_project_dependency_is_in_the_lock():
    # Both lists are checked: pyproject's dependencies (the briefed
    # direction) and requirements.txt (the fuller list, whose four extra
    # packages once made `uv sync` give a broken environment).
    locked = {package["name"].lower() for package in _uv_lock().get("package", [])}
    missing = sorted({*_pyproject_names(), *_requirements_names()} - locked)
    assert not missing, f"project dependencies absent from uv.lock: {missing}"


def test_c_lock_names_the_same_requires_python():
    assert _uv_lock()["requires-python"] == _pyproject()["project"]["requires-python"]
