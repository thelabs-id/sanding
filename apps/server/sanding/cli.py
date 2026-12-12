"""Owner administration.

  python -m sanding.cli create-owner USERNAME [--timezone Asia/Jakarta]
  python -m sanding.cli reset-mfa USERNAME
  python -m sanding.cli set-password USERNAME
  python -m sanding.cli unlock USERNAME
  python -m sanding.cli generate-keys
  python -m sanding.cli post-restore
  python -m sanding.cli report USERNAME [--days 30]
  python -m sanding.cli record-drill --seconds N [--backup-age-seconds S] [--source local|supplied] [--finished-at T] [--failed]

Passwords are read from the terminal (or SANDING_NEW_PASSWORD for automation).
The TOTP secret is printed once; add it to an authenticator app.
"""

import argparse
import getpass
import os
import secrets
import sys

import qrcode
from cryptography.fernet import Fernet
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from . import capabilities, measures, security, services
from .db import session_scope
from .models import CapabilityApproval, CapabilityGrant, MemorySuggestion, Owner


def read_password() -> str:
    if os.getenv("SANDING_NEW_PASSWORD"):
        return os.environ["SANDING_NEW_PASSWORD"]
    first = getpass.getpass("New password (min 12 characters): ")
    if getpass.getpass("Repeat password: ") != first:
        sys.exit("Passwords do not match.")
    return first


def show_totp(secret: str, username: str) -> None:
    uri = security.provisioning_uri(secret, username)
    print("\nSet up your authenticator app (shown once):")
    print("  Scan this QR code with Google Authenticator, Microsoft Authenticator, 1Password or similar.\n")
    qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(uri)
    qr.print_ascii(invert=True)
    print("\n  Or add it by hand: choose 'Enter a setup key', account name 'Sanding',")
    print("  type 'Time based', and this key:\n")
    print(f"      {secret}\n")
    print("  Then sign in with your password and the 6-digit code the app shows.\n")


def find(session: Session, username: str, lock: bool = False) -> Owner:
    query = select(Owner).where(Owner.username == username)
    owner = session.scalar(query.with_for_update() if lock else query)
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
    restore = sub.add_parser("post-restore", help="run after restoring a backup, before starting api and mcp")
    restore.add_argument("--keep-credentials", action="store_true",
                         help="keep restored passwords and authenticator secrets (only if none changed since the snapshot)")
    report = sub.add_parser("report", help="print the R1 gate measurements (NFR-01 to NFR-04)")
    report.add_argument("username")
    report.add_argument("--days", type=int, default=30, choices=range(1, 401), metavar="1-400")
    drill = sub.add_parser("record-drill", help="record a restore drill result (run by sanding-restore-drill.sh)")
    drill.add_argument("--seconds", type=int, required=True)
    drill.add_argument("--backup-age-seconds", type=int, help="age of the restored backup, from its file name")
    drill.add_argument("--source", choices=("local", "supplied"), default="local",
                       help="local: from the VPS backup folder; supplied: a copy brought in, e.g. from offsite")
    drill.add_argument("--finished-at", type=int, help="Unix time the drill finished (the script always passes it)")
    drill.add_argument("--failed", action="store_true")
    args = parser.parse_args()

    if args.command == "generate-keys":
        print(f"SANDING_SECRET_KEY={secrets.token_urlsafe(48)}")
        print(f"SANDING_DATA_KEY={Fernet.generate_key().decode()}")
        return

    if args.command == "post-restore":
        post_restore(keep_credentials=args.keep_credentials)
        return

    if args.command == "record-drill":
        with session_scope() as session:
            measures.record_drill(session, args.seconds, args.backup_age_seconds, not args.failed, args.source,
                                  args.finished_at)
        print("Restore drill recorded.")
        return

    if args.command == "report":
        with session_scope() as session:
            print(measures.report_text(session, find(session, args.username), days=args.days))
        return

    # Prompt before opening a transaction, so no row lock is held while waiting for the operator.
    new_hash = security.hash_password(read_password()) if args.command in ("create-owner", "set-password") else None
    with session_scope() as session:
        if args.command == "create-owner":
            if session.scalar(select(Owner).where(Owner.username == args.username)):
                sys.exit("That owner already exists.")
            if new_hash is None:  # prompted above for this command
                sys.exit("No password was read.")
            secret = security.new_totp_secret()
            services.create_owner(session, args.username, new_hash, security.encrypt_secret(secret), args.timezone)
            show_totp(secret, args.username)
            print(f"Owner {args.username!r} created with a personal workspace.")
            return
        owner = find(session, args.username, lock=True)
        if args.command == "reset-mfa":
            secret = security.new_totp_secret()
            owner.totp_secret_enc, owner.totp_last_step = security.encrypt_secret(secret), 0
            security.revoke_sessions(owner)
            services.audit(session, actor="system", action="auth.mfa_reset", owner_id=owner.id)
            show_totp(secret, owner.username)
        elif args.command == "set-password":
            if new_hash is None:  # prompted above for this command
                sys.exit("No password was read.")
            owner.password_hash = new_hash
            security.revoke_sessions(owner)
            services.audit(session, actor="system", action="auth.password_set", owner_id=owner.id)
            print("Password updated. Every session was signed out.")
        elif args.command == "unlock":
            security.record_success(owner)
            services.audit(session, actor="system", action="auth.unlock", owner_id=owner.id)
            print("Login lock cleared.")


