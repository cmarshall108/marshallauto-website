import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from flask import current_app
from flask_login import UserMixin
from sqlalchemy import case
from sqlalchemy.ext.hybrid import hybrid_property
from werkzeug.security import check_password_hash, generate_password_hash

from app import db


def utcnow():
    """Timezone-aware UTC timestamp helper (stored naive UTC for SQLite compat)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _feature_values(raw: str | None) -> list[str]:
    return [feature.strip() for feature in (raw or '').split(',') if feature.strip()]


def _include_phone_integration_companion(
    features: list[str],
    related_features: list[str],
) -> list[str]:
    all_features = features + related_features
    has_carplay = any('apple carplay' in feature.casefold() for feature in all_features)
    has_android_auto = any('android auto' in feature.casefold() for feature in all_features)
    if has_carplay and not has_android_auto:
        features.append('Android Auto')
    elif has_android_auto and not has_carplay:
        features.append('Apple CarPlay')
    return features


class User(UserMixin, db.Model):
    ROLE_ADMIN = 'admin'
    ROLE_SALESMAN = 'salesman'
    ROLES = (ROLE_ADMIN, ROLE_SALESMAN)

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(256), nullable=False)
    is_active_user = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    # Role + staff profile (salesmen complete these on first login)
    role = db.Column(db.String(20), default=ROLE_ADMIN, nullable=False, index=True)
    full_name = db.Column(db.String(128), nullable=True)
    email = db.Column(db.String(120), nullable=True)
    phone = db.Column(db.String(32), nullable=True)
    # Short dealer name-tag used for quick-select on test drives and sale forms
    dealer_tag = db.Column(db.String(64), nullable=True)
    profile_complete = db.Column(db.Boolean, default=True, nullable=False)
    must_change_password = db.Column(db.Boolean, default=False, nullable=False)

    # Brute-force protection: temporary account lockout after repeated failed logins
    failed_login_attempts = db.Column(db.Integer, default=0, nullable=False)
    locked_until = db.Column(db.DateTime, nullable=True)
    last_login_at = db.Column(db.DateTime, nullable=True)
    last_login_ip = db.Column(db.String(64), nullable=True)
    totp_secret_encrypted = db.Column(db.Text, nullable=True)
    totp_enabled = db.Column(db.Boolean, default=False, nullable=False)
    totp_last_counter = db.Column(db.BigInteger, nullable=True)
    auth_version = db.Column(db.String(32), default=lambda: secrets.token_hex(16), nullable=True)
    recovery_codes = db.relationship(
        'AdminRecoveryCode', cascade='all, delete-orphan', backref='user', lazy='select',
    )

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
        self.auth_version = secrets.token_hex(16)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def is_active(self):
        """Flask-Login uses this to block deactivated accounts."""
        return bool(self.is_active_user)

    @property
    def is_locked(self):
        return bool(self.locked_until and self.locked_until > utcnow())

    @property
    def is_admin(self):
        return (self.role or self.ROLE_ADMIN) == self.ROLE_ADMIN

    @property
    def is_salesman(self):
        return (self.role or self.ROLE_ADMIN) == self.ROLE_SALESMAN

    @property
    def display_name(self):
        """Preferred human-readable name for forms and logs."""
        return (self.full_name or self.dealer_tag or self.username or '').strip()

    @property
    def salesperson_label(self):
        """Label used when prefilling salesperson fields (prefer dealer tag)."""
        return (self.dealer_tag or self.full_name or self.username or '').strip()

    @property
    def needs_onboarding(self):
        return (not self.profile_complete) or bool(self.must_change_password)

    def register_failed_login(self, max_attempts=5, lockout_minutes=15):
        """Lock the account for a cool-down period once too many bad passwords are entered."""
        self.failed_login_attempts = (self.failed_login_attempts or 0) + 1
        if self.failed_login_attempts >= max_attempts:
            self.locked_until = utcnow() + timedelta(minutes=lockout_minutes)

    def register_successful_login(self, ip=None):
        self.failed_login_attempts = 0
        self.locked_until = None
        self.last_login_at = utcnow()
        self.last_login_ip = ip

    def __repr__(self):
        return f'<User {self.username}>'


class AdminRecoveryCode(db.Model):
    __tablename__ = 'admin_recovery_codes'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    code_hash = db.Column(db.String(64), nullable=False, unique=True)


class DealerTag(db.Model):
    """Saved dealer/sales name tags for quick-select on test drives and sale forms."""
    __tablename__ = 'dealer_tags'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), unique=True, nullable=False, index=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    user = db.relationship('User', backref=db.backref('linked_dealer_tags', lazy='dynamic'))

    @classmethod
    def active_names(cls):
        rows = (
            cls.query.filter_by(is_active=True)
            .order_by(cls.sort_order.asc(), cls.name.asc())
            .all()
        )
        return [row.name for row in rows]

    @classmethod
    def upsert_for_user(cls, user):
        """Keep a dealer tag row in sync with a salesman's saved tag/name."""
        label = (user.dealer_tag or user.full_name or '').strip()
        if not label:
            return None
        existing = cls.query.filter(db.func.lower(cls.name) == label.lower()).first()
        if existing:
            existing.name = label
            existing.is_active = True
            existing.user_id = user.id
            return existing
        tag = cls(name=label, user_id=user.id, is_active=True)
        db.session.add(tag)
        return tag

    def __repr__(self):
        return f'<DealerTag {self.name}>'


