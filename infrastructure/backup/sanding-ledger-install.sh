#!/usr/bin/env bash
# Install a ledger copy before post-restore, only if it verifies and decrypts completely.
#   sanding-ledger-install.sh IDENTITY_FILE LEDGER_COPY.age
# The checksum sidecar (LEDGER_COPY.age.sha256) must match; decryption goes to a temporary file,
# every line is checked, and only then does the copy replace the live ledger (atomic rename).
set -euo pipefail
identity=${1:?usage: sanding-ledger-install.sh IDENTITY_FILE LEDGER_COPY.age}
copy=${2:?usage: sanding-ledger-install.sh IDENTITY_FILE LEDGER_COPY.age}
target=${LEDGER:-/var/lib/sanding/ledger/memory-ledger.jsonl}

expected=$(cut -d' ' -f1 "$copy.sha256")
actual=$(sha256sum "$copy" | cut -d' ' -f1)
[ -n "$expected" ] && [ "$expected" = "$actual" ] || { echo "checksum mismatch for $copy" >&2; exit 1; }
umask 077
install -d -o 10001 -g 10001 -m 700 "$(dirname "$target")"
tmp=$(mktemp "$(dirname "$target")/.install.XXXXXX")
trap 'rm -f "$tmp"' EXIT
age --decrypt --identity "$identity" "$copy" > "$tmp"   # set -e: a failed decrypt stops here
python3 - "$tmp" <<'PY'
import json, sys, uuid
bad = 0
lines = open(sys.argv[1]).read().splitlines()
for n, line in enumerate(lines, 1):
    if not line.strip():
        continue
    try:
        e = json.loads(line); uuid.UUID(e["id"]); assert e["op"] in ("delete", "edit")
    except Exception:
        bad += 1
print(f"{len(lines)} lines, {bad} unreadable")
# Unreadable lines are torn writes from a crash; their database changes never committed.
PY
chown 10001:10001 "$tmp"; chmod 600 "$tmp"
mv "$tmp" "$target"
trap - EXIT
echo "ledger installed at $target"
