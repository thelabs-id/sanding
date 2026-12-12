#!/usr/bin/env python3
"""Give the least-privilege database roles passwords and point each service at its own role.

Run as root on the VPS after migration 0006 has created the roles (docs/DEPLOYMENT.md):

    python3 infrastructure/deployment/sanding-db-roles.py           # set up, or rotate both passwords
    python3 infrastructure/deployment/sanding-db-roles.py --check   # show which role each file uses
    docker compose up -d                                             # services pick up their roles

Afterwards:
- /etc/sanding/migrate.env holds the bootstrap superuser URL, used only by the migrate service;
- /etc/sanding/app.env holds the sanding_app URL (console, worker, CLI);
- /etc/sanding/mcp.env holds the sanding_tools URL (the robot connector and its tool process).

Passwords are generated here, sent to PostgreSQL over the container's local socket, and written
only to those files. Nothing is printed. If PostgreSQL refuses the change, no file is changed.
"""

import os
import secrets
import shutil
import subprocess
import sys
from urllib.parse import quote, urlsplit, urlunsplit

ETC = os.environ.get("SANDING_ETC_DIR", "/etc/sanding")  # overridden only for a rehearsal
APP_ENV, MCP_ENV, MIGRATE_ENV, PG_ENV = (f"{ETC}/{n}.env" for n in ("app", "mcp", "migrate", "postgres"))
ROLES = {"sanding_app": APP_ENV, "sanding_tools": MCP_ENV}
COMPOSE_DIR = os.environ.get("SANDING_APP_DIR", "/opt/sanding/app")


def lines(path):
    with open(path) as f:
        return f.read().splitlines()


def value(path, key):
    found = [line.split("=", 1)[1] for line in lines(path) if line.startswith(key + "=")]
    if len(found) != 1:
        sys.exit(f"{path} must set {key} exactly once.")
    return found[0]


def with_credentials(url, user, password):
    parts = urlsplit(url)
    netloc = f"{quote(user, safe='')}:{quote(password, safe='')}@{parts.hostname}" + (
        f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def psql(sql):
    return subprocess.run(["docker", "compose", "exec", "-T", "postgres", "psql", "-U", "sanding", "-d", "sanding",
                           "-v", "ON_ERROR_STOP=1", "-qAt"], input=sql, text=True, capture_output=True,
                          cwd=COMPOSE_DIR)


def write_with(path, key, new_value, mode=0o600, like=None):
    """Write path.new with key set (replaced, or added) and the original's owner and mode."""
    existing = lines(path) if os.path.exists(path) else []
    kept = [line for line in existing if not line.startswith(key + "=")]
    with open(path + ".new", "w") as f:
        f.write("\n".join([*kept, f"{key}={new_value}"]) + "\n")
    reference = path if os.path.exists(path) else like
    if reference:
        shutil.copymode(reference, path + ".new")
        st = os.stat(reference)
        os.chown(path + ".new", st.st_uid, st.st_gid)
    else:
        os.chmod(path + ".new", mode)
    return path + ".new"


def check():
    for path in (MIGRATE_ENV, APP_ENV, MCP_ENV):
        if not os.path.exists(path):
            print(f"{path}: missing")
            continue
        urls = [line.split("=", 1)[1] for line in lines(path) if line.startswith("DATABASE_URL=")]
        print(f"{path}: " + (urlsplit(urls[0]).username if urls else "no DATABASE_URL (inherits app.env)"))


def main():
    if os.geteuid() != 0:
        sys.exit("Run as root.")
    if "--check" in sys.argv:
        return check()
    present = psql("SELECT count(*) FROM pg_roles WHERE rolname IN ('sanding_app', 'sanding_tools');")
    if present.returncode != 0 or present.stdout.strip() != "2":
        sys.exit("The roles do not exist yet: deploy the release with migration 0006 (docker compose up -d) first.")

    base = value(APP_ENV, "DATABASE_URL")
    superuser = with_credentials(base, "sanding", value(PG_ENV, "POSTGRES_PASSWORD"))
    passwords = {role: secrets.token_urlsafe(32) for role in ROLES}

    # migrate.env first: once app.env names the application role, migrations need their own URL.
    staged = [(write_with(MIGRATE_ENV, "DATABASE_URL", superuser, like=APP_ENV), MIGRATE_ENV)]
    staged += [(write_with(path, "DATABASE_URL", with_credentials(base, role, passwords[role])), path)
               for role, path in ROLES.items()]
    sql = "".join(f"ALTER ROLE {role} LOGIN PASSWORD '{password}';\n" for role, password in passwords.items())
    done = psql(sql)
    if done.returncode != 0:
        for new, _ in staged:
            os.remove(new)
        message = done.stderr
        for password in passwords.values():
            message = message.replace(password, "<password>")
        sys.exit("PostgreSQL refused the change; no file was changed: " + message[:300])
    for new, path in staged:
        os.replace(new, path)
    print("Roles have passwords and the environment files name them. Now run: docker compose up -d")
    check()


if __name__ == "__main__":
    main()