class VehicleSaleImage(db.Model):
    __tablename__ = 'vehicle_sale_images'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)
    filename = db.Column(db.String(128), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class VehicleSaleDocument(db.Model):
    """Private scan captured from a printer/scanner and stored with a sold vehicle."""
    __tablename__ = 'vehicle_sale_documents'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)
    filename = db.Column(db.String(128), nullable=False)
    original_filename = db.Column(db.String(255), nullable=True)
    content_type = db.Column(db.String(64), nullable=False, default='image/jpeg')
    printer_label = db.Column(db.String(128), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class VehicleSaleReceipt(db.Model):
    __tablename__ = 'vehicle_sale_receipts'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, unique=True)
    buyer_name = db.Column(db.String(128), nullable=True)
    buyer_address = db.Column(db.Text, nullable=True)
    salesman = db.Column(db.String(128), nullable=True)
    vehicle_price = db.Column(db.Numeric(10, 2), nullable=False)
    sales_tax = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    highway_use_tax = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    document_fee = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    title_registration_fee = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    warranty_fee = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    tags_fee = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    credits = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    down_payment = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    trade_allow = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    # Legacy amount received is kept for compatibility with the first receipt schema.
    amount_received = db.Column(db.Numeric(10, 2), nullable=False)
    payment_method = db.Column(db.String(32), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    vehicle = db.relationship('Vehicle', back_populates='sale_receipt')
    charges = db.relationship(
        'VehicleSaleReceiptCharge',
        back_populates='receipt',
        cascade='all, delete-orphan',
        order_by='VehicleSaleReceiptCharge.id.asc()',
    )

    @property
    def total_due(self):
        charges = sum((charge.amount for charge in self.charges), start=0)
        # Title and plate fees are inside the out-the-door price, separate from
        # the bill-of-sale price, so cash due still equals that price plus extra fees.
        return (
            self.vehicle_price + self.sales_tax + self.title_registration_fee
            + self.document_fee + self.warranty_fee + self.tags_fee + charges
            - self.down_payment - self.trade_allow
        )

    @property
    def cash_due(self):
        return self.total_due


class VehicleSaleReceiptCharge(db.Model):
    __tablename__ = 'vehicle_sale_receipt_charges'

    id = db.Column(db.Integer, primary_key=True)
    receipt_id = db.Column(
        db.Integer, db.ForeignKey('vehicle_sale_receipts.id'), nullable=False, index=True,
    )
    description = db.Column(db.String(128), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False)

    receipt = db.relationship('VehicleSaleReceipt', back_populates='charges')


class Vehicle(db.Model):
    __tablename__ = 'vehicles'

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    # Identification
    year = db.Column(db.Integer, nullable=False, index=True)
    make = db.Column(db.String(64), nullable=False, index=True)
    model = db.Column(db.String(64), nullable=False, index=True)
    trim = db.Column(db.String(128), nullable=True)
    vin = db.Column(db.String(17), unique=True, nullable=True, index=True)
    stock_number = db.Column(db.String(32), unique=True, nullable=True, index=True)

    # Pricing & status
    price = db.Column(db.Numeric(10, 2), nullable=False)
    sale_price = db.Column(db.Numeric(10, 2), nullable=True)
    # Highest advertised price since the current drop started. Cleared when the
    # asking price returns to that amount or higher.
    previous_price = db.Column(db.Numeric(10, 2), nullable=True)
    price_dropped_at = db.Column(db.DateTime, nullable=True)
    acquisition_cost = db.Column(db.Numeric(10, 2), nullable=True)
    mileage = db.Column(db.Integer, nullable=False)
    condition = db.Column(db.String(20), default='used', nullable=False)  # used, certified, rebuilt
    title_status = db.Column(db.String(20), default='clean', nullable=False, index=True)  # clean, rebuilt, salvage
    # MVR-181 reconstructed answer. auto follows title status: yes when salvage.
    reconstructed = db.Column(db.String(8), nullable=False, default='auto', server_default='auto')
    status = db.Column(db.String(20), default='available', nullable=False, index=True)  # available, sold, pending
    is_coming_soon = db.Column(db.Boolean, default=False, nullable=False, index=True)
    # Set automatically the first time status transitions to 'sold' — powers days-on-lot / sell-through stats
    sold_at = db.Column(db.DateTime, nullable=True, index=True)
    sold_price = db.Column(db.Numeric(10, 2), nullable=True)
    payment_method = db.Column(db.String(32), nullable=True)
    salesperson = db.Column(db.String(128), nullable=True)
    sale_notes = db.Column(db.Text, nullable=True)

    # Details
    body_style = db.Column(db.String(64), nullable=True, index=True)
    exterior_color = db.Column(db.String(64), nullable=True)
    interior_color = db.Column(db.String(64), nullable=True)
    engine = db.Column(db.String(128), nullable=True)
    transmission = db.Column(db.String(128), nullable=True)
    drivetrain = db.Column(db.String(32), nullable=True)
    fuel_type = db.Column(db.String(32), nullable=True)
    mpg_city = db.Column(db.Integer, nullable=True)
    mpg_highway = db.Column(db.Integer, nullable=True)
    mpg_combined = db.Column(db.Integer, nullable=True)
    doors = db.Column(db.Integer, nullable=True)
    passenger_capacity = db.Column(db.Integer, nullable=True)
    gvwr = db.Column(db.String(64), nullable=True)

    # Content
    description = db.Column(db.Text, nullable=True)
    features = db.Column(db.Text, nullable=True)  # comma-separated
    exterior_features = db.Column(db.Text, nullable=True)
    interior_features = db.Column(db.Text, nullable=True)
    entertainment_features = db.Column(db.Text, nullable=True)
    mechanical_features = db.Column(db.Text, nullable=True)
    safety_features = db.Column(db.Text, nullable=True)
    additional_specifications = db.Column(db.Text, nullable=True)
    vin_decode_data = db.Column(db.Text, nullable=True)
    # NHTSA NCAP 5-star Safety Ratings (api.nhtsa.gov/SafetyRatings)
    nhtsa_overall_rating = db.Column(db.String(16), nullable=True)
    nhtsa_front_rating = db.Column(db.String(16), nullable=True)
    nhtsa_side_rating = db.Column(db.String(16), nullable=True)
    nhtsa_rollover_rating = db.Column(db.String(16), nullable=True)
    nhtsa_vehicle_id = db.Column(db.Integer, nullable=True)
    nhtsa_safety_description = db.Column(db.String(160), nullable=True)
    nhtsa_safety_data = db.Column(db.Text, nullable=True)
    nhtsa_safety_checked_at = db.Column(db.DateTime, nullable=True)

    # SEO
    seo_title = db.Column(db.String(160), nullable=True)
    seo_description = db.Column(db.String(320), nullable=True)
    meta_keywords = db.Column(db.String(255), nullable=True)
    slug = db.Column(db.String(256), unique=True, nullable=True, index=True)

    # Video walkaround (YouTube/Vimeo link or direct .mp4/.webm file URL)
    video_url = db.Column(db.String(500), nullable=True)

    # Retail clean-title comparison value (e.g. JD Power / NADAguides), entered by staff
    # via the vehicle form's public lookup, or set later by an automated valuation API.
    market_value = db.Column(db.Numeric(10, 2), nullable=True)

    # Facebook Page publish tracking (not Marketplace listing IDs — Meta has no public Marketplace create API)
    facebook_post_id = db.Column(db.String(64), nullable=True)
    facebook_posted_at = db.Column(db.DateTime, nullable=True)
    facebook_last_error = db.Column(db.String(500), nullable=True)
    facebook_last_status = db.Column(db.String(32), nullable=True)  # posted, error, skipped

    # Relationships — selectin avoids N+1 on list pages when preloaded
    images = db.relationship(
        'VehicleImage',
        backref='vehicle',
        lazy='selectin',
        cascade='all, delete-orphan',
        order_by='VehicleImage.order_index.asc()',
    )
    service_records = db.relationship(
        'ServiceRecord',
        backref='vehicle',
        lazy='selectin',
        cascade='all, delete-orphan',
        order_by='ServiceRecord.service_date.desc()',
    )
    rebuild_cost_entries = db.relationship(
        'RebuildCostEntry',
        backref='vehicle',
        lazy='selectin',
        cascade='all, delete-orphan',
        order_by='RebuildCostEntry.purchase_date.desc(), RebuildCostEntry.id.desc()',
    )
    carfax_reports = db.relationship(
        'CarfaxReport',
        backref='vehicle',
        lazy='selectin',
        cascade='all, delete-orphan',
        order_by='CarfaxReport.created_at.desc()',
    )
    hold_requests = db.relationship(
        'VehicleHoldRequest',
        backref='vehicle',
        lazy='dynamic',
        cascade='all, delete-orphan',
    )
    inventory_alerts = db.relationship(
        'InventoryAlert',
        backref='vehicle',
        lazy='dynamic',
    )
    sale_images = db.relationship(
        'VehicleSaleImage',
        backref='vehicle',
        lazy='select',
        cascade='all, delete-orphan',
        order_by='VehicleSaleImage.id.asc()',
    )
    sale_documents = db.relationship(
        'VehicleSaleDocument',
        backref='vehicle',
        lazy='select',
        cascade='all, delete-orphan',
        order_by='VehicleSaleDocument.id.asc()',
    )
    sale_receipt = db.relationship(
        'VehicleSaleReceipt',
        back_populates='vehicle',
        uselist=False,
        cascade='all, delete-orphan',
    )

    @hybrid_property
    def display_price(self):
        return self.sale_price if self.sale_price is not None else self.price

    @display_price.expression
    def display_price(cls):
        return case((cls.sale_price.isnot(None), cls.sale_price), else_=cls.price)

    @property
    def title(self):
        parts = [str(self.year), self.make, self.model]
        if self.trim:
            parts.append(self.trim)
        return ' '.join(parts)

    @property
    def feature_list(self):
        return _include_phone_integration_companion(
            _feature_values(self.features),
            _feature_values(self.entertainment_features),
        )

    @property
    def entertainment_feature_list(self):
        features = [
            item.strip()
            for item in (self.entertainment_features or '').splitlines()
            if item.strip()
        ]
        return _include_phone_integration_companion(
            features,
            _feature_values(self.features),
        )

    @property
    def nhtsa_overall_stars(self):
        """1-5 NHTSA overall crash rating when available."""
        value = (self.nhtsa_overall_rating or '').strip()
        if not value or value.casefold() in {'not rated', 'n/a', 'na'}:
            return None
        try:
            stars = int(float(value))
        except (TypeError, ValueError):
            return None
        return stars if 1 <= stars <= 5 else None

    def savings_info(self):
        """Savings vs. retail clean-title market value, or None if not applicable.

        Only returned when a market value is on file and it's meaningfully
        (>1%) above our price — avoids showing an awkward $0/negative "savings".
        """
        if self.market_value is None or self.display_price is None:
            return None
        retail = float(self.market_value)
        ours = float(self.display_price)
        if retail <= 0 or ours <= 0:
            return None
        savings = retail - ours
        percent = (savings / retail) * 100
        if percent < 1:
            return None
        return {
            'retail': retail,
            'price': ours,
            'savings': savings,
            'percent': round(percent),
        }

    def note_price_change(self, previous_advertised):
        """Remember a higher advertised price so a drop can be shown as a deal.

        ``previous_advertised`` is the asking price before this change. The stored
        original stays at the highest price since the drop started, and is cleared
        only when the new asking price meets or exceeds it.
        """
        current = self.display_price
        if current is None:
            return
        current_amount = Decimal(current)
        candidates = [current_amount]
        if previous_advertised is not None:
            candidates.append(Decimal(previous_advertised))
        if self.previous_price is not None:
            candidates.append(Decimal(self.previous_price))
        original = max(candidates)
        if original - current_amount >= Decimal('1'):
            self.previous_price = original
            self.price_dropped_at = self.price_dropped_at or utcnow()
        else:
            self.previous_price = None
            self.price_dropped_at = None

    @property
    def price_drop_info(self):
        """Advertised-price reduction for available inventory, or None.

        A sale price below the list price counts even when no previous price was
        stored, so existing markdowns show immediately.
        """
        if self.status != 'available' or self.display_price is None:
            return None
        current = Decimal(self.display_price)
        candidates = []
        if self.previous_price is not None:
            candidates.append(Decimal(self.previous_price))
        if self.sale_price is not None and self.price is not None:
            candidates.append(Decimal(self.price))
        if not candidates:
            return None
        original = max(candidates)
        savings = original - current
        if savings <= Decimal('1') or original <= 0 or current <= 0:
            return None
        return {
            'original': original,
            'price': current,
            'savings': savings,
            'percent': round((savings / original) * 100),
        }

    @property
    def is_available(self):
        return self.status == 'available'

    @property
    def days_on_lot(self):
        """Days since listing was created; for sold vehicles, days until it sold."""
        if not self.created_at:
            return None
        end = self.sold_at if (self.status == 'sold' and self.sold_at) else utcnow()
        return max((end - self.created_at).days, 0)

    @property
    def is_low_mileage(self):
        """Retail attention flag for low-odometer inventory cards."""
        from app.utils import is_low_mileage
        return is_low_mileage(self.mileage, year=self.year)

    def generate_slug(self):
        base = re.sub(
            r'[^\w]+',
            '-',
            f"{self.year}-{self.make}-{self.model}-{self.trim or ''}-{self.stock_number or self.id}",
        ).strip('-').lower()
        base = re.sub(r'-+', '-', base)
        return base

    def ensure_slug(self, force=False):
        if force or not self.slug:
            candidate = self.generate_slug()
            existing = Vehicle.query.filter(Vehicle.slug == candidate, Vehicle.id != self.id).first()
            if existing:
                candidate = f"{candidate}-{self.id or 'new'}"
            self.slug = candidate

    def primary_image(self):
        """Return primary image without extra queries when relationship is loaded."""
        images = list(self.images) if self.images is not None else []
        if not images:
            return None
        for img in images:
            if img.is_primary:
                return img
        return min(images, key=lambda i: (i.order_index is None, i.order_index or 0, i.id or 0))

    def primary_image_url(self, absolute=False):
        img = self.primary_image()
        if not img:
            path = '/static/images/vehicle-placeholder.jpg'
            if absolute:
                return f"{current_app.config['SITE_URL']}{path}"
            return path
        return img.absolute_url if absolute else img.url

    def image_alt(self, *, view_index=None, context='listing', generated_stock=False):
        """Descriptive alt text for inventory photos (SEO + accessibility)."""
        city = current_app.config.get('BUSINESS_CITY') or ''
        state = current_app.config.get('BUSINESS_STATE') or ''
        dealer = current_app.config.get('BUSINESS_NAME') or ''
        location = ', '.join(part for part in (city, state) if part)

        bits = [str(self.year or '').strip(), (self.make or '').strip(), (self.model or '').strip()]
        if self.trim:
            bits.append(str(self.trim).strip())
        label = ' '.join(bit for bit in bits if bit)
        if self.exterior_color:
            label = f"{label} {str(self.exterior_color).strip()}".strip()

        if generated_stock or context == 'coming_soon_stock':
            return (
                f"{label} AI-generated reference matching the listed color, trim, and equipment, "
                f"not the actual vehicle"
            )
        if context == 'coming_soon':
            return f"{label} coming soon at {dealer}".strip()
        if context == 'vin':
            vin = (self.vin or '').strip()
            if vin:
                return f"{label} associated with VIN {vin}"
            return f"{label} vehicle identification record"
        if context == 'related':
            place = f" in {location}" if location else ''
            return f"{label} for sale{place}".strip()

        try:
            index = int(view_index) if view_index is not None else None
        except (TypeError, ValueError):
            index = None

        if index and index > 1:
            suffix = f" at {dealer}" if dealer else ''
            if location:
                suffix = f"{suffix} in {location}" if suffix else f" in {location}"
            return f"{label} - photo {index}{suffix}".strip()

        if self.status == 'available' and not self.is_coming_soon:
            phrase = 'for sale'
        elif self.status == 'sold':
            phrase = 'previous listing'
        else:
            phrase = 'listing'
        place = f" in {location}" if location else ''
        dealer_bit = f" at {dealer}" if dealer else ''
        return f"{label} {phrase}{place}{dealer_bit}".strip()

    def ordered_images(self):
        return sorted(
            list(self.images or []),
            key=lambda i: (i.order_index is None, i.order_index or 0, i.id or 0),
        )

    def __repr__(self):
        return f'<Vehicle {self.title}>'

    def video_info(self):
        """Classified embed info for the walkaround video, or None."""
        from app.utils import parse_video_url
        return parse_video_url(self.video_url) if self.video_url else None

    def model_review_video(self):
        """Verified public review of this year/make/model, or None.

        Distinct from video_url, which is this vehicle's own walkaround.
        """
        from app.utils import model_review_video
        return model_review_video(self.year, self.make, self.model)


class MarketplaceSync(db.Model):
    __tablename__ = 'marketplace_syncs'

    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), primary_key=True)
    source_url = db.Column(db.String(256), nullable=False)
    enabled = db.Column(db.Boolean, default=True, nullable=False)
    snapshot = db.Column(db.JSON, nullable=False)
    photo_files = db.Column(db.JSON, nullable=False, default=list)
    next_check_at = db.Column(db.DateTime, nullable=False, index=True)
    last_checked_at = db.Column(db.DateTime, nullable=True)
    last_success_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(500), nullable=True)
    vehicle = db.relationship('Vehicle', backref=db.backref(
        'marketplace_sync', uselist=False, cascade='all, delete-orphan'))


