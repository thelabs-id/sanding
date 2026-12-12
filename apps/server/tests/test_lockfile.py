"""The image and CI install the hashed lock files, not the ranges in pyproject.toml (./lock.sh).

- requirements.lock: the production image (runtime dependencies only);
- requirements-test.lock: the test image and CI tests (runtime + test);
- requirements-dev.lock: CI lint and type checks (runtime + test + dev).

A dependency update must change pyproject.toml and the locks together: these fail when a declared
dependency is missing from its lock or its pinned version falls outside the declared range, when the
locks pin the same package differently, or when a pin has no hash.
"""

import re
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parent.parent
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
LOCKS = {
    "requirements.lock": PROJECT["dependencies"],
    "requirements-test.lock": PROJECT["dependencies"] + PROJECT["optional-dependencies"]["test"],
    "requirements-dev.lock": (PROJECT["dependencies"] + PROJECT["optional-dependencies"]["test"]
                              + PROJECT["optional-dependencies"]["dev"]),
}


def locked(name: str) -> dict[str, str]:
    """{package: version}; every requirement must be an exact pin followed by at least one hash."""
    text = (ROOT / name).read_text().replace("\\\n", " ")
    pins = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.fullmatch(r"([A-Za-z0-9._-]+)==(\S+)((?:\s+--hash=sha256:[0-9a-f]{64})+)", line)
        assert match, f"{name} must pin exact versions with hashes: {line[:80]!r}"
        pins[canonicalize_name(match[1])] = match[2]
    return pins


@pytest.mark.parametrize("name", LOCKS)
def test_lock_satisfies_every_declared_dependency(name):
    pins = locked(name)
    problems = []
    for spec in map(Requirement, LOCKS[name]):
        version = pins.get(canonicalize_name(spec.name))
        if version is None:
            problems.append(f"{spec.name}: not in {name}")
        elif not spec.specifier.contains(version, prereleases=True):
            problems.append(f"{spec.name}: locked {version} is outside {spec.specifier}")
    assert not problems, f"pyproject.toml and {name} disagree:\n" + "\n".join(problems)


def test_the_locks_agree_and_nest():
    runtime, test, dev = (locked(name) for name in LOCKS)
    for smaller, larger in ((runtime, test), (test, dev)):
        assert {k: larger.get(k) for k in smaller} == smaller, "the locks pin a shared package differently"
    assert "pytest" not in runtime, "test packages must stay out of the production image"
