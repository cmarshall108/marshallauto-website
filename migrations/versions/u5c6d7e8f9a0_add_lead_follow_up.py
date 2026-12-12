"""Add lead stage, follow-up date, assignee, and notes.

Existing leads all start as 'new'. A read lead was opened, which does not show
that anyone contacted the customer, so is_read is not used to guess a stage.
"""

from alembic import op
import sqlalchemy as sa

from migrations.compat import (
    add_column_if_missing, create_index_if_missing, create_table_if_missing, has_column,
)


revision = 'u5c6d7e8f9a0'
down_revision = 't4b5c6d7e8f9'
branch_labels = None
depends_on = None

INDEXED = ('stage', 'next_follow_up_at', 'assigned_user_id')


def upgrade():
    add_column_if_missing(
        'leads', sa.Column('stage', sa.String(20), nullable=False, server_default='new'))
    add_column_if_missing('leads', sa.Column('next_follow_up_at', sa.DateTime(), nullable=True))
    if not has_column('leads', 'assigned_user_id'):
        with op.batch_alter_table('leads') as batch_op:
            batch_op.add_column(sa.Column('assigned_user_id', sa.Integer(), nullable=True))
            batch_op.create_foreign_key(
                'fk_leads_assigned_user_id', 'user', ['assigned_user_id'], ['id'])
    for column in INDEXED:
        create_index_if_missing(f'ix_leads_{column}', 'leads', [column])

    create_table_if_missing(
        'lead_notes',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('lead_id', sa.Integer(), sa.ForeignKey('leads.id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('user.id', ondelete='SET NULL'), nullable=True),
        sa.Column('author_name', sa.String(128), nullable=False),
        sa.Column('kind', sa.String(10), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
    )
    create_index_if_missing('ix_lead_notes_lead_id', 'lead_notes', ['lead_id'])


def downgrade():
    op.drop_table('lead_notes')
    for column in INDEXED:
        op.drop_index(f'ix_leads_{column}', table_name='leads')
    with op.batch_alter_table('leads') as batch_op:
        batch_op.drop_constraint('fk_leads_assigned_user_id', type_='foreignkey')
        batch_op.drop_column('assigned_user_id')
        batch_op.drop_column('next_follow_up_at')
        batch_op.drop_column('stage')