class VehicleImage(db.Model):
    __tablename__ = 'vehicle_images'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)
    filename = db.Column(db.String(256), nullable=False)
    is_primary = db.Column(db.Boolean, default=False, nullable=False)
    order_index = db.Column(db.Integer, default=0, nullable=False)
    width = db.Column(db.Integer, nullable=True)
    height = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    # Photo highlight analysis (Carvana-style hotspots)
    # pending | processing | ready | failed | skipped
    highlight_status = db.Column(db.String(20), default='pending', nullable=False, index=True)
    highlight_error = db.Column(db.String(500), nullable=True)
    highlight_scene = db.Column(db.String(64), nullable=True)
    highlight_analyzed_at = db.Column(db.DateTime, nullable=True)
    highlight_version = db.Column(db.Integer, nullable=True)

    highlights = db.relationship(
        'VehicleImageHighlight',
        backref='image',
        lazy='selectin',
        cascade='all, delete-orphan',
        order_by='VehicleImageHighlight.order_index.asc()',
    )
    highlight_jobs = db.relationship(
        'PhotoHighlightJob',
        backref='image',
        lazy='dynamic',
        cascade='all, delete-orphan',
    )

    @property
    def url(self):
        return f'/static/uploads/vehicles/{self.filename}'

    @property
    def absolute_url(self):
        return f"{current_app.config['SITE_URL']}/static/uploads/vehicles/{self.filename}"

    def variant_url(self, label):
        """URL for a resized variant, or the original when that variant was not written."""
        from app.platform import cdn_url
        target = (current_app.config.get('IMAGE_WIDTHS') or {}).get(label)
        if not target or not self.width or self.width <= target or '.' not in self.filename:
            return cdn_url(self.url)
        name, ext = self.filename.rsplit('.', 1)
        return cdn_url(f'/static/uploads/vehicles/{name}_{label}.{ext}')

    @property
    def srcset(self):
        """Candidates limited to variants _save_image_variants actually produced."""
        if not self.width or '.' not in self.filename:
            return None
        name, ext = self.filename.rsplit('.', 1)
        widths = current_app.config.get('IMAGE_WIDTHS') or {}
        entries = []
        for label, target in sorted(widths.items(), key=lambda kv: kv[1]):
            if label == 'detail' or target >= self.width:
                continue
            entries.append(f'/static/uploads/vehicles/{name}_{label}.{ext} {target}w')
        if not entries:
            return None
        entries.append(f'{self.url} {self.width}w')
        return ', '.join(entries)

    def visible_highlights(self):
        """Public-facing highlights only (visible + ready analysis or manual).

        Auto highlights from an older analysis version are withheld until the photo
        is re-analyzed, so outdated or mislabeled bubbles never show to shoppers.
        """
        from app.photo_highlights import ANALYSIS_VERSION

        rows = list(self.highlights or [])
        auto_current = (
            self.highlight_status == 'ready'
            and self.highlight_version is not None
            and int(self.highlight_version) >= ANALYSIS_VERSION
        )
        return [
            h for h in rows
            if h.is_visible and (h.source == 'manual' or auto_current)
        ]

    def highlights_payload(self):
        """JSON-serializable hotspot list for the gallery UI."""
        return [h.to_public_dict() for h in self.visible_highlights()]


