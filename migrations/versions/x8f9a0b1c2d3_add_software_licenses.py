"""Add customers, licenses, orders and releases of the diagnostic software."""

from alembic import op
import sqlalchemy as sa

from migrations.compat import create_index_if_missing, create_table_if_missing


revision = 'x8f9a0b1c2d3'
down_revision = 'w7e8f9a0b1c2'
branch_labels = None
depends_on = None


def _link(column, table, **more):
    return sa.Column(column, sa.Integer(), sa.ForeignKey(f'{table}.id', ondelete='CASCADE'), nullable=False, **more)


def upgrade():
    create_table_if_missing(
        'software_customers',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('email', sa.String(254), nullable=False),
        sa.Column('name', sa.String(128), nullable=False),
        sa.Column('password_hash', sa.String(256), nullable=False),
        sa.Column('auth_version', sa.String(32), nullable=False),
        sa.Column('email_verified_at', sa.DateTime(), nullable=True),
        sa.Column('failed_login_attempts', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('locked_until', sa.DateTime(), nullable=True),
        sa.Column('last_login_at', sa.DateTime(), nullable=True),
        sa.Column('stripe_customer_id', sa.String(64), nullable=True, unique=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
    )
    create_index_if_missing('ix_software_customers_email', 'software_customers', ['email'], unique=True)

    create_table_if_missing(
        'software_licenses',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('public_id', sa.String(32), nullable=False, unique=True),
        sa.Column('key', sa.String(40), nullable=False),
        _link('customer_id', 'software_customers', unique=True),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('paid_until', sa.DateTime(), nullable=False),
        sa.Column('vin_slots', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('stripe_subscription_id', sa.String(64), nullable=True, unique=True),
        sa.Column('renews', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('grace_until', sa.DateTime(), nullable=True),
        sa.Column('renewal_notice_for', sa.DateTime(), nullable=True),
        sa.Column('expiry_notice_for', sa.DateTime(), nullable=True),
        sa.Column('note', sa.String(255), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
    )
    create_index_if_missing('ix_software_licenses_key', 'software_licenses', ['key'], unique=True)

    create_table_if_missing(
        'software_license_vins',
        sa.Column('id', sa.Integer(), primary_key=True),
        _link('license_id', 'software_licenses'),
        sa.Column('vin', sa.String(17), nullable=False),
        sa.Column('typed', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('added_at', sa.DateTime(), nullable=False),
        sa.UniqueConstraint('license_id', 'vin', name='uq_software_license_vin'),
    )
    create_index_if_missing('ix_software_license_vins_license_id', 'software_license_vins', ['license_id'])

    create_table_if_missing(
        'software_devices',
        sa.Column('id', sa.Integer(), primary_key=True),
        _link('license_id', 'software_licenses'),
        sa.Column('device_id', sa.String(64), nullable=False),
        sa.Column('name', sa.String(128), nullable=False, server_default=''),
        sa.Column('platform', sa.String(32), nullable=False, server_default=''),
        sa.Column('app_version', sa.String(32), nullable=False, server_default=''),
        sa.Column('first_seen_at', sa.DateTime(), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(), nullable=False),
        sa.Column('released_at', sa.DateTime(), nullable=True),
        sa.UniqueConstraint('license_id', 'device_id', name='uq_software_device'),
    )
    create_index_if_missing('ix_software_devices_license_id', 'software_devices', ['license_id'])

    create_table_if_missing(
        'software_orders',
        sa.Column('id', sa.Integer(), primary_key=True),
        _link('customer_id', 'software_customers'),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('quantity', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('amount_cents', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('stripe_session_id', sa.String(128), nullable=True, unique=True),
        sa.Column('stripe_invoice_id', sa.String(64), nullable=True, unique=True),
        sa.Column('stripe_payment_intent', sa.String(64), nullable=True),
        sa.Column('receipt_url', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('paid_at', sa.DateTime(), nullable=True),
    )
    for column in ('customer_id', 'status', 'stripe_payment_intent'):
        create_index_if_missing(f'ix_software_orders_{column}', 'software_orders', [column])

    create_table_if_missing(
        'software_releases',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('version', sa.String(32), nullable=False),
        sa.Column('platform', sa.String(32), nullable=False),
        sa.Column('filename', sa.String(128), nullable=False),
        sa.Column('size', sa.BigInteger(), nullable=False),
        sa.Column('sha256', sa.String(64), nullable=False),
        sa.Column('manifest', sa.Text(), nullable=False),
        sa.Column('signature', sa.String(128), nullable=False),
        sa.Column('notes', sa.Text(), nullable=False, server_default=''),
        sa.Column('withdrawn', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('downloads', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.UniqueConstraint('version', 'platform', name='uq_software_release'),
    )
    create_index_if_missing('ix_software_releases_platform', 'software_releases', ['platform'])


def downgrade():
    for table in ('software_releases', 'software_orders', 'software_devices', 'software_license_vins',
                  'software_licenses', 'software_customers'):
        op.drop_table(table)
