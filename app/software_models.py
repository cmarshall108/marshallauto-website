"""Customers, licenses, orders and releases of the diagnostic software (LamboDiag).

Software customers are kept apart from `User` on purpose: every signed-in `User` is staff, and
templates and admin routes treat them so.
"""
import secrets
from datetime import datetime

from werkzeug.security import check_password_hash, generate_password_hash

from app import db
from app.models import utcnow

# A license is paid for once and has no end. The app expects a date in its lease and gets this one.
FOREVER = datetime(2099, 12, 31, 12)


class SoftwareCustomer(db.Model):
    __tablename__ = 'software_customers'

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(254), unique=True, nullable=False, index=True)  # lower case
    name = db.Column(db.String(128), nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    # Changes with the password, which ends every other session and reset link.
    auth_version = db.Column(db.String(32), nullable=False, default=lambda: secrets.token_hex(16))
    email_verified_at = db.Column(db.DateTime, nullable=True)
    email_opted_out_at = db.Column(db.DateTime, nullable=True)  # no more offers; keys and resets still go
    failed_login_attempts = db.Column(db.Integer, nullable=False, default=0)
    locked_until = db.Column(db.DateTime, nullable=True)
    last_login_at = db.Column(db.DateTime, nullable=True)
    stripe_customer_id = db.Column(db.String(64), unique=True, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    license = db.relationship(
        'SoftwareLicense', back_populates='customer', uselist=False, cascade='all, delete-orphan')
    orders = db.relationship(
        'SoftwareOrder', back_populates='customer', cascade='all, delete-orphan',
        order_by='SoftwareOrder.created_at.desc()')

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
        self.auth_version = secrets.token_hex(16)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def is_locked(self):
        return bool(self.locked_until and self.locked_until > utcnow())


class SoftwareLicense(db.Model):
    """One license per customer. A new purchase after a refund brings the same one back.

    A free key has no customer until someone enters it on their account page. The app takes it either way.
    """
    __tablename__ = 'software_licenses'

    ACTIVE = 'active'
    REVOKED = 'revoked'

    id = db.Column(db.Integer, primary_key=True)
    public_id = db.Column(db.String(32), unique=True, nullable=False, default=lambda: secrets.token_hex(12))
    key = db.Column(db.String(40), unique=True, nullable=False, index=True)
    customer_id = db.Column(
        db.Integer, db.ForeignKey('software_customers.id', ondelete='CASCADE'), unique=True, nullable=True)
    status = db.Column(db.String(16), nullable=False, default=ACTIVE)
    # FOREVER, unless the payment was returned or we set an earlier day on the admin page.
    paid_until = db.Column(db.DateTime, nullable=False, default=FOREVER)
    vin_slots = db.Column(db.Integer, nullable=False, default=1)
    # Only on licenses sold by the year, until process_licenses() has stopped the subscription.
    stripe_subscription_id = db.Column(db.String(64), unique=True, nullable=True)
    note = db.Column(db.String(255), nullable=True)
    # Only on free keys: the same for all that were made together. Nobody paid, so there is no order.
    free_batch = db.Column(db.String(16), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    customer = db.relationship('SoftwareCustomer', back_populates='license')
    vins = db.relationship(
        'SoftwareLicenseVin', cascade='all, delete-orphan', backref='license',
        order_by='SoftwareLicenseVin.id')
    devices = db.relationship(
        'SoftwareDevice', cascade='all, delete-orphan', backref='license',
        order_by='SoftwareDevice.last_seen_at.desc()')

    @property
    def is_permanent(self):
        return self.paid_until >= FOREVER

    @property
    def is_valid(self):
        return self.status == self.ACTIVE and utcnow() < self.paid_until

    @property
    def is_used(self):
        """Entered in an account or in the app, even if that computer has been released since."""
        return bool(self.customer_id or self.devices)

    @property
    def usable_vins(self):
        """The registered cars that are paid for. A refunded slot takes the newest one away."""
        return [row.vin for row in self.vins[:self.vin_slots]]

    @property
    def free_slots(self):
        return max(0, self.vin_slots - len(self.vins))

    @property
    def active_devices(self):
        return [device for device in self.devices if device.released_at is None]


class SoftwareLicenseVin(db.Model):
    __tablename__ = 'software_license_vins'
    __table_args__ = (db.UniqueConstraint('license_id', 'vin', name='uq_software_license_vin'),)

    id = db.Column(db.Integer, primary_key=True)
    license_id = db.Column(
        db.Integer, db.ForeignKey('software_licenses.id', ondelete='CASCADE'), nullable=False, index=True)
    vin = db.Column(db.String(17), nullable=False)
    # Typed by hand, on the website or because the car did not send it.
    typed = db.Column(db.Boolean, nullable=False, default=False)
    added_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class SoftwareDevice(db.Model):
    __tablename__ = 'software_devices'
    __table_args__ = (db.UniqueConstraint('license_id', 'device_id', name='uq_software_device'),)

    id = db.Column(db.Integer, primary_key=True)
    license_id = db.Column(
        db.Integer, db.ForeignKey('software_licenses.id', ondelete='CASCADE'), nullable=False, index=True)
    device_id = db.Column(db.String(64), nullable=False)
    name = db.Column(db.String(128), nullable=False, default='')
    platform = db.Column(db.String(32), nullable=False, default='')
    app_version = db.Column(db.String(32), nullable=False, default='')
    first_seen_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_seen_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    released_at = db.Column(db.DateTime, nullable=True)


class SoftwareOrder(db.Model):
    """One payment, from the moment checkout opens. Stripe ids are unique, so that a message from
    Stripe that arrives twice, or after the customer's own return, changes nothing twice."""
    __tablename__ = 'software_orders'

    LICENSE, VIN = 'license', 'vin'
    PENDING, PROCESSING, PAID, FAILED, REFUNDED, DISPUTED, EXPIRED = (
        'pending', 'processing', 'paid', 'failed', 'refunded', 'disputed', 'expired')
    RETURNED = (REFUNDED, DISPUTED)
    BOUGHT = (PROCESSING, PAID, *RETURNED)

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(
        db.Integer, db.ForeignKey('software_customers.id', ondelete='CASCADE'), nullable=False, index=True)
    kind = db.Column(db.String(16), nullable=False)
    quantity = db.Column(db.Integer, nullable=False, default=1)
    amount_cents = db.Column(db.Integer, nullable=False, default=0)
    status = db.Column(db.String(16), nullable=False, default=PENDING, index=True)
    stripe_session_id = db.Column(db.String(128), unique=True, nullable=True)
    stripe_invoice_id = db.Column(db.String(64), unique=True, nullable=True)
    stripe_payment_intent = db.Column(db.String(64), nullable=True, index=True)
    receipt_url = db.Column(db.Text, nullable=True)
    discount_code_id = db.Column(
        db.Integer, db.ForeignKey('software_discount_codes.id'), nullable=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    paid_at = db.Column(db.DateTime, nullable=True)

    customer = db.relationship('SoftwareCustomer', back_populates='orders')
    discount_code = db.relationship('SoftwareDiscountCode', back_populates='orders')


class SoftwareDiscountCode(db.Model):
    """A lower price for the license, for whoever enters the code on the account page."""
    __tablename__ = 'software_discount_codes'

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(32), unique=True, nullable=False, index=True)  # only A-Z and 0-9
    price_cents = db.Column(db.Integer, nullable=False)  # what the license costs with it
    email = db.Column(db.String(254), nullable=True)  # lower case; only this account may use it
    max_uses = db.Column(db.Integer, nullable=False, default=1)
    ends_at = db.Column(db.DateTime, nullable=True)  # the first moment it no longer counts
    withdrawn = db.Column(db.Boolean, nullable=False, default=False)
    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    orders = db.relationship('SoftwareOrder', back_populates='discount_code', order_by='SoftwareOrder.id')

    @property
    def has_ended(self):
        return self.ends_at is not None and utcnow() >= self.ends_at

    @property
    def used_orders(self):
        """Those that took a use for good. A bank payment that fails gives its use back."""
        return [order for order in self.orders if order.status in SoftwareOrder.BOUGHT]


class SoftwareRelease(db.Model):
    """One build for one platform, as signed and sent by the release workflow."""
    __tablename__ = 'software_releases'
    __table_args__ = (db.UniqueConstraint('version', 'platform', name='uq_software_release'),)

    id = db.Column(db.Integer, primary_key=True)
    version = db.Column(db.String(32), nullable=False)
    platform = db.Column(db.String(32), nullable=False, index=True)
    filename = db.Column(db.String(128), nullable=False)
    size = db.Column(db.BigInteger, nullable=False)
    sha256 = db.Column(db.String(64), nullable=False)
    manifest = db.Column(db.Text, nullable=False)  # exactly as signed
    signature = db.Column(db.String(128), nullable=False)
    notes = db.Column(db.Text, nullable=False, default='')
    withdrawn = db.Column(db.Boolean, nullable=False, default=False)
    downloads = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