class VehicleImageHighlight(db.Model):
    """Clickable hotspot on a vehicle photo (feature or imperfection)."""
    __tablename__ = 'vehicle_image_highlights'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_image_id = db.Column(
        db.Integer, db.ForeignKey('vehicle_images.id'), nullable=False, index=True
    )
    # Position as percent of displayed image box (0-100)
    x_pct = db.Column(db.Float, nullable=False, default=50.0)
    y_pct = db.Column(db.Float, nullable=False, default=50.0)
    label = db.Column(db.String(120), nullable=False)
    category = db.Column(db.String(32), default='detail', nullable=False)  # feature|imperfection|detail
    description = db.Column(db.Text, nullable=True)
    icon = db.Column(db.String(64), default='info-circle', nullable=True)
    severity = db.Column(db.String(32), default='info', nullable=False)  # positive|info|caution|issue
    confidence = db.Column(db.Float, nullable=True)
    source = db.Column(db.String(20), default='auto', nullable=False)  # auto|manual
    order_index = db.Column(db.Integer, default=0, nullable=False)
    is_visible = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    def to_public_dict(self):
        return {
            'id': self.id,
            'x_pct': float(self.x_pct or 0),
            'y_pct': float(self.y_pct or 0),
            'label': self.label,
            'category': self.category or 'detail',
            'description': self.description or '',
            'icon': self.icon or 'info-circle',
            'severity': self.severity or 'info',
            'confidence': float(self.confidence) if self.confidence is not None else None,
            'source': self.source or 'auto',
            'photo_index': (self.image.order_index + 1) if self.image and self.image.order_index is not None else None,
        }