UNUSABLE_PASSWORD = "!reset-required"  # not an Argon2 hash: verification always fails


def schema_is_current(session: Session) -> bool:
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import text

    head = ScriptDirectory.from_config(Config(os.environ.get("SANDING_ALEMBIC_INI", "/app/alembic.ini"))).get_current_head()
    return bool(session.execute(text("select version_num from alembic_version")).scalar() == head)


def post_restore(keep_credentials: bool = False) -> None:
    """After restoring a backup: nothing revoked, rotated or deleted after the snapshot may come back.

    Reapplies the memory deletion ledger (MEM-02), signs out every session (including cookies
    issued before the snapshot), turns off robot access with its approvals, and - unless the
    operator confirms no credential changed since the snapshot - disables the restored password
    and authenticator secret, so the owner sets new ones with set-password and reset-mfa.
    """
    from . import memory

    ledger = memory.ledger_path()
    if not ledger.exists():
        sys.exit(f"No memory deletion ledger at {ledger}. Install the copies with sanding-ledger-install.sh "
                 "(see docs/DEPLOYMENT.md); if every copy is lost, run it with --none.")
    try:
        entries, skipped = memory.read_ledger(ledger)
    except memory.LedgerCorrupt as error:
        sys.exit(f"The memory deletion ledger is damaged ({error}). Install an intact copy "
                 "(sanding-ledger-install.sh) before running post-restore.")
    with session_scope() as session:
        if not schema_is_current(session):
            sys.exit("The restored database is not at the current schema. Run the migrate service "
                     "(alembic upgrade head) first, then run post-restore again.")
        gaps = memory.unacknowledged_gaps(session, entries)
        reapplied = memory.apply_ledger(session, entries, quarantine_all=bool(gaps))
        for gap in gaps:  # this database now reflects the gap: later snapshots of it replay exactly
            services.audit(session, actor="system", action=memory.GAP_ACKNOWLEDGED, gap_id=gap)
        services.audit(session, actor="system", action="ops.ledger_reapplied", ledger_entries=len(entries),
                       unacknowledged_gaps=len(gaps),
                       ledger_lines_skipped=skipped,
                       **reapplied)
        # Robot suggestions queued before the snapshot were made under an approval that no longer
        # stands (backups leave the queue's rows out anyway).
        session.execute(delete(MemorySuggestion))
        # Turn off capability grants, expire pending/approved actions, and reconcile interrupted reservations.
        session.execute(update(CapabilityGrant).values(enabled=False, grant_level="L0", approved_at=None))
        session.execute(update(CapabilityApproval).where(CapabilityApproval.status.in_(("pending", "approved")))
                        .values(status="expired"))
        capabilities.sweep_stale_executions(session, max_age_seconds=0)
        owners = list(session.scalars(select(Owner).with_for_update()))
        for owner in owners:
            # A random epoch matches no cookie issued before or after the snapshot.
            owner.session_epoch = secrets.randbelow(2**29) + 2**30  # headroom below 2**31
            owner.robot_reminder_access, owner.robot_access_approved_at = False, None
            owner.robot_memory_access, owner.robot_memory_approved_at = False, None
            if not keep_credentials:
                owner.password_hash = UNUSABLE_PASSWORD
                owner.totp_secret_enc = security.encrypt_secret(security.new_totp_secret())  # never shown
                owner.totp_last_step = 0
            services.audit(session, actor="system", action="ops.post_restore", owner_id=owner.id,
                           credentials_reset=not keep_credentials)
    print(f"Memory ledger: {len(entries)} entries ({skipped} torn lines skipped); purged {reapplied['purged']} deleted memories, "
          f"{reapplied['flagged_for_review']} sent back for the owner's review.")
    if gaps:
        print("This snapshot predates a ledger recovery, so changes in the lost interval are unknown: every memory now "
              "waits for the owner's review and none reaches the robot before that.")
    print(f"Signed out every session and turned off robot access for {len(owners)} owner(s).")
    if keep_credentials:
        print("Passwords and authenticator secrets were kept as restored.")
    else:
        print("Restored passwords and authenticator secrets were disabled. For each owner run:\n"
              "  python -m sanding.cli set-password <username>\n  python -m sanding.cli reset-mfa <username>")


if __name__ == "__main__":
    main()
