#!/usr/bin/env bash
# Install the memory deletion ledger from backup copies before post-restore (run as root).
#   sanding-ledger-install.sh IDENTITY_FILE COPY.ledger.age|DIRECTORY
#
# The live ledger is append-only, so every copy is a prefix of it. From a directory (for example
# the downloaded offsite folder) this decrypts every copy whose checksum sidecar matches, checks
# that they are prefixes of one another, and installs the longest, i.e. the most complete.
# Records are checked with the same rules as replay. The ledger is replaced atomically, and a
# marker tells post-restore that it came from a copy, so changes made after the newest copy may
# be missing: post-restore then sends every restored memory back for the owner's review.
set -euo pipefail
identity=${1:?usage: sanding-ledger-install.sh IDENTITY_FILE COPY.ledger.age|DIRECTORY}
source=${2:?usage: sanding-ledger-install.sh IDENTITY_FILE COPY.ledger.age|DIRECTORY}
target=${LEDGER:-/var/lib/sanding/ledger/memory-ledger.jsonl}
umask 077
install -d -o 10001 -g 10001 -m 700 "$(dirname "$target")"
exec python3 - "$identity" "$source" "$target" <<'PY'
import glob, hashlib, json, os, subprocess, sys, tempfile, uuid

identity, source, target = sys.argv[1:4]


def verified(path):
    sidecar = path + ".sha256"
    if not os.path.isfile(sidecar):
        return False
    expected = open(sidecar).read().split()[:1]
    actual = hashlib.sha256(open(path, "rb").read()).hexdigest()
    return expected == [actual]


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
            assert isinstance(entry, dict) and entry.get("op") in ("delete", "edit")
            uuid.UUID(str(entry["id"]))
            if entry["op"] == "edit":
                uuid.UUID(str(entry["revision"]))
        except Exception:
            sys.exit(f"{name}: line {number} is not a valid ledger record; nothing installed")
    return torn


paths = sorted(glob.glob(os.path.join(source, "sanding-*.ledger.age"))) if os.path.isdir(source) else [source]
copies = []
for path in paths:
    if not verified(path):
        print(f"skipping {path}: checksum missing or wrong", file=sys.stderr)
        continue
    result = subprocess.run(["age", "--decrypt", "--identity", identity, path], capture_output=True)
    if result.returncode != 0:
        sys.exit(f"{path}: decryption failed; nothing installed")
    copies.append((len(result.stdout), path, result.stdout))
if not copies:
    sys.exit("no verified ledger copy found; nothing installed")
copies.sort()
size, chosen, plaintext = copies[-1]
for _, path, other in copies:
    if not plaintext.startswith(other):
        sys.exit(f"{path} is not a prefix of {chosen}: the copies disagree; nothing installed")
torn = check(plaintext, chosen)
directory = os.path.dirname(target)
marker = target + ".from-copy"
with open(marker, "w") as handle:  # first, so an installed copy is never mistaken for the live file
    handle.write(f"{os.path.basename(chosen)}\n")
os.chown(marker, 10001, 10001)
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
print(f"installed {os.path.basename(chosen)} ({lines} lines, {torn} torn) from {len(copies)} verified copies")
print("post-restore will send every restored memory back for review, because changes after this copy may be missing")
PY
