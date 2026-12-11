#!/usr/bin/env bash
# Rebuild the memory deletion ledger before post-restore when the host's live ledger is lost.
#   sanding-ledger-install.sh IDENTITY_FILE DIRECTORY|COPY.ledger.age
#   sanding-ledger-install.sh --none          (every copy is lost)
#
# The live ledger is append-only, so every copy is a prefix of it. From a directory (for example
# the downloaded offsite folder) this decrypts every copy whose checksum sidecar matches, checks
# that they are prefixes of one another, and keeps the longest, i.e. the most complete. If copies
# disagree it stops; pass one explicitly chosen copy instead. Records are checked with the same
# rules as replay.
# It then appends a "gap" record: changes between that copy and the loss are unknown, so any
# database snapshot that has not acknowledged the gap gets all its memories sent back for the
# owner's review (post-restore). The gap travels with the ledger into every later copy.
set -euo pipefail
target=${LEDGER:-/var/lib/sanding/ledger/memory-ledger.jsonl}
if [ "${1:-}" = "--none" ]; then
  identity="" source=""
else
  identity=${1:?usage: sanding-ledger-install.sh IDENTITY_FILE DIRECTORY|COPY.ledger.age | --none}
  source=${2:?usage: sanding-ledger-install.sh IDENTITY_FILE DIRECTORY|COPY.ledger.age | --none}
fi
umask 077
install -d -o 10001 -g 10001 -m 700 "$(dirname "$target")"
exec python3 - "$identity" "$source" "$target" <<'PY'
import datetime, glob, hashlib, json, os, subprocess, sys, tempfile, uuid

identity, source, target = sys.argv[1:4]


def verified(path):
    sidecar = path + ".sha256"
    if not os.path.isfile(sidecar):
        return False
    expected = open(sidecar).read().split()[:1]
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return expected == [digest.hexdigest()]


def check(plaintext, name):
    torn = 0
    for number, line in enumerate(plaintext.decode().splitlines(), 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            torn += 1  # a write that crashed before its database change committed
            continue
        try:  # the same rules as sanding.memory.check_entry
            assert isinstance(entry, dict) and entry.get("op") in ("delete", "edit", "gap")
            uuid.UUID(str(entry["id"]))
            if entry["op"] == "edit":
                uuid.UUID(str(entry["revision"]))
        except Exception:
            sys.exit(f"{name}: line {number} is not a valid ledger record; nothing installed")
    return torn


plaintext, chosen, torn, count = b"", "none", 0, 0
if source:
    paths = sorted(glob.glob(os.path.join(source, "sanding-*.ledger.age"))) if os.path.isdir(source) else [source]
    # Keep only the longest plaintext; remember (length, hash) of every copy for the prefix check.
    seen = []
    for path in paths:
        if not verified(path):
            print(f"skipping {path}: checksum missing or wrong", file=sys.stderr)
            continue
        result = subprocess.run(["age", "--decrypt", "--identity", identity, path], capture_output=True)
        if result.returncode != 0:
            sys.exit(f"{path}: decryption failed; nothing installed")
        seen.append((len(result.stdout), hashlib.sha256(result.stdout).hexdigest(), path))
        if len(result.stdout) >= len(plaintext):
            plaintext, chosen = result.stdout, path
    if not seen:
        sys.exit("no verified ledger copy found; nothing installed (use --none only if every copy is lost)")
    for length, digest, path in seen:
        if hashlib.sha256(plaintext[:length]).hexdigest() != digest:
            sys.exit(f"{path} is not a prefix of {chosen}: the copies disagree; nothing installed. "
                     "Pass one explicitly chosen copy instead of the folder.")
    torn, count = check(plaintext, chosen), len(seen)
gap = {"op": "gap", "id": str(uuid.uuid4()), "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
       "source": os.path.basename(chosen)}
if plaintext and not plaintext.endswith(b"\n"):
    plaintext += b"\n"
plaintext += (json.dumps(gap) + "\n").encode()
directory = os.path.dirname(target)
fd, tmp = tempfile.mkstemp(dir=directory, prefix=".install.")
try:
    with os.fdopen(fd, "wb") as handle:
        handle.write(plaintext)
        handle.flush()
        os.fsync(handle.fileno())
    os.chown(tmp, 10001, 10001)
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
except BaseException:
    os.unlink(tmp)
    raise
dir_fd = os.open(directory, os.O_RDONLY)
os.fsync(dir_fd)
os.close(dir_fd)
lines = plaintext.count(b"\n")
print(f"installed {os.path.basename(chosen)} ({lines} lines incl. the gap record, {torn} torn) from {count} verified copies")
print("post-restore will send every restored memory back for review, because changes after this copy are unknown")
PY
