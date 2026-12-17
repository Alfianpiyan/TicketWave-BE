"""add is_manager and agency_id to users

Revision ID: c7d9e2f4a102
Revises: 8b4e2f1a9c01
Create Date: 2026-12-17 20:15:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c7d9e2f4a102'
down_revision = '8b4e2f1a9c01'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                'is_manager',
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
        batch_op.add_column(
            sa.Column('agency_id', sa.Integer(), nullable=True)
        )
        batch_op.create_foreign_key(
            'fk_users_agency_id',
            'agencies',
            ['agency_id'],
            ['id'],
        )


def downgrade():
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_constraint('fk_users_agency_id', type_='foreignkey')
        batch_op.drop_column('agency_id')
        batch_op.drop_column('is_manager')
