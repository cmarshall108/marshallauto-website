"""Add DealerCenter delivery state, encrypted applicant contact, and application status history.

Existing leads and applications start as not sent, and existing applications
have no saved contact details. Nothing is sent by this migration.
"""

from alembic import op
import sqlalchemy as sa

from migrations.compat import (
    add_column_if_missing, create_index_if_missing, create_table_if_missing,
)


revision = 'w7e8f9a0b1c2'
down_revision = 'v6d7e8f9a0b1'
branch_labels = None
depends_on = None

APPLICATIONS = 'financing_applications'
EVENTS = 'financing_application_events'
STATUS_INDEX = 'ix_financing_applications_dealercenter_status'


def _delivery_columns():
    return [
        sa.Column('dealercenter_state', sa.String(16), nullable=True),
        sa.Column('dealercenter_at', sa.DateTime(), nullable=True),
        sa.Column('dealercenter_error', sa.String(255), nullable=True),
    ]


def _application_columns():
    return _delivery_columns() + [
        sa.Column('encrypted_contact', sa.Text(), nullable=True),
        sa.Column('dealercenter_status', sa.String(20), nullable=False, server_default='not_sent'),
        sa.Column('dealercenter_lender', sa.String(32), nullable=True),
        sa.Column('dealercenter_note', sa.String(500), nullable=True),
        sa.Column('dealercenter_updated_at', sa.DateTime(), nullable=True),
        sa.Column('dealercenter_updated_by', sa.String(128), nullable=True),
    ]


def upgrade():
    for column in _delivery_columns():
        add_column_if_missing('leads', column)
    for column in _application_columns():
        add_column_if_missing(APPLICATIONS, column)
    create_index_if_missing(STATUS_INDEX, APPLICATIONS, ['dealercenter_status'])
    create_table_if_missing(
        EVENTS,
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column(
            'application_id', sa.Integer(),
            sa.ForeignKey(f'{APPLICATIONS}.id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('user.id', ondelete='SET NULL'), nullable=True),
        sa.Column('author_name', sa.String(128), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
    )
    create_index_if_missing(f'ix_{EVENTS}_application_id', EVENTS, ['application_id'])


def downgrade():
    op.drop_table(EVENTS)
    op.drop_index(STATUS_INDEX, table_name=APPLICATIONS)
    # 'never' drops columns in place. Rebuilding the table would lose SQLite's AUTOINCREMENT.
    with op.batch_alter_table(APPLICATIONS, recreate='never') as batch_op:
        for column in reversed(_application_columns()):
            batch_op.drop_column(column.name)
    with op.batch_alter_table('leads', recreate='never') as batch_op:
        for column in reversed(_delivery_columns()):
            batch_op.drop_column(column.name)
