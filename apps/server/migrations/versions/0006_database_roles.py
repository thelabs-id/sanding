"""Least-privilege database roles (SECURITY-REVIEW.md #4b)

Creates sanding_app and sanding_tools without a login, grants them what they need, limits the
robot's rows with row-level security and adds its one memory write, sanding_robot_suggest(). The
deployment script gives the roles passwords. Downgrade removes all of it but keeps the roles, which
are cluster-wide and may still hold connections.

Revision ID: 0006
Revises: 0005
"""

from alembic import op

from sanding import dbroles

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade():
    dbroles.apply(op.get_bind(), dbroles.GRANTS_V1)


def downgrade():
    dbroles.apply(op.get_bind(), dbroles.REVOKE_V1)
