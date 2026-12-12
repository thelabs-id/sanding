"""Least-privilege database roles (SECURITY-REVIEW.md #4b)

Creates sanding_app and sanding_tools without a login, grants them what they need, limits the
robot's rows with row-level security and adds its one memory write, sanding_robot_suggest(), with
the queue it writes to (memory_suggestions), which the worker files. The
deployment script gives the roles passwords. Downgrade removes all of it but keeps the roles, which
are cluster-wide and may still hold connections.

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from sanding import dbroles

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('memory_suggestions',
    sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
    sa.Column('owner_id', postgresql.UUID(as_uuid=True), nullable=False),
    sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
    sa.Column('text', sa.String(length=280), nullable=False),
    sa.Column('consent_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['owner_id'], ['owners.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_memory_suggestions_owner_id'), 'memory_suggestions', ['owner_id'], unique=False)
    dbroles.apply(op.get_bind(), dbroles.GRANTS_V1)


def downgrade():
    dbroles.apply(op.get_bind(), dbroles.REVOKE_V1)
    op.drop_index(op.f('ix_memory_suggestions_owner_id'), table_name='memory_suggestions')
    op.drop_table('memory_suggestions')
