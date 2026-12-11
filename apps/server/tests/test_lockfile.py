"""The image and CI install requirements.lock, not the ranges in pyproject.toml.

A dependency update must change both: this fails when a declared dependency is
missing from the lock or its pinned version falls outside the declared range
(for example a range widened to a new major version while the lock, and so the
image, still runs the old one, or the reverse).
"""

import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parent.parent


def locked():
    pins = {}
    for line in (ROOT / "requirements.lock").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            name, _, version = line.partition("==")
            assert version, f"requirements.lock must pin exact versions: {line!r}"
            pins[canonicalize_name(name)] = version
    return pins


def test_lock_satisfies_every_declared_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    declared = project["dependencies"] + project["optional-dependencies"]["test"]
    pins = locked()
    problems = []
    for spec in map(Requirement, declared):
        version = pins.get(canonicalize_name(spec.name))
        if version is None:
            problems.append(f"{spec.name}: not in requirements.lock")
        elif not spec.specifier.contains(version, prereleases=True):
            problems.append(f"{spec.name}: locked {version} is outside {spec.specifier}")
    assert not problems, "pyproject.toml and requirements.lock disagree:\n" + "\n".join(problems)