class PhotoHighlightJob(db.Model):
    """Queued background analysis job for a vehicle image."""
    __tablename__ = 'photo_highlight_jobs'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_image_id = db.Column(
        db.Integer, db.ForeignKey('vehicle_images.id'), nullable=False, index=True
    )
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=True, index=True)
    # queued | running | completed | failed | cancelled
    status = db.Column(db.String(20), default='queued', nullable=False, index=True)
    priority = db.Column(db.Integer, default=100, nullable=False, index=True)
    attempts = db.Column(db.Integer, default=0, nullable=False)
    max_attempts = db.Column(db.Integer, default=3, nullable=False)
    locked_by = db.Column(db.String(128), nullable=True)
    locked_at = db.Column(db.DateTime, nullable=True)
    lease_expires_at = db.Column(db.DateTime, nullable=True, index=True)
    scheduled_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    result_summary = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    vehicle = db.relationship('Vehicle', backref=db.backref('highlight_jobs', lazy='dynamic'))


class VideoUploadJob(db.Model):
    """Durable video compression work, processed outside HTTP requests."""
    __tablename__ = 'video_upload_jobs'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=True, index=True)
    input_filename = db.Column(db.String(128), nullable=False)
    previous_url = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(20), default='queued', nullable=False, index=True)
    attempts = db.Column(db.Integer, default=0, nullable=False)
    claim_token = db.Column(db.String(32), nullable=True)
    lease_expires_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    finished_at = db.Column(db.DateTime, nullable=True)

    vehicle = db.relationship('Vehicle', backref=db.backref('video_jobs', lazy='dynamic'))


