#!/usr/bin/env python3
"""Give the least-privilege database roles passwords and point each service at its own role.

Run as root on the VPS after migration 0006 has created the roles (docs/DEPLOYMENT.md):

    python3 infrastructure/deployment/sanding-db-roles.py           # set up, or rotate both passwords
    docker compose up -d                                             # services reconnect with their roles
    python3 infrastructure/deployment/sanding-db-roles.py --check   # which role each file names

Afterwards:
- /etc/sanding/migrate.env holds the database owner's URL, used only by the migrate service. On the
  first run it is app.env's URL, copied unchanged; later runs keep it as it is.
- /etc/sanding/app.env names sanding_app (console, worker, CLI);
- /etc/sanding/mcp.env names sanding_tools (the robot connector and its tool process).

New passwords exist only in the files: PostgreSQL receives SCRAM verifiers, never the passwords, and
nothing is printed. Both roles change in one transaction. The files are staged first, at mode 0600,
and replaced only after PostgreSQL accepted the change; if that fails, nothing changes. Whatever
state an interrupted run leaves, running the script again sets a fresh pair in both places. Running
services keep their open connections until `docker compose up -d` restarts them.
"""

import base64
import fcntl
import hashlib
import hmac
import os
import secrets
import subprocess
import sys
from urllib.parse import quote, urlsplit, urlunsplit

ETC = os.environ.get("SANDING_ETC_DIR", "/etc/sanding")  # overridden only for a rehearsal
APP_ENV, MCP_ENV, MIGRATE_ENV = (f"{ETC}/{n}.env" for n in ("app", "mcp", "migrate"))
ROLES = {"sanding_app": APP_ENV, "sanding_tools": MCP_ENV}
OWNER = "sanding"
COMPOSE_DIR = os.environ.get("SANDING_APP_DIR", "/opt/sanding/app")


def lines(path):
    with open(path) as f:
        return f.read().splitlines()


def database_url(path):
    found = [line.split("=", 1)[1] for line in lines(path) if line.startswith("DATABASE_URL=")]
    if len(found) != 1:
        sys.exit(f"{path} must set DATABASE_URL exactly once.")
    url = found[0]
    if url[:1] in "'\"" or " #" in url:
        sys.exit(f"Write DATABASE_URL in {path} without quotes or a trailing comment.")
    return url


def with_role(owner_url, user, password):
    """The owner's URL with another user and password; the host part is kept exactly as written."""
    parts = urlsplit(owner_url)
    host = parts.netloc.rpartition("@")[2]
    netloc = f"{quote(user, safe='')}:{quote(password, safe='')}@{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def scram_verifier(password, iterations=4096):
    """What PostgreSQL stores for a SCRAM-SHA-256 password (RFC 5802/7677)."""
    salt = os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    stored = hashlib.sha256(hmac.new(salted, b"Client Key", "sha256").digest()).digest()
    server = hmac.new(salted, b"Server Key", "sha256").digest()

    def b64(raw):
        return base64.b64encode(raw).decode()

    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored)}:{b64(server)}"


def psql(sql):
    return subprocess.run(["docker", "compose", "exec", "-T", "postgres", "psql", "-U", OWNER, "-d", "sanding",
                           "-X", "-v", "ON_ERROR_STOP=1", "-qAt", "-f", "-"],
                          input=sql, text=True, capture_output=True, cwd=COMPOSE_DIR)


def stage(path, url):
    """path.new with DATABASE_URL set (replaced, or added), created 0600 and never through a link."""
    kept = [line for line in lines(path) if not line.startswith("DATABASE_URL=")] if os.path.exists(path) else []
    new = path + ".new"
    try:
        os.unlink(new)  # a leftover from an interrupted run
    except FileNotFoundError:
        pass
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join([*kept, f"DATABASE_URL={url}"]) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return new


def check():
    for path in (MIGRATE_ENV, APP_ENV, MCP_ENV):
        if not os.path.exists(path):
            print(f"{path}: missing")
            continue
        urls = [line.split("=", 1)[1] for line in lines(path) if line.startswith("DATABASE_URL=")]
        print(f"{path}: " + ((urlsplit(urls[0]).username or "?") if urls else "no DATABASE_URL (uses app.env's)"))
    print("This reads the files only. Check the services themselves with /readyz and docker compose ps.")


def main():
    if os.geteuid() != 0:
        sys.exit("Run as root.")
    if "--check" in sys.argv:
        return check()
    with open(f"{ETC}/.sanding-db-roles.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # one run at a time
        present = psql("SELECT count(*) FROM pg_roles WHERE rolname IN ('sanding_app', 'sanding_tools');")
        if present.returncode != 0:
            sys.exit("Could not reach PostgreSQL through docker compose in " + COMPOSE_DIR + ": " + present.stderr[:300])
        if present.stdout.strip() != "2":
            sys.exit("The roles do not exist yet: deploy the release with migration 0006 (docker compose up -d) first.")

        # The owner's URL: migrate.env once it exists, otherwise app.env as it stands before the move.
        owner_url = database_url(MIGRATE_ENV if os.path.exists(MIGRATE_ENV) else APP_ENV)
        if urlsplit(owner_url).username != OWNER:
            sys.exit(f"Expected the {OWNER} owner's URL in {MIGRATE_ENV} or, on the first run, {APP_ENV}.")
        passwords = {role: secrets.token_urlsafe(32) for role in ROLES}

        staged = [(stage(MIGRATE_ENV, owner_url), MIGRATE_ENV)]
        staged += [(stage(path, with_role(owner_url, role, passwords[role])), path) for role, path in ROLES.items()]
        # Both roles in one transaction: either both passwords change or neither does.
        done = psql("BEGIN;\n" + "".join(f"ALTER ROLE {role} LOGIN PASSWORD '{scram_verifier(pw)}';\n"
                                          for role, pw in passwords.items()) + "COMMIT;\n")
        if done.returncode != 0:
            for new, _ in staged:
                os.remove(new)
            sys.exit("PostgreSQL refused the change; no file changed: " + done.stderr[:300]
                     + "\nIf the outcome is unclear, run this script again: it sets a fresh pair in both places.")
        # migrate.env first: once app.env names the application role, migrations need their own URL.
        for new, path in staged:
            os.replace(new, path)
        dirfd = os.open(ETC, os.O_RDONLY)
        os.fsync(dirfd)
        os.close(dirfd)
    print("Roles have new passwords and the environment files name them. Now run: docker compose up -d")
    check()


if __name__ == "__main__":
    main()
