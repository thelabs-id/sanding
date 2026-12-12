#!/bin/sh
# Regenerate requirements.lock (runtime), requirements-test.lock (+ tests) and requirements-dev.lock
# (+ lint and type checking) with hashes,
# from pyproject.toml, for the image's Python and platform. Existing pins are kept unless you ask:
#   ./lock.sh                          keep every pin, refresh hashes and the dependency set
#   ./lock.sh --upgrade-package mcp    move one package (and what it needs) to the newest allowed
# Runs uv in a throwaway container, so it needs Docker and network access to PyPI only. The locks
# target the image: CPython 3.13 on x86-64 Linux, wheels only.
set -eu
cd "$(dirname "$0")"
docker run --rm -v "$PWD:/src" -w /src -e UV_NO_CACHE=1 -e PIP_DISABLE_PIP_VERSION_CHECK=1 python:3.13-slim sh -ec '
  pip install -q --root-user-action=ignore uv==0.9.18 >/dev/null
  set -- --generate-hashes --python-version 3.13 --python-platform x86_64-manylinux_2_28 --custom-compile-command ./lock.sh "$@"
  uv pip compile -q pyproject.toml "$@" -o requirements.lock
  uv pip compile -q pyproject.toml --extra test -c requirements.lock "$@" -o requirements-test.lock
  uv pip compile -q pyproject.toml --extra test --extra dev -c requirements-test.lock "$@" -o requirements-dev.lock
' lock "$@"
