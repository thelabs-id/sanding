#!/usr/bin/env bash
# Install a memory deletion ledger copy before post-restore, only once it verifies completely.
#   sanding-ledger-install.sh IDENTITY_FILE COPY.ledger.age|DIRECTORY
# Given a directory (for example the downloaded offsite folder), it uses the NEWEST
# sanding-*.ledger.age whose checksum sidecar matches, skipping incomplete pairs.
# Decryption goes to a temporary file; every record is checked with the same rules as replay;
# only then does the copy replace the live ledger (atomic rename).
set -euo pipefail
identity=${1:?usage: sanding-ledger-install.sh IDENTITY_FILE COPY.ledger.age|DIRECTORY}
source=${2:?usage: sanding-ledger-install.sh IDENTITY_FILE COPY.ledger.age|DIRECTORY}
target=${LEDGER:-/var/lib/sanding/ledger/memory-ledger.jsonl}

verified() {  # the sidecar exists and names this file's exact hash
  local file=$1 expected actual
  [ -f "$file.sha256" ] || return 1
  expected=$(cut -d' ' -f1 "$file.sha256")
  actual=$(sha256sum "$file" | cut -d' ' -f1)
  [ -n "$expected" ] && [ "$expected" = "$actual" ]
}

if [ -d "$source" ]; then
  copy=""
  for candidate in $(ls -1 "$source"/sanding-*.ledger.age 2>/dev/null | sort -r); do
    if verified "$candidate"; then copy=$candidate; break; fi
    echo "skipping $candidate: checksum missing or wrong" >&2
  done
  [ -n "$copy" ] || { echo "no verified ledger copy in $source" >&2; exit 1; }
else
  copy=$source
  verified "$copy" || { echo "checksum mismatch for $copy" >&2; exit 1; }
fi
echo "using $copy"
umask 077
install -d -o 10001 -g 10001 -m 700 "$(dirname "$target")"
tmp=$(mktemp "$(dirname "$target")/.install.XXXXXX")
trap 'rm -f "$tmp"' EXIT
age --decrypt --identity "$identity" "$copy" > "$tmp"   # set -e: a failed decrypt stops here
python3 - "$tmp" <<'PY'
import json, sys, uuid
torn = 0
lines = open(sys.argv[1]).read().splitlines()
for number, line in enumerate(lines, 1):
    if not line.strip():
        continue
    try:
        entry = json.loads(line)
    except ValueError:
        torn += 1  # a write that crashed before its database change committed
        continue
    try:  # the same rules as sanding.memory.check_entry
        assert isinstance(entry, dict) and entry.get("op") in ("delete", "edit")
        uuid.UUID(str(entry["id"]))
        if entry["op"] == "edit":
            uuid.UUID(str(entry["revision"]))
    except Exception:
        sys.exit(f"line {number} is not a valid ledger record; not installing this copy")
print(f"{len(lines)} lines, {torn} torn")
PY
chown 10001:10001 "$tmp"; chmod 600 "$tmp"
mv "$tmp" "$target"
trap - EXIT
echo "ledger installed at $target"