class ServiceRecord(db.Model):
    __tablename__ = 'service_records'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)
    service_date = db.Column(db.Date, nullable=False)
    mileage_at_service = db.Column(db.Integer, nullable=True)
    service_type = db.Column(db.String(128), nullable=False)
    description = db.Column(db.Text, nullable=True)
    provider = db.Column(db.String(128), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    def __repr__(self):
        return f'<ServiceRecord {self.service_type} on {self.service_date}>'


class RebuildCostEntry(db.Model):
    __tablename__ = 'rebuild_cost_entries'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(
        db.Integer, db.ForeignKey('vehicles.id', ondelete='CASCADE'),
        nullable=False, index=True,
    )
    category = db.Column(db.String(24), nullable=False)
    description = db.Column(db.String(180), nullable=False)
    vendor = db.Column(db.String(128), nullable=True)
    purchase_date = db.Column(db.Date, nullable=True)
    quantity = db.Column(db.Numeric(10, 2), nullable=False, default=1)
    unit_cost = db.Column(db.Numeric(10, 2), nullable=False)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    receipts = db.relationship(
        'RebuildCostReceipt',
        backref='cost_entry',
        lazy='selectin',
        cascade='all, delete-orphan',
        order_by='RebuildCostReceipt.id',
    )

    @property
    def line_total(self):
        amount = (self.quantity or Decimal('0')) * (self.unit_cost or Decimal('0'))
        return amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def __repr__(self):
        return f'<RebuildCostEntry {self.description} for vehicle {self.vehicle_id}>'


class RebuildCostReceipt(db.Model):
    __tablename__ = 'rebuild_cost_receipts'

    id = db.Column(db.Integer, primary_key=True)
    cost_entry_id = db.Column(
        db.Integer, db.ForeignKey('rebuild_cost_entries.id', ondelete='CASCADE'),
        nullable=False, index=True,
    )
    filename = db.Column(db.String(256), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    def __repr__(self):
        return f'<RebuildCostReceipt {self.id} for cost entry {self.cost_entry_id}>'


class CarfaxReport(db.Model):
    __tablename__ = 'carfax_reports'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)
    report_date = db.Column(db.Date, nullable=True)
    accidents_reported = db.Column(db.Integer, default=0, nullable=True)
    owners_reported = db.Column(db.Integer, nullable=True)
    summary = db.Column(db.Text, nullable=True)
    filename = db.Column(db.String(256), nullable=True)
    report_url = db.Column(db.String(512), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    @property
    def file_url(self):
        """Public download route (not raw static path)."""
        if self.filename:
            return f'/carfax/{self.id}/download'
        return None

    @property
    def absolute_file_url(self):
        if self.filename:
            return f"{current_app.config['SITE_URL']}/carfax/{self.id}/download"
        return None

    def __repr__(self):
        return f'<CarfaxReport for vehicle {self.vehicle_id}>'


class TestDrive(db.Model):
    """Dealer test-drive checkout/return log: customer, license copy, mileage, timing."""
    __tablename__ = 'test_drives'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)

    customer_name = db.Column(db.String(128), nullable=False)
    customer_phone = db.Column(db.String(32), nullable=True)
    customer_email = db.Column(db.String(120), nullable=True)
    license_number = db.Column(db.String(64), nullable=True)
    license_state = db.Column(db.String(32), nullable=True)
    license_date_of_birth = db.Column(db.Date, nullable=True)
    license_expiration_date = db.Column(db.Date, nullable=True)
    license_address = db.Column(db.String(255), nullable=True)
    # Scanned/photographed license copy — stored outside app/static (see PRIVATE_UPLOAD_FOLDER)
    license_image_filename = db.Column(db.String(256), nullable=True)

    salesperson = db.Column(db.String(128), nullable=True)
    start_mileage = db.Column(db.Integer, nullable=True)
    end_mileage = db.Column(db.Integer, nullable=True)
    started_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    returned_at = db.Column(db.DateTime, nullable=True)
    # Appointment time is dealership-local wall time; checkout times are UTC.
    scheduled_at = db.Column(db.DateTime, nullable=True)
    confirmed_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(20), default='out', nullable=False, index=True)
    confirmation_sms_status = db.Column(db.String(20), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    vehicle = db.relationship('Vehicle', backref=db.backref('test_drives', lazy='dynamic'))

    @property
    def masked_license_number(self):
        """Last 4 characters only, for at-a-glance list views."""
        if not self.license_number:
            return None
        digits = self.license_number.strip()
        if len(digits) <= 4:
            return digits
        return f"{'*' * (len(digits) - 4)}{digits[-4:]}"

    @property
    def miles_driven(self):
        if self.start_mileage is not None and self.end_mileage is not None:
            return max(self.end_mileage - self.start_mileage, 0)
        return None

    @property
    def duration_minutes(self):
        end = self.returned_at if self.returned_at else (utcnow() if self.status == 'out' else None)
        if not end or not self.started_at:
            return None
        return int((end - self.started_at).total_seconds() // 60)

    @property
    def is_out(self):
        return self.status == 'out'

    def __repr__(self):
        return f'<TestDrive {self.customer_name} / vehicle {self.vehicle_id}>'


class TestDriveReminderDismissal(db.Model):
    __tablename__ = 'test_drive_reminder_dismissals'
    __table_args__ = (
        db.UniqueConstraint('test_drive_id', 'user_id', 'phase', name='uq_test_drive_reminder_user_phase'),
    )

    id = db.Column(db.Integer, primary_key=True)
    test_drive_id = db.Column(db.Integer, db.ForeignKey('test_drives.id', ondelete='CASCADE'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=False)
    phase = db.Column(db.String(20), nullable=False)
    test_drive = db.relationship('TestDrive', backref=db.backref('reminder_dismissals', cascade='all, delete-orphan'))
    user = db.relationship('User', backref=db.backref('test_drive_reminder_dismissals', cascade='all, delete-orphan'))


class SiteSetting(db.Model):
    __tablename__ = 'site_settings'

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(64), unique=True, nullable=False, index=True)
    value = db.Column(db.Text, nullable=True)

    _cache = {}
    _cache_loaded = False

    @classmethod
    def invalidate_cache(cls):
        cls._cache = {}
        cls._cache_loaded = False

    @classmethod
    def load_all(cls):
        """Load all settings into process cache (one query)."""
        cls._cache = {s.key: s.value for s in cls.query.all()}
        cls._cache_loaded = True
        return cls._cache

    @classmethod
    def get(cls, key, default=None):
        if not cls._cache_loaded:
            try:
                cls.load_all()
            except Exception:
                return default
        return cls._cache.get(key, default)

    @classmethod
    def set(cls, key, value):
        setting = cls.query.filter_by(key=key).first()
        if not setting:
            setting = cls(key=key)
            db.session.add(setting)
        setting.value = value
        cls._cache[key] = value


class Review(db.Model):
    __tablename__ = 'reviews'

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    author_name = db.Column(db.String(128), nullable=False)
    rating = db.Column(db.Integer, nullable=False, default=5)
    title = db.Column(db.String(160), nullable=True)
    content = db.Column(db.Text, nullable=False)
    source = db.Column(db.String(64), nullable=True)
    source_url = db.Column(db.String(1024), nullable=True)
    is_approved = db.Column(db.Boolean, default=False, nullable=False, index=True)
    is_featured = db.Column(db.Boolean, default=False, nullable=False, index=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=True)

    vehicle = db.relationship('Vehicle', backref=db.backref('reviews', lazy='selectin'))

    @property
    def structured_data(self):
        if self.vehicle_id and self.vehicle:
            item_reviewed = {
                "@type": "Car",
                "name": self.vehicle.title,
                "brand": {"@type": "Brand", "name": self.vehicle.make},
                "model": self.vehicle.model,
                "vehicleModelDate": str(self.vehicle.year),
                "url": f"{current_app.config['SITE_URL']}/inventory/{self.vehicle.slug}",
            }
            if self.vehicle.vin:
                item_reviewed['vehicleIdentificationNumber'] = self.vehicle.vin
        else:
            item_reviewed = {
                "@type": "AutoDealer",
                "name": current_app.config['BUSINESS_NAME'],
                "image": f"{current_app.config['SITE_URL']}/static/images/logo-icon.png",
                "url": current_app.config['SITE_URL'],
                "address": {
                    "@type": "PostalAddress",
                    "streetAddress": current_app.config['BUSINESS_ADDRESS'],
                    "addressLocality": current_app.config['BUSINESS_CITY'],
                    "addressRegion": current_app.config['BUSINESS_STATE'],
                    "postalCode": current_app.config['BUSINESS_ZIP'],
                    "addressCountry": "US"
                }
            }
        return {
            "@type": "Review",
            "author": {"@type": "Person", "name": self.author_name},
            "reviewRating": {
                "@type": "Rating",
                "ratingValue": self.rating,
                "bestRating": 5,
                "worstRating": 1
            },
            "reviewBody": self.content,
            "name": self.title or f"Review by {self.author_name}",
            "itemReviewed": item_reviewed,
        }


class VehicleHoldRequest(db.Model):
    """A shopper's request to place a 72-hour hold. It is not a reservation until confirmed."""
    __tablename__ = 'vehicle_hold_requests'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)
    lead_id = db.Column(db.Integer, db.ForeignKey('leads.id'), nullable=True, index=True)
    customer_name = db.Column(db.String(128), nullable=False)
    customer_email = db.Column(db.String(120), nullable=False)
    customer_phone = db.Column(db.String(32), nullable=True)
    deposit_amount = db.Column(db.Numeric(10, 2), nullable=False)
    status = db.Column(db.String(20), default='requested', nullable=False, index=True)
    terms_acknowledged_at = db.Column(db.DateTime, nullable=False)
    confirmed_at = db.Column(db.DateTime, nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    @property
    def is_active(self):
        return self.status == 'active' and self.expires_at and self.expires_at > utcnow()


class InventoryAlert(db.Model):
    """Price-drop or new-match notice. No customer account is created."""
    __tablename__ = 'inventory_alerts'

    id = db.Column(db.Integer, primary_key=True)
    lead_id = db.Column(db.Integer, db.ForeignKey('leads.id'), nullable=True, index=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=True, index=True)
    customer_name = db.Column(db.String(128), nullable=False)
    customer_email = db.Column(db.String(120), nullable=False, index=True)
    customer_phone = db.Column(db.String(32), nullable=True)
    alert_type = db.Column(db.String(20), nullable=False)
    make = db.Column(db.String(64), nullable=True, index=True)
    body_style = db.Column(db.String(64), nullable=True, index=True)
    min_price = db.Column(db.Numeric(10, 2), nullable=True)
    max_price = db.Column(db.Numeric(10, 2), nullable=True)
    max_mileage = db.Column(db.Integer, nullable=True)
    title_status = db.Column(db.String(20), nullable=True)
    search_query = db.Column(db.String(128), nullable=True)
    last_seen_price = db.Column(db.Numeric(10, 2), nullable=True)
    status = db.Column(db.String(20), default='active', nullable=False, index=True)
    last_notified_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class DealerCenterDelivery:
    """Whether a record's one email to DealerCenter went out (see app/dealercenter.py)."""
    dealercenter_state = db.Column(db.String(16), nullable=True)  # sending | sent | failed | dry_run
    dealercenter_at = db.Column(db.DateTime, nullable=True)  # UTC
    dealercenter_error = db.Column(db.String(255), nullable=True)

    @property
    def dealercenter_interrupted(self):
        return bool(
            self.dealercenter_state == 'sending' and self.dealercenter_at
            and self.dealercenter_at < utcnow() - timedelta(minutes=10))

    @property
    def dealercenter_can_send(self):
        return self.dealercenter_state not in ('sent', 'sending') or self.dealercenter_interrupted


class Lead(DealerCenterDelivery, db.Model):
    __tablename__ = 'leads'

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    name = db.Column(db.String(128), nullable=False)
    email = db.Column(db.String(128), nullable=False)
    phone = db.Column(db.String(32), nullable=True)
    message = db.Column(db.Text, nullable=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=True)
    source = db.Column(db.String(64), default='contact', nullable=False)
    is_read = db.Column(db.Boolean, default=False, nullable=False, index=True)
    # Automated spam triage (see app/spam_filter.py)
    is_spam = db.Column(db.Boolean, default=False, nullable=False, index=True)
    spam_score = db.Column(db.Integer, default=0, nullable=False)
    spam_reasons = db.Column(db.String(512), nullable=True)
    # Attribution (optional marketing params captured at submit)
    utm_source = db.Column(db.String(128), nullable=True)
    utm_medium = db.Column(db.String(128), nullable=True)
    utm_campaign = db.Column(db.String(128), nullable=True)
    utm_term = db.Column(db.String(128), nullable=True)
    utm_content = db.Column(db.String(128), nullable=True)
    gclid = db.Column(db.String(255), nullable=True)
    fbclid = db.Column(db.String(255), nullable=True)
    landing_path = db.Column(db.String(512), nullable=True)
    referrer = db.Column(db.String(512), nullable=True)
    # Staff follow-up. Stage is only ever set by a person; is_read is separate.
    stage = db.Column(db.String(20), default='new', server_default='new', nullable=False, index=True)
    next_follow_up_at = db.Column(db.DateTime, nullable=True, index=True)  # UTC
    assigned_user_id = db.Column(
        db.Integer, db.ForeignKey('user.id', name='fk_leads_assigned_user_id'), nullable=True, index=True)

    vehicle = db.relationship('Vehicle', backref=db.backref('leads', lazy='dynamic'))
    assigned_user = db.relationship('User', foreign_keys=[assigned_user_id])
    notes = db.relationship(
        'LeadNote', back_populates='lead', cascade='all, delete-orphan',
        order_by='LeadNote.created_at.desc(), LeadNote.id.desc()',
    )

    STAGES = {
        'new': 'New', 'contacted': 'Contacted', 'appointment': 'Appointment',
        'won': 'Won', 'lost': 'Lost',
    }
    OPEN_STAGES = ('new', 'contacted', 'appointment')

    @property
    def stage_label(self):
        return self.STAGES.get(self.stage, self.stage)

    @property
    def follow_up_overdue(self):
        return bool(
            self.next_follow_up_at and self.stage in self.OPEN_STAGES
            and self.next_follow_up_at <= utcnow()
        )


class LeadNote(db.Model):
    """One entry in a lead's history: a staff note, or a recorded follow-up change."""
    __tablename__ = 'lead_notes'

    id = db.Column(db.Integer, primary_key=True)
    lead_id = db.Column(
        db.Integer, db.ForeignKey('leads.id', ondelete='CASCADE'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    author_name = db.Column(db.String(128), nullable=False)
    kind = db.Column(db.String(10), default='note', nullable=False)  # note | change
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    lead = db.relationship('Lead', back_populates='notes')


class OutreachContact(db.Model):
    """Normalized lead contact for monthly new-inventory outreach.

    Separate from the leads inbox so staff can keep a clean, deduplicated list
    of people to text or email about new cars, with durable opt-out state.
    """
    __tablename__ = 'outreach_contacts'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(128), nullable=False)
    email = db.Column(db.String(128), nullable=True, index=True)
    phone = db.Column(db.String(32), nullable=True)
    phone_e164 = db.Column(db.String(20), nullable=True, unique=True, index=True)
    last_lead_id = db.Column(db.Integer, db.ForeignKey('leads.id'), nullable=True, index=True)
    source = db.Column(db.String(64), nullable=True)

    sms_opt_in = db.Column(db.Boolean, default=True, nullable=False, index=True)
    email_opt_in = db.Column(db.Boolean, default=True, nullable=False, index=True)
    sms_opted_out_at = db.Column(db.DateTime, nullable=True)
    email_opted_out_at = db.Column(db.DateTime, nullable=True)
    opt_out_reason = db.Column(db.String(128), nullable=True)

    unsubscribe_token = db.Column(db.String(64), nullable=False, unique=True, index=True)
    last_sms_at = db.Column(db.DateTime, nullable=True)
    last_email_at = db.Column(db.DateTime, nullable=True)
    last_outreach_at = db.Column(db.DateTime, nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    last_lead = db.relationship('Lead', foreign_keys=[last_lead_id])

    def __init__(self, **kwargs):
        if not kwargs.get('unsubscribe_token'):
            kwargs['unsubscribe_token'] = secrets.token_urlsafe(24)
        super().__init__(**kwargs)

    @property
    def first_name(self):
        return (self.name or 'there').strip().split(' ', 1)[0] or 'there'


class FinancingApplication(DealerCenterDelivery, db.Model):
    """Application metadata. Applicant information exists only in an encrypted PDF, plus an
    encrypted copy of the name, email, phone, city, state, and ZIP for DealerCenter."""
    __tablename__ = 'financing_applications'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(
        db.Integer, db.ForeignKey('vehicles.id', ondelete='SET NULL'),
        nullable=True, index=True,
    )
    encrypted_pdf_filename = db.Column(db.String(64), unique=True, nullable=False)
    joint_credit = db.Column(db.Boolean, default=False, nullable=False)
    submitted_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    encrypted_contact = db.Column(db.Text, nullable=True)  # none on applications before DealerCenter
    # Where the deal stands. Staff record this by hand; DealerCenter does not report back.
    dealercenter_status = db.Column(
        db.String(20), default='not_sent', server_default='not_sent', nullable=False, index=True)
    dealercenter_lender = db.Column(db.String(32), nullable=True)
    dealercenter_note = db.Column(db.String(500), nullable=True)
    dealercenter_updated_at = db.Column(db.DateTime, nullable=True)
    dealercenter_updated_by = db.Column(db.String(128), nullable=True)

    __table_args__ = {'sqlite_autoincrement': True}

    vehicle = db.relationship('Vehicle')
    events = db.relationship(
        'FinancingApplicationEvent', back_populates='application', cascade='all, delete-orphan',
        order_by='FinancingApplicationEvent.created_at.desc(), FinancingApplicationEvent.id.desc()',
    )

    STATUSES = {
        'not_sent': 'Not sent', 'sent': 'Sent to DealerCenter', 'credit_app': 'Credit app requested',
        'submitted': 'Submitted to lender', 'approved': 'Approved', 'conditional': 'Conditional approval',
        'declined': 'Declined', 'closed': 'Closed',
    }
    LENDER_STATUSES = ('submitted', 'approved', 'conditional', 'declined')  # these name a lender
    LENDERS = ('Westlake', 'Western Funding', 'Lendmark', 'Other')

    @property
    def status_label(self):
        return self.STATUSES.get(self.dealercenter_status, self.dealercenter_status)

    @property
    def status_badge(self):
        return {
            'approved': 'bg-success', 'conditional': 'bg-warning', 'declined': 'bg-danger',
            'sent': 'bg-info', 'credit_app': 'bg-info', 'submitted': 'bg-info',
        }.get(self.dealercenter_status, 'bg-secondary')


class FinancingApplicationEvent(db.Model):
    """One change to an application's DealerCenter status. Never holds applicant details."""
    __tablename__ = 'financing_application_events'

    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(
        db.Integer, db.ForeignKey('financing_applications.id', ondelete='CASCADE'),
        nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    author_name = db.Column(db.String(128), nullable=False)
    body = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    application = db.relationship('FinancingApplication', back_populates='events')


class ChatPresence(db.Model):
    __tablename__ = 'chat_presence'

    id = db.Column(db.String(36), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    auth_version = db.Column(db.String(32), nullable=False)
    last_seen_at = db.Column(db.DateTime, nullable=False, index=True)


class ChatConversation(db.Model):
    __tablename__ = 'chat_conversations'

    id = db.Column(db.String(36), primary_key=True)
    lead_id = db.Column(db.Integer, db.ForeignKey('leads.id', ondelete='SET NULL'), nullable=True)
    customer_name = db.Column(db.String(128), nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    closed_at = db.Column(db.DateTime, nullable=True, index=True)
    blocked_at = db.Column(db.DateTime, nullable=True)
    is_suspicious = db.Column(db.Boolean, default=False, nullable=False)
    last_message_id = db.Column(db.Integer, default=0, nullable=False)
    last_customer_message_id = db.Column(db.Integer, default=0, nullable=False)
    last_read_message_id = db.Column(db.Integer, default=0, nullable=False)
    lead = db.relationship('Lead', lazy='selectin')


class ChatMessage(db.Model):
    __tablename__ = 'chat_messages'
    __table_args__ = (
        db.UniqueConstraint('conversation_id', 'client_nonce', name='uq_chat_message_nonce'),
    )

    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(
        db.String(36), db.ForeignKey('chat_conversations.id', ondelete='CASCADE'),
        nullable=False, index=True,
    )
    client_nonce = db.Column(db.String(36), nullable=False)
    sender = db.Column(db.String(16), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    body = db.Column(db.String(5000), nullable=False)
    is_suspicious = db.Column(db.Boolean, default=False, nullable=False)
    spam_score = db.Column(db.Integer, default=0, nullable=False)
    spam_reasons = db.Column(db.String(512), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class PageView(db.Model):
    """First-party page view / session hit for admin analytics."""
    __tablename__ = 'page_views'

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    # Anonymous identity (client-generated UUIDs; no login required)
    visitor_id = db.Column(db.String(64), nullable=False, index=True)
    session_id = db.Column(db.String(64), nullable=False, index=True)

    # What was viewed
    path = db.Column(db.String(512), nullable=False, index=True)
    page_type = db.Column(db.String(64), nullable=True, index=True)
    page_title = db.Column(db.String(255), nullable=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=True, index=True)

    # Navigation / acquisition
    referrer = db.Column(db.String(512), nullable=True)
    referrer_host = db.Column(db.String(255), nullable=True, index=True)
    landing_path = db.Column(db.String(512), nullable=True)
    query_string = db.Column(db.String(512), nullable=True)
    utm_source = db.Column(db.String(128), nullable=True, index=True)
    utm_medium = db.Column(db.String(128), nullable=True)
    utm_campaign = db.Column(db.String(128), nullable=True, index=True)
    utm_term = db.Column(db.String(128), nullable=True)
    utm_content = db.Column(db.String(128), nullable=True)
    gclid = db.Column(db.String(255), nullable=True)
    fbclid = db.Column(db.String(255), nullable=True)

    # Client environment
    device_type = db.Column(db.String(32), nullable=True, index=True)  # desktop|mobile|tablet|bot
    browser = db.Column(db.String(64), nullable=True)
    os = db.Column(db.String(64), nullable=True)
    language = db.Column(db.String(32), nullable=True)
    screen_width = db.Column(db.Integer, nullable=True)
    screen_height = db.Column(db.Integer, nullable=True)
    timezone = db.Column(db.String(64), nullable=True)
    ip_hash = db.Column(db.String(64), nullable=True, index=True)
    user_agent = db.Column(db.String(512), nullable=True)

    # Engagement metrics (updated via heartbeat / exit beacon)
    duration_seconds = db.Column(db.Integer, default=0, nullable=False)
    scroll_depth_pct = db.Column(db.Integer, default=0, nullable=False)
    is_bounce = db.Column(db.Boolean, default=True, nullable=False)
    is_engaged = db.Column(db.Boolean, default=False, nullable=False)
    is_exit = db.Column(db.Boolean, default=False, nullable=False)
    heartbeat_count = db.Column(db.Integer, default=0, nullable=False)

    vehicle = db.relationship('Vehicle', backref=db.backref('page_views', lazy='dynamic'))

    def __repr__(self):
        return f'<PageView {self.path} @ {self.created_at}>'


class AnalyticsEvent(db.Model):
    """Discrete interest / engagement events (CTA, filter, gallery, lead, etc.)."""
    __tablename__ = 'analytics_events'

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)

    visitor_id = db.Column(db.String(64), nullable=False, index=True)
    session_id = db.Column(db.String(64), nullable=False, index=True)
    page_view_id = db.Column(db.Integer, db.ForeignKey('page_views.id'), nullable=True, index=True)

    event_name = db.Column(db.String(64), nullable=False, index=True)
    event_category = db.Column(db.String(64), nullable=True, index=True)
    label = db.Column(db.String(255), nullable=True)
    value = db.Column(db.Float, nullable=True)

    path = db.Column(db.String(512), nullable=True)
    page_type = db.Column(db.String(64), nullable=True, index=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=True, index=True)

    # Compact extra context (JSON string); keep small
    meta_json = db.Column(db.Text, nullable=True)

    page_view = db.relationship('PageView', backref=db.backref('events', lazy='dynamic'))
    vehicle = db.relationship('Vehicle', backref=db.backref('analytics_events', lazy='dynamic'))

    def __repr__(self):
        return f'<AnalyticsEvent {self.event_name}>'


class BlogPost(db.Model):
    """Buying guides / articles for long-tail organic content."""
    __tablename__ = 'blog_posts'

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    title = db.Column(db.String(200), nullable=False)
    slug = db.Column(db.String(220), unique=True, nullable=True, index=True)
    excerpt = db.Column(db.String(320), nullable=True)
    content = db.Column(db.Text, nullable=False)
    cover_image_url = db.Column(db.String(500), nullable=True)
    author_name = db.Column(db.String(128), nullable=True)
    is_published = db.Column(db.Boolean, default=False, nullable=False, index=True)
    published_at = db.Column(db.DateTime, nullable=True)
    seo_title = db.Column(db.String(160), nullable=True)
    seo_description = db.Column(db.String(320), nullable=True)

    def ensure_slug(self):
        if self.slug:
            return
        from app.utils import slugify
        base = slugify(self.title) or 'post'
        candidate = base
        i = 2
        while BlogPost.query.filter(BlogPost.slug == candidate, BlogPost.id != self.id).first():
            candidate = f"{base}-{i}"
            i += 1
        self.slug = candidate

    def __repr__(self):
        return f'<BlogPost {self.title}>'
