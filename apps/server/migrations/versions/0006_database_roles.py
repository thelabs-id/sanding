"""Least-privilege database roles (SECURITY-REVIEW.md #4b)

Creates sanding_app and sanding_tools without a login and grants them what they need; the
deployment script gives them passwords. Downgrade revokes the grants but keeps the roles, which
are cluster-wide and may still hold connections.

Revision ID: 0006
Revises: 0005
"""

from alembic import op

from sanding.dbroles import GRANTS_V1, REVOKE_V1

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade():
    for statement in GRANTS_V1:
        op.execute(statement)


def downgrade():
    for statement in REVOKE_V1:
        op.execute(statement)
