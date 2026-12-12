"""Capability registry grants, bound approvals and execution log (CAP-01, CAP-02, CAP-03, UI-02)

Adds workspace-scoped capability_grants (deny by default), single-use action-bound
capability_approvals, and append-only capability_executions, plus least-privilege GRANTS_V2.

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from sanding import dbroles

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'capability_grants',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('owner_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('capability', sa.String(length=64), nullable=False),
        sa.Column('grant_level', sa.String(length=8), server_default='L0', nullable=False),
        sa.Column('enabled', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('approved_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('allowed_providers', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('config', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('max_calls_per_hour', sa.Integer(), server_default='30', nullable=False),
        sa.Column('revision', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("grant_level in ('L0', 'L1', 'L2', 'L3', 'L4', 'L5')", name='grant_level_known'),
        sa.CheckConstraint('max_calls_per_hour between 1 and 1000', name='max_calls_per_hour_range'),
        sa.ForeignKeyConstraint(['owner_id'], ['owners.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('owner_id', 'workspace_id', 'capability', name='uq_capability_grant'),
    )
    op.create_index(op.f('ix_capability_grants_owner_id'), 'capability_grants', ['owner_id'], unique=False)

    op.create_table(
        'capability_approvals',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('owner_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('capability', sa.String(length=64), nullable=False),
        sa.Column('arguments', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('action_hash', sa.String(length=64), nullable=False),
        sa.Column('nonce', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=16), server_default='pending', nullable=False),
        sa.Column('reason', sa.String(length=200), nullable=False),
        sa.Column('requested_by', sa.String(length=32), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('consumed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("status in ('pending', 'approved', 'denied', 'consumed', 'expired')",
                           name='approval_status_known'),
        sa.ForeignKeyConstraint(['owner_id'], ['owners.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('nonce'),
    )
    op.create_index(op.f('ix_capability_approvals_owner_id'), 'capability_approvals', ['owner_id'], unique=False)

    op.create_table(
        'capability_executions',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('owner_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('capability', sa.String(length=64), nullable=False),
        sa.Column('actor', sa.String(length=32), nullable=False),
        sa.Column('grant_level', sa.String(length=8), nullable=False),
        sa.Column('provider', sa.String(length=32), nullable=False),
        sa.Column('outcome', sa.String(length=24), nullable=False),
        sa.Column('reason', sa.String(length=64), nullable=False),
        sa.Column('approval_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('duration_ms', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("outcome in ('pending', 'ok', 'denied', 'rejected', 'approval_required', 'error')",
                           name='execution_outcome_known'),
        sa.ForeignKeyConstraint(['approval_id'], ['capability_approvals.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['owner_id'], ['owners.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_capability_executions_created_at'), 'capability_executions', ['created_at'], unique=False)
    op.create_index(op.f('ix_capability_executions_owner_id'), 'capability_executions', ['owner_id'], unique=False)

    dbroles.apply(op.get_bind(), dbroles.GRANTS_V2)


def downgrade():
    dbroles.apply(op.get_bind(), dbroles.REVOKE_V2)
    op.drop_index(op.f('ix_capability_executions_owner_id'), table_name='capability_executions')
    op.drop_index(op.f('ix_capability_executions_created_at'), table_name='capability_executions')
    op.drop_table('capability_executions')
    op.drop_index(op.f('ix_capability_approvals_owner_id'), table_name='capability_approvals')
    op.drop_table('capability_approvals')
    op.drop_index(op.f('ix_capability_grants_owner_id'), table_name='capability_grants')
    op.drop_table('capability_grants')
