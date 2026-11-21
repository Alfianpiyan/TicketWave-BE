"""add event_end_time, fractional booking discount_percent, and revoked_tokens table

Revision ID: 8b4e2f1a9c01
Revises: 0d232f4c007b
Create Date: 2026-11-21 09:36:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '8b4e2f1a9c01'
down_revision = '0d232f4c007b'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('events', schema=None) as batch_op:
        batch_op.add_column(sa.Column('event_end_time', sa.Time(), nullable=True))

    with op.batch_alter_table('bookings', schema=None) as batch_op:
        batch_op.alter_column(
            'discount_percent',
            existing_type=sa.Integer(),
            type_=sa.Numeric(precision=5, scale=2),
            existing_nullable=True,
            nullable=False,
            existing_server_default='0',
            server_default='0.00',
        )

    op.create_table(
        'revoked_tokens',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('jti', sa.String(length=64), nullable=False),
        sa.Column('token_type', sa.String(length=16), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('revoked_at', sa.DateTime(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('jti'),
    )
    with op.batch_alter_table('revoked_tokens', schema=None) as batch_op:
        batch_op.create_index('ix_revoked_tokens_jti', ['jti'], unique=True)


def downgrade():
    with op.batch_alter_table('revoked_tokens', schema=None) as batch_op:
        batch_op.drop_index('ix_revoked_tokens_jti')
    op.drop_table('revoked_tokens')

    with op.batch_alter_table('bookings', schema=None) as batch_op:
        batch_op.alter_column(
            'discount_percent',
            existing_type=sa.Numeric(precision=5, scale=2),
            type_=sa.Integer(),
            existing_nullable=False,
            nullable=True,
            existing_server_default='0.00',
            server_default='0',
        )

    with op.batch_alter_table('events', schema=None) as batch_op:
        batch_op.drop_column('event_end_time')
