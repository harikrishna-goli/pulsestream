"""add tenants table and per-tenant idempotency composite PK

Revision ID: e7a8b9c0d1f2
Revises: d3f1a2b4c5e6
Create Date: 2026-11-30

"""
from alembic import op
import sqlalchemy as sa


revision = 'e7a8b9c0d1f2'
down_revision = 'd3f1a2b4c5e6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'tenants',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.execute(
        "INSERT INTO tenants (id, created_at) "
        "SELECT DISTINCT tenant_id, MIN(created_at) FROM api_keys GROUP BY tenant_id"
    )

    op.add_column('idempotency_records', sa.Column('tenant_id', sa.String(length=64), nullable=True))
    op.execute("UPDATE idempotency_records SET tenant_id = 'legacy' WHERE tenant_id IS NULL")
    op.alter_column('idempotency_records', 'tenant_id', nullable=False)

    op.drop_constraint('idempotency_records_pkey', 'idempotency_records', type_='primary')
    op.create_primary_key('idempotency_records_pkey', 'idempotency_records', ['tenant_id', 'key'])
    op.create_index(op.f('ix_idempotency_records_tenant_id'), 'idempotency_records', ['tenant_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_idempotency_records_tenant_id'), table_name='idempotency_records')
    op.drop_constraint('idempotency_records_pkey', 'idempotency_records', type_='primary')
    op.create_primary_key('idempotency_records_pkey', 'idempotency_records', ['key'])
    op.drop_column('idempotency_records', 'tenant_id')
    op.drop_table('tenants')
