"""Owner administration.

  python -m sanding.cli create-owner USERNAME [--timezone Asia/Jakarta]
  python -m sanding.cli reset-mfa USERNAME
  python -m sanding.cli set-password USERNAME
  python -m sanding.cli unlock USERNAME
  python -m sanding.cli generate-keys

Passwords are read from the terminal (or SANDING_NEW_PASSWORD for automation).
The TOTP secret is printed once; add it to an authenticator app.
"""

import argparse
import getpass
import os
import secrets
import sys

from cryptography.fernet import Fernet
from sqlalchemy import select

from . import security, services
from .db import session_scope
from .models import Owner


def read_password() -> str:
    if os.getenv("SANDING_NEW_PASSWORD"):
        return os.environ["SANDING_NEW_PASSWORD"]
    first = getpass.getpass("New password (min 12 characters): ")
    if getpass.getpass("Repeat password: ") != first:
        sys.exit("Passwords do not match.")
    return first


def show_totp(secret: str, username: str) -> None:
    print("\nAdd this account to your authenticator app (shown once):")
    print(f"  Secret key: {secret}")
    print(f"  URI:        {security.provisioning_uri(secret, username)}\n")


def find(session, username: str) -> Owner:
    owner = session.scalar(select(Owner).where(Owner.username == username))
    if owner is None:
        sys.exit(f"No owner named {username!r}.")
    return owner


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-owner")
    create.add_argument("username")
    create.add_argument("--timezone", default="Asia/Jakarta")
    for name in ("reset-mfa", "set-password", "unlock"):
        sub.add_parser(name).add_argument("username")
    sub.add_parser("generate-keys")
    args = parser.parse_args()

    if args.command == "generate-keys":
        print(f"SANDING_SECRET_KEY={secrets.token_urlsafe(48)}")
        print(f"SANDING_DATA_KEY={Fernet.generate_key().decode()}")
        return

    with session_scope() as session:
        if args.command == "create-owner":
            if session.scalar(select(Owner).where(Owner.username == args.username)):
                sys.exit("That owner already exists.")
            password_hash = security.hash_password(read_password())
            secret = security.new_totp_secret()
            services.create_owner(session, args.username, password_hash, security.encrypt_secret(secret), args.timezone)
            show_totp(secret, args.username)
            print(f"Owner {args.username!r} created with a personal workspace.")
            return
        owner = find(session, args.username)
        if args.command == "reset-mfa":
            secret = security.new_totp_secret()
            owner.totp_secret_enc, owner.totp_last_step = security.encrypt_secret(secret), 0
            services.audit(session, actor="system", action="auth.mfa_reset", owner_id=owner.id)
            show_totp(secret, owner.username)
        elif args.command == "set-password":
            owner.password_hash = security.hash_password(read_password())
            services.audit(session, actor="system", action="auth.password_set", owner_id=owner.id)
            print("Password updated.")
        elif args.command == "unlock":
            security.record_success(owner)
            services.audit(session, actor="system", action="auth.unlock", owner_id=owner.id)
            print("Login lock cleared.")


if __name__ == "__main__":
    main()
