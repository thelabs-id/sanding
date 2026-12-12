"""Expand least-privilege capability grants to include web.search (Jina AI)

Applies GRANTS_V3 to allow sanding_tools and sanding_app to admit, dispatch-lock and
finalize web.search alongside weather.forecast under the same RLS and revision guarantees.

Revision ID: 0008
Revises: 0007
"""

from alembic import op

from sanding import dbroles

revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade():
    dbroles.apply(op.get_bind(), dbroles.GRANTS_V3)


def downgrade():
    dbroles.apply(op.get_bind(), dbroles.REVOKE_V3)
