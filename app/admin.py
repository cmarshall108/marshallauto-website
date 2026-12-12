import copy
import json
import os
import base64
import binascii
import secrets
import calendar
import zipfile
from io import BytesIO
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps

from flask import (
    Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template,
    request, send_file, send_from_directory, session, url_for,
)
import pyotp
import qrcode
from cryptography.fernet import InvalidToken
from qrcode.image.svg import SvgPathImage
from flask_login import current_user, login_required, login_user, logout_user
from flask_wtf.csrf import generate_csrf
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import lazyload, selectinload

from app import db
from app.forms import (
    BlogPostForm, CarfaxReportForm, ChangePasswordForm, DealerTagForm, LoginForm,
    ProfileSetupForm, RebuildCostEntryForm, ReviewForm, SalesmanCreateForm,
    SalesmanEditForm, ServiceRecordForm, SiteSettingForm, TestDriveEditForm,
    TestDriveForm, TestDriveReturnForm, TwoFactorForm, TwoFactorRecoveryForm,
    VehicleAcquisitionCostForm, VehicleForm, VehicleSaleForm, VehicleSaleReceiptForm,
)
from app.models import (
    AnalyticsEvent, BlogPost, CarfaxReport, DealerTag, FinancingApplication, Lead, OutreachContact,
    PageView,
    Review, ServiceRecord, InventoryAlert, RebuildCostEntry, RebuildCostReceipt,
    SiteSetting, TestDrive, TestDriveReminderDismissal, User, Vehicle, VehicleHoldRequest, VehicleImage,
    VehicleImageHighlight, VehicleSaleDocument, VehicleSaleImage, VideoUploadJob, utcnow,
    VehicleSaleReceipt, VehicleSaleReceiptCharge,
)
from app.vehicle_costs import STANDARD_VEHICLE_FEES, STANDARD_VEHICLE_FEES_TOTAL
from app.financing import (
    FinancingEncryptionUnavailable, delete_application_record, load_encrypted_pdf,
    _send_textbelt_message, _textbelt_phone,
)
from app.shopper import dealership_now
from app.vehicle_sheet import vehicle_details_print_context
from app.coming_soon_stock_photos import (
    appearance_details, ensure_stock_photo_for_vehicle, stock_photo_filename,
)
from app.highlight_jobs import (
    enqueue_image_highlight_job, enqueue_vehicle_highlight_jobs, queue_stats,
)
from app.license_analysis import MAX_LICENSE_IMAGE_BYTES, analyze_license_image
from app.facebook_publish import (
    apply_publish_result, build_marketplace_draft, configuration_status,
    maybe_auto_post_vehicle, post_vehicle_to_page,
)
from app.indexnow import notify_blog as indexnow_notify_blog
from app.indexnow import notify_vehicle as indexnow_notify_vehicle
from app.indexnow import submit_urls as indexnow_submit_urls
from app.spam_filter import MANUAL_CLEAR_MARKER, MANUAL_SPAM_MARKER, rescan_leads
from app.mvr_forms import (
    blank_form_image, build_overlay_pdf,
    default_overlay_values, download_name, normalize_reconstructed,
    overlay_fields, parse_overlay_submission,
)
from app import buyers_guide_form
from app.pricing import government_fees, money, split_otd_sale_price
from app.marketplace_import import (
    MarketplaceError, attach_import, discard_photos, fetch_listing,
    photo_thumbnail, photo_token, preview_token, read_preview, stage_photos,
)
from app.utils import (
    MAX_PRIVATE_IMAGE_BYTES, client_ip, delete_license_image, delete_local_video_file,
    delete_receipt_image, format_currency, format_phone_number, is_safe_redirect,
    rate_limit_exceeded, save_license_image_data_url,
    save_sale_document_data_url, save_uploaded_image, save_uploaded_license_image,
    save_uploaded_pdf, save_uploaded_receipt_image, save_uploaded_sale_document,
    delete_sale_document, sanitize_blog_html,
)
from app.video_jobs import (
    VideoUploadError, cancel_video_jobs, discard_staged_video, stage_video_upload,
)
from app.vehicle_catalog import build_vehicle_catalog, suggest_field
from app.vin_decode import (
    apply_nhtsa_safety_ratings_to_vehicle, collect_grok_photo_annotations, decode_vin,
    merge_grok_photo_annotations, normalize_vin,
)
from app.two_factor import (
    consume_code, decrypt_secret, encrypt_secret, mark_session_verified, pending_user,
    provisioning_uri, record_failure, replace_recovery_codes, requires_two_factor,
    start_challenge,
)

admin_bp = Blueprint('admin', __name__, template_folder='templates/admin')

_ONBOARDING_EXEMPT_ENDPOINTS = frozenset({
    'admin.login', 'admin.logout', 'admin.profile_setup',
    'admin.two_factor_setup', 'admin.two_factor_qr', 'admin.two_factor_verify',
    'admin.two_factor_recovery', 'admin.mobile_session', 'admin.mobile_logout',
})


@admin_bp.before_request
def _enforce_staff_onboarding():
    """Require authentication across admin routes and enforce salesman onboarding."""
    public_auth_endpoints = {
        'admin.login', 'admin.two_factor_setup',
        'admin.two_factor_qr', 'admin.two_factor_verify', 'admin.mobile_session',
    }
    if request.endpoint not in public_auth_endpoints and (
        not current_user.is_authenticated or not current_user.is_active
    ):
        if request.endpoint == 'admin.dashboard_data' or request.path.startswith('/admin/mobile/'):
            return jsonify(error='Authentication required.'), 401
        return redirect(url_for('admin.login', next=request.path))
    if request.endpoint in _ONBOARDING_EXEMPT_ENDPOINTS:
        return None
    if (
        current_user.is_authenticated
        and current_user.is_active
        and current_user.needs_onboarding
    ):
        if request.endpoint == 'admin.dashboard_data' or request.path.startswith('/admin/mobile/'):
            return jsonify(error='Complete staff profile setup before continuing.'), 403
        return redirect(url_for('admin.profile_setup', next=request.full_path if request.method == 'GET' else None))
    return None


@admin_bp.after_request
def _admin_no_index(response):
    """Keep admin pages out of search results even if a URL is discovered/linked."""
    response.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response.headers['Cache-Control'] = 'private, no-store'
    if request.endpoint in (
        'admin.two_factor_setup', 'admin.two_factor_qr', 'admin.two_factor_verify',
        'admin.two_factor_recovery',
    ):
        # same-origin: keep setup URLs out of third-party referrers, but still send
        # Referer on same-origin POSTs. Flask-WTF SSL-strict CSRF rejects missing
        # Referer on HTTPS, so no-referrer breaks authenticator setup/verify submits.
        response.headers['Referrer-Policy'] = 'same-origin'
        response.headers['X-Frame-Options'] = 'DENY'
    return response


def admin_required(f):
    """Decorator requiring an authenticated active staff user (admin or salesman)."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_active:
            return redirect(url_for('admin.login', next=request.path))
        if current_user.needs_onboarding and request.endpoint not in (
            'admin.profile_setup', 'admin.logout',
        ):
            return redirect(url_for('admin.profile_setup', next=request.path))
        return f(*args, **kwargs)
    return decorated_function


def admin_role_required(f):
    """Decorator requiring the admin role (not salesman)."""
    @wraps(f)
    @admin_required
    def decorated_function(*args, **kwargs):
        if not current_user.is_admin:
            flash('Only administrators can access that page.', 'warning')
            return redirect(url_for('admin.dashboard'))
        return f(*args, **kwargs)
    return decorated_function


def _vehicle_choices():
    return [
        (v.id, v.title)
        for v in Vehicle.query.order_by(Vehicle.year.desc(), Vehicle.make).all()
    ]


def _dealer_tag_choices():
    """Active dealer tags plus signed-in user label for quick-select lists."""
    names = DealerTag.active_names()
    if current_user.is_authenticated:
        label = current_user.salesperson_label
        if label and label not in names:
            names = [label] + names
    return names


def _prefill_salesperson(form):
    """Prefill salesperson from the signed-in staff profile when empty."""
    if getattr(form, 'salesperson', None) is None:
        return
    if form.salesperson.data:
        return
    if current_user.is_authenticated:
        label = current_user.salesperson_label
        if label:
            form.salesperson.data = label


def _post_login_destination(user, next_page=None):
    if user.needs_onboarding:
        return url_for('admin.profile_setup', next=next_page if is_safe_redirect(next_page) else None)
    if next_page and is_safe_redirect(next_page):
        return next_page
    return url_for('admin.dashboard')


@admin_bp.get('/mobile/session')
def mobile_session():
    return jsonify(
        csrf_token=generate_csrf(),
        authenticated=current_user.is_authenticated,
        needs_onboarding=bool(current_user.is_authenticated and current_user.needs_onboarding),
    )


@admin_bp.post('/mobile/login')
@admin_bp.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        if request.is_json:
            return jsonify(state='onboarding' if current_user.needs_onboarding else 'authenticated')
        return redirect(url_for('admin.dashboard'))
    session.pop('admin_2fa_pending', None)

    form = LoginForm()
    if form.validate_on_submit():
        if rate_limit_exceeded(
            f"login:{client_ip()}",
            current_app.config.get('LOGIN_RATE_LIMIT', 10),
            current_app.config.get('LOGIN_RATE_WINDOW', 300),
        ):
            if request.is_json:
                return jsonify(error='Too many login attempts. Please try again later.'), 429
            flash('Too many login attempts. Please try again later.', 'danger')
            return render_template('admin/login.html', form=form), 429

        username = form.username.data.strip()
        user = User.query.filter_by(username=username).first()

        # Per-account lockout — protects a known/guessed username even if an
        # attacker spreads attempts across many IPs (the per-IP limit above won't catch that).
        if user and user.is_locked:
            current_app.logger.warning('Admin login blocked (account locked): %s from %s', username, client_ip())
            if request.is_json:
                return jsonify(error='This account is temporarily locked. Try again later.'), 429
            flash('This account is temporarily locked due to repeated failed logins. Please try again later.', 'danger')
            return render_template('admin/login.html', form=form), 429

        if user and user.is_active and user.check_password(form.password.data):
            next_page = request.args.get('next') or request.form.get('next')
            next_page = next_page if is_safe_redirect(next_page) else None
            if requires_two_factor(user):
                if not user.auth_version:
                    user.auth_version = secrets.token_hex(16)
                    db.session.commit()
                start_challenge(user, next_page)
                if request.is_json:
                    return jsonify(state='verify' if user.totp_enabled else 'enroll')
                if user.totp_enabled:
                    return redirect(url_for('admin.two_factor_verify'))
                return redirect(url_for('admin.two_factor_setup'))
            session.clear()
            user.register_successful_login(client_ip())
            db.session.commit()
            current_app.logger.info('Admin login succeeded: %s from %s', username, client_ip())
            login_user(user, remember=bool(form.remember.data))
            if request.is_json:
                return jsonify(state='onboarding' if user.needs_onboarding else 'authenticated')
            return redirect(_post_login_destination(user, next_page))

        if user:
            record_failure(user)
        current_app.logger.warning('Failed admin login attempt: %s from %s', username, client_ip())
        if request.is_json:
            return jsonify(error='Invalid username or password.'), 401
        flash('Invalid username or password.', 'danger')
    if request.is_json:
        return jsonify(error='Enter a valid username and password.'), 400
    return render_template('admin/login.html', form=form)


def _two_factor_expired():
    session.pop('admin_2fa_pending', None)
    if request.is_json:
        return jsonify(error='Verification expired or the account is unavailable. Sign in again.'), 401
    flash('Sign in with your password again. Verification expired or the account is unavailable.', 'warning')
    return redirect(url_for('admin.login'))


def _two_factor_storage_error():
    db.session.rollback()
    current_app.logger.error('Admin 2FA secret could not be decrypted; server-owner recovery required.')
    if request.is_json:
        return jsonify(error='Two-factor configuration is unavailable. Contact the server owner.'), 503
    flash('Two-factor configuration is unavailable. Contact the server owner; login is blocked.', 'danger')
    return render_template('admin/two_factor.html', form=None, mode='unavailable'), 503


def _finish_two_factor_login(user):
    next_page = session.get('admin_2fa_pending', {}).get('next')
    session.clear()
    user.register_successful_login(client_ip())
    db.session.commit()
    login_user(user, remember=False)
    mark_session_verified(user)
    current_app.logger.info('Admin two-factor login succeeded for user %s', user.id)
    return _post_login_destination(user, next_page)


@admin_bp.post('/mobile/verify')
@admin_bp.route('/login/verify', methods=['GET', 'POST'])
def two_factor_verify():
    user = pending_user()
    if not user or not requires_two_factor(user):
        return _two_factor_expired()
    if not user.totp_enabled:
        if request.is_json:
            return jsonify(state='enroll')
        return redirect(url_for('admin.two_factor_setup'))
    form = TwoFactorForm()
    if form.validate_on_submit():
        try:
            accepted = consume_code(user, form.code.data)
        except InvalidToken:
            return _two_factor_storage_error()
        if accepted:
            db.session.refresh(user)
            destination = _finish_two_factor_login(user)
            if request.is_json:
                return jsonify(state='onboarding' if user.needs_onboarding else 'authenticated')
            return redirect(destination)
        db.session.rollback()
        record_failure(user)
        if request.is_json:
            if user.is_locked:
                return _two_factor_expired()
            return jsonify(error='Invalid or already-used code.'), 401
        flash('Invalid or already-used code. Try a new authenticator code or an unused recovery code.', 'danger')
        if user.is_locked:
            return _two_factor_expired()
    if request.is_json:
        return jsonify(error='Enter an authenticator or recovery code.'), 400
    return render_template('admin/two_factor.html', form=form, mode='verify')


@admin_bp.post('/mobile/logout')
def mobile_logout():
    if current_user.is_authenticated:
        from app.models import ChatPresence
        ChatPresence.query.filter_by(user_id=current_user.id).delete()
        db.session.commit()
        logout_user()
    session.clear()
    session['_remember'] = 'clear'
    return jsonify(state='signed_out')


@admin_bp.route('/login/setup', methods=['GET', 'POST'])
def two_factor_setup():
    user = pending_user()
    if not user or not requires_two_factor(user):
        return _two_factor_expired()
    if user.totp_enabled:
        return redirect(url_for('admin.two_factor_verify'))
    if not user.totp_secret_encrypted:
        encrypted = encrypt_secret(pyotp.random_base32())
        User.query.filter_by(id=user.id, totp_secret_encrypted=None, totp_enabled=False).update({
            User.totp_secret_encrypted: encrypted,
        }, synchronize_session=False)
        db.session.commit()
        db.session.refresh(user)
        if user.totp_enabled:
            return redirect(url_for('admin.two_factor_verify'))
    form = TwoFactorForm()
    try:
        secret = decrypt_secret(user.totp_secret_encrypted)
        if form.validate_on_submit():
            if consume_code(user, form.code.data, enrollment=True):
                db.session.refresh(user)
                codes = replace_recovery_codes(user)
                destination = _finish_two_factor_login(user)
                return render_template(
                    'admin/two_factor_codes.html', codes=codes, destination=destination,
                )
            db.session.rollback()
            record_failure(user)
            flash('Invalid or already-used authenticator code. Setup is not complete.', 'danger')
            if user.is_locked:
                return _two_factor_expired()
    except InvalidToken:
        return _two_factor_storage_error()
    return render_template('admin/two_factor.html', form=form, mode='setup', secret=secret)


@admin_bp.get('/login/setup/qr')
def two_factor_qr():
    user = pending_user()
    if not user or not requires_two_factor(user) or user.totp_enabled or not user.totp_secret_encrypted:
        abort(403)
    try:
        uri = provisioning_uri(user)
    except InvalidToken:
        return _two_factor_storage_error()
    output = BytesIO()
    qrcode.make(uri, image_factory=SvgPathImage).save(output)
    return Response(output.getvalue(), mimetype='image/svg+xml')


@admin_bp.route('/settings/two-factor', methods=['GET', 'POST'])
@admin_required
def two_factor_recovery():
    if not requires_two_factor(current_user):
        flash('Enable two-factor authentication in Settings before managing recovery codes.', 'warning')
        return redirect(url_for('admin.settings'))
    form = TwoFactorRecoveryForm()
    if not current_user.totp_enabled:
        flash('Sign in again to complete required authenticator setup.', 'warning')
        return redirect(url_for('admin.logout'))
    if current_user.is_locked:
        flash('This account is temporarily locked. Try again later.', 'danger')
        return render_template('admin/two_factor_recovery.html', form=form), 429
    if form.validate_on_submit():
        try:
            accepted = (
                current_user.check_password(form.password.data)
                and consume_code(current_user, form.code.data)
            )
        except InvalidToken:
            return _two_factor_storage_error()
        if accepted:
            db.session.refresh(current_user._get_current_object())
            codes = replace_recovery_codes(current_user)
            db.session.commit()
            mark_session_verified(current_user)
            current_app.logger.info('Admin recovery codes replaced for user %s', current_user.id)
            return render_template(
                'admin/two_factor_codes.html', codes=codes, destination=url_for('admin.settings'),
            )
        db.session.rollback()
        record_failure(current_user._get_current_object())
        flash('Incorrect password or invalid/already-used verification code.', 'danger')
    return render_template('admin/two_factor_recovery.html', form=form)


@admin_bp.route('/logout')
@login_required
def logout():
    if current_user.is_authenticated:
        from app.models import ChatPresence
        ChatPresence.query.filter_by(user_id=current_user.id).delete()
        db.session.commit()
    logout_user()
    session.clear()
    session['_remember'] = 'clear'
    flash('You have been logged out.', 'info')
    return redirect(url_for('admin.login'))


@admin_bp.route('/profile/setup', methods=['GET', 'POST'])
@login_required
def profile_setup():
    """First-login onboarding: collect salesman info and replace temporary password."""
    if not current_user.needs_onboarding and request.method == 'GET':
        next_page = request.args.get('next')
        return redirect(next_page if is_safe_redirect(next_page) else url_for('admin.dashboard'))

    form = ProfileSetupForm(obj=current_user)
    require_password = bool(current_user.must_change_password)
    if form.validate_on_submit():
        if require_password and not (form.new_password.data or '').strip():
            form.new_password.errors.append('Choose a new password to replace the temporary one.')
            return render_template(
                'admin/profile_setup.html', form=form, require_password=require_password,
            ), 422
        if form.new_password.data:
            if form.new_password.data != form.confirm_password.data:
                form.confirm_password.errors.append('Passwords must match.')
                return render_template(
                    'admin/profile_setup.html', form=form, require_password=require_password,
                ), 422
            current_user.set_password(form.new_password.data)
            current_user.must_change_password = False
            mark_session_verified(current_user)
        current_user.full_name = form.full_name.data.strip()
        current_user.email = form.email.data.strip()
        current_user.phone = format_phone_number(form.phone.data)
        current_user.dealer_tag = form.dealer_tag.data.strip()
        current_user.profile_complete = True
        DealerTag.upsert_for_user(current_user)
        db.session.commit()
        flash('Profile saved. Welcome aboard.', 'success')
        next_page = request.args.get('next') or request.form.get('next')
        return redirect(next_page if is_safe_redirect(next_page) else url_for('admin.dashboard'))

    if request.method == 'GET':
        if not form.dealer_tag.data and current_user.full_name:
            form.dealer_tag.data = current_user.full_name
        if not form.full_name.data and current_user.dealer_tag:
            form.full_name.data = current_user.dealer_tag

    return render_template(
        'admin/profile_setup.html', form=form, require_password=require_password,
    )


@admin_bp.route('/')
@admin_bp.route('/dashboard')
@admin_required
def dashboard():
    from app.admin_tools import follow_ups_due, search_health_summary, undecided_holidays

    today = dealership_now().replace(hour=0, minute=0, second=0, microsecond=0)
    unread_leads = (
        Lead.query.filter_by(is_spam=False, is_read=False)
        .order_by(Lead.created_at.asc(), Lead.id.asc())
        .limit(6).all()
    )
    appointments = (
        TestDrive.query.options(selectinload(TestDrive.vehicle))
        .filter(
            TestDrive.status.in_(('requested', 'confirmed')),
            TestDrive.scheduled_at >= today,
            TestDrive.scheduled_at < today + timedelta(days=2),
        )
        .order_by(TestDrive.scheduled_at.asc(), TestDrive.id.asc()).all()
    )
    cars_out = (
        TestDrive.query.options(selectinload(TestDrive.vehicle)).filter_by(status='out')
        .order_by(TestDrive.started_at.asc(), TestDrive.id.asc()).limit(6).all()
    )
    pending_holds = (
        VehicleHoldRequest.query.filter_by(status='requested')
        .order_by(VehicleHoldRequest.created_at.asc(), VehicleHoldRequest.id.asc())
    )
    return render_template(
        'admin/dashboard.html',
        now=utcnow(), today=today, unread_leads=unread_leads,
        follow_ups=follow_ups_due(10), holidays=undecided_holidays(), search_health=search_health_summary(),
        appointments=appointments, cars_out=cars_out,
        pending_holds=pending_holds.limit(6).all(), pending_hold_count=pending_holds.count(),
        recent_financing=_financing_application_page(page=1, per_page=5),
        **_dashboard_context(),
    )


@admin_bp.get('/sales-priorities')
@admin_required
def sales_priorities():
    now = utcnow()
    unread_leads = (
        Lead.query.options(lazyload('*'))
        .filter_by(is_spam=False, is_read=False)
        .order_by(Lead.created_at.asc(), Lead.id.asc())
        .limit(10).all()
    )
    public_inventory = Vehicle.query.options(lazyload('*')).filter_by(
        status='available', is_coming_soon=False,
    )
    aging = (
        public_inventory.filter(Vehicle.created_at <= now - timedelta(days=60))
        .order_by(Vehicle.created_at.asc(), Vehicle.id.asc())
        .limit(10).all()
    )
    def missing(field):
        return func.trim(func.coalesce(field, ''), ' \t\n\r') == ''

    quality_page = (
        public_inventory.filter(or_(
            ~Vehicle.images.any(),
            missing(Vehicle.description),
            missing(Vehicle.body_style),
            missing(Vehicle.engine),
            missing(Vehicle.transmission),
        ))
        .order_by(Vehicle.created_at.asc(), Vehicle.id.asc())
        .paginate(page=max(request.args.get('page', 1, type=int) or 1, 1),
                  per_page=25, error_out=False)
    )
    if quality_page.page > 1 and quality_page.page > quality_page.pages:
        abort(404)
    quality_rows = []
    image_ids = {
        row[0] for row in db.session.query(VehicleImage.vehicle_id).filter(
            VehicleImage.vehicle_id.in_([vehicle.id for vehicle in quality_page.items])
        ).distinct()
    }
    for vehicle in quality_page.items:
        issues = []
        if vehicle.id not in image_ids:
            issues.append('No photos')
        for field, label in (
            ('description', 'Description'), ('body_style', 'Body style'),
            ('engine', 'Engine'), ('transmission', 'Transmission'),
        ):
            if not (getattr(vehicle, field) or '').strip(' \t\n\r'):
                issues.append(label)
        quality_rows.append((vehicle, issues))
    return render_template(
        'admin/sales_priorities.html', unread_leads=unread_leads,
        aging=aging, quality_page=quality_page, quality_rows=quality_rows, now=now,
    )


def _dashboard_context():
    stats = {
        'total_vehicles': Vehicle.query.count(),
        'available_vehicles': Vehicle.query.filter_by(
            status='available', is_coming_soon=False,
        ).count(),
        'sold_vehicles': Vehicle.query.filter_by(status='sold').count(),
        'pending_leads': Lead.query.filter_by(is_read=False, is_spam=False).count(),
        'total_leads': Lead.query.filter(Lead.is_spam.is_(False)).count(),
        'service_records': ServiceRecord.query.count(),
        'carfax_reports': CarfaxReport.query.count(),
        'active_test_drives': TestDrive.query.filter_by(status='out').count(),
    }
    recent_leads = (
        Lead.query.filter(Lead.is_spam.is_(False))
        .order_by(Lead.created_at.desc())
        .limit(10)
        .all()
    )
    avg_rating = (
        Review.query.filter_by(is_approved=True)
        .with_entities(func.avg(Review.rating))
        .scalar()
    )
    review_count = Review.query.filter_by(is_approved=True).count()
    stats['avg_rating'] = round(avg_rating, 2) if avg_rating else None
    stats['review_count'] = review_count

    since_30d = utcnow() - timedelta(days=30)
    top_searches = (
        db.session.query(AnalyticsEvent.label, func.count(AnalyticsEvent.id).label('cnt'))
        .filter(
            AnalyticsEvent.event_name == 'search',
            AnalyticsEvent.created_at >= since_30d,
            AnalyticsEvent.label.isnot(None),
            AnalyticsEvent.label != '',
        )
        .group_by(AnalyticsEvent.label)
        .order_by(func.count(AnalyticsEvent.id).desc())
        .limit(5)
        .all()
    )
    top_vehicle_rows = (
        db.session.query(PageView.vehicle_id, func.count(PageView.id).label('cnt'))
        .filter(
            PageView.page_type == 'vehicle_detail',
            PageView.vehicle_id.isnot(None),
            PageView.created_at >= since_30d,
        )
        .group_by(PageView.vehicle_id)
        .order_by(func.count(PageView.id).desc())
        .limit(5)
        .all()
    )
    vehicles_by_id = {
        v.id: v for v in Vehicle.query.filter(
            Vehicle.id.in_([r.vehicle_id for r in top_vehicle_rows])
        ).all()
    } if top_vehicle_rows else {}
    most_viewed_vehicles = [
        {'vehicle': vehicles_by_id.get(r.vehicle_id), 'views': r.cnt}
        for r in top_vehicle_rows if vehicles_by_id.get(r.vehicle_id)
    ]

    from app.financials import build_financial_summary
    financials = build_financial_summary()
    # Same count the Financials page shows for the current month.
    stats['sold_this_month'] = (financials['current'] or {}).get('units', 0)
    oldest = (
        Vehicle.query.options(lazyload('*'))
        .filter_by(status='available', is_coming_soon=False)
        .order_by(Vehicle.created_at.asc(), Vehicle.id.asc()).first()
    )
    stats['oldest_days_on_lot'] = oldest.days_on_lot if oldest else None

    return {
        'stats': stats,
        'oldest_vehicle': oldest,
        'recent_leads': recent_leads,
        'top_searches': top_searches,
        'most_viewed_vehicles': most_viewed_vehicles,
        'financials': financials,
    }


@admin_bp.get('/dashboard/data')
@admin_required
def dashboard_data():
    data = _dashboard_context()
    return jsonify(
        stats=data['stats'],
        recent_leads=[{
            'created_at': lead.created_at.isoformat(),
            'name': lead.name,
            'email': lead.email,
            'phone': lead.phone,
            'vehicle': lead.vehicle.title if lead.vehicle else None,
            'is_read': lead.is_read,
        } for lead in data['recent_leads']],
        top_searches=[{'label': label, 'count': count} for label, count in data['top_searches']],
        most_viewed_vehicles=[{
            'title': row['vehicle'].title,
            'views': row['views'],
        } for row in data['most_viewed_vehicles']],
        financials=data['financials'],
    )


# ------------------------------ REVIEWS ------------------------------

@admin_bp.route('/reviews')
@login_required
def reviews():
    from app.google_reviews import google_reviews_summary

    page = request.args.get('page', 1, type=int)
    pagination = Review.query.order_by(Review.created_at.desc()).paginate(
        page=page, per_page=25, error_out=False)
    return render_template(
        'admin/reviews.html',
        pagination=pagination,
        google_reviews=google_reviews_summary(limit=3),
    )


@admin_bp.route('/reviews/sync-google', methods=['POST'])
@login_required
def reviews_sync_google():
    from app.google_reviews import sync_google_reviews_from_places

    try:
        result = sync_google_reviews_from_places()
    except RuntimeError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('admin.reviews'))
    flash(
        f"Google reviews synced ({result.get('imported_or_updated', 0)} new/updated). "
        f"Rating {result.get('rating') or '—'} · "
        f"{result.get('count') if result.get('count') is not None else '—'} total on Google.",
        'success',
    )
    return redirect(url_for('admin.reviews'))


@admin_bp.route('/reviews/new', methods=['GET', 'POST'])
@login_required
def review_new():
    form = ReviewForm()
    if form.validate_on_submit():
        review = Review(
            author_name=form.author_name.data.strip(),
            rating=form.rating.data,
            title=(form.title.data or '').strip() or None,
            content=form.body.data.strip(),
            source=(form.source.data or '').strip() or None,
            source_url=(form.source_url.data or '').strip() or None,
            is_approved=bool(form.is_approved.data),
            is_featured=bool(form.is_featured.data),
        )
        db.session.add(review)
        db.session.commit()
        flash('Review added.', 'success')
        return redirect(url_for('admin.reviews'))
    return render_template('admin/review_form.html', form=form, title='Add Review')


@admin_bp.route('/reviews/<int:id>/edit', methods=['GET', 'POST'])
@login_required
def review_edit(id):
    review = db.session.get(Review, id) or abort(404)
    form = ReviewForm(obj=review)
    if request.method == 'GET':
        form.body.data = review.content
        form.is_featured.data = review.is_featured
    if form.validate_on_submit():
        review.author_name = form.author_name.data.strip()
        review.rating = form.rating.data
        review.title = (form.title.data or '').strip() or None
        review.content = form.body.data.strip()
        review.source = (form.source.data or '').strip() or None
        review.source_url = (form.source_url.data or '').strip() or None
        review.is_approved = bool(form.is_approved.data)
        review.is_featured = bool(form.is_featured.data)
        db.session.commit()
        flash('Review updated.', 'success')
        return redirect(url_for('admin.reviews'))
    return render_template('admin/review_form.html', form=form, review=review, title='Edit Review')


@admin_bp.route('/reviews/<int:id>/toggle-approval', methods=['POST'])
@login_required
def review_toggle_approval(id):
    review = db.session.get(Review, id) or abort(404)
    review.is_approved = not review.is_approved
    db.session.commit()
    flash('Review approval toggled.', 'success')
    return redirect(url_for('admin.reviews'))


@admin_bp.route('/reviews/<int:id>/delete', methods=['POST'])
@login_required
def review_delete(id):
    review = db.session.get(Review, id) or abort(404)
    db.session.delete(review)
    db.session.commit()
    flash('Review deleted.', 'success')
    return redirect(url_for('admin.reviews'))


# ------------------------------ BLOG ------------------------------

@admin_bp.route('/blog')
@admin_role_required
def blog_posts():
    page = request.args.get('page', 1, type=int)
    pagination = BlogPost.query.order_by(BlogPost.created_at.desc()).paginate(
        page=page, per_page=25, error_out=False)
    return render_template('admin/blog_posts.html', pagination=pagination)


@admin_bp.route('/blog/new', methods=['GET', 'POST'])
@admin_role_required
def blog_post_new():
    form = BlogPostForm()
    if form.validate_on_submit():
        post = BlogPost(
            title=form.title.data.strip(),
            excerpt=(form.excerpt.data or '').strip() or None,
            content=sanitize_blog_html(form.content.data),
            cover_image_url=(form.cover_image_url.data or '').strip() or None,
            author_name=(form.author_name.data or '').strip() or None,
            is_published=bool(form.is_published.data),
            seo_title=(form.seo_title.data or '').strip() or None,
            seo_description=(form.seo_description.data or '').strip() or None,
        )
        if post.is_published:
            post.published_at = utcnow()
        db.session.add(post)
        db.session.flush()
        post.ensure_slug()
        db.session.commit()
        if post.is_published:
            indexnow_notify_blog(post, reason='blog-create')
        flash('Blog post added.', 'success')
        return redirect(url_for('admin.blog_posts'))
    return render_template('admin/blog_post_form.html', form=form, title='Add Blog Post')


@admin_bp.route('/blog/<int:id>/edit', methods=['GET', 'POST'])
@admin_role_required
def blog_post_edit(id):
    post = db.session.get(BlogPost, id) or abort(404)
    form = BlogPostForm(obj=post)
    if form.validate_on_submit():
        was_published = post.is_published
        post.title = form.title.data.strip()
        post.excerpt = (form.excerpt.data or '').strip() or None
        post.content = sanitize_blog_html(form.content.data)
        post.cover_image_url = (form.cover_image_url.data or '').strip() or None
        post.author_name = (form.author_name.data or '').strip() or None
        post.is_published = bool(form.is_published.data)
        post.seo_title = (form.seo_title.data or '').strip() or None
        post.seo_description = (form.seo_description.data or '').strip() or None
        if post.is_published and not was_published:
            post.published_at = utcnow()
        db.session.commit()
        if post.is_published or was_published:
            indexnow_notify_blog(post, reason='blog-update')
        flash('Blog post updated.', 'success')
        return redirect(url_for('admin.blog_posts'))
    return render_template('admin/blog_post_form.html', form=form, post=post, title='Edit Blog Post')


@admin_bp.route('/blog/<int:id>/delete', methods=['POST'])
@admin_role_required
def blog_post_delete(id):
    post = db.session.get(BlogPost, id) or abort(404)
    stale_urls = []
    if post.slug:
        stale_urls.append(url_for('main.blog_post_detail', slug=post.slug, _external=True))
    stale_urls.append(url_for('main.blog_list', _external=True))
    db.session.delete(post)
    db.session.commit()
    indexnow_submit_urls(stale_urls, reason='blog-delete')
    flash('Blog post deleted.', 'success')
    return redirect(url_for('admin.blog_posts'))


# ------------------------------ VEHICLES ------------------------------

def _financing_application_page(page, per_page, status=''):
    query = FinancingApplication.query
    if status:
        query = query.filter_by(dealercenter_status=status)
    return (
        query
        .options(selectinload(FinancingApplication.vehicle))
        .order_by(FinancingApplication.submitted_at.desc(), FinancingApplication.id.desc())
        .paginate(page=page, per_page=per_page, error_out=False)
    )


@admin_bp.get('/financing-applications')
@admin_required
def financing_applications():
    page = request.args.get('page', 1, type=int)
    status = request.args.get('status') or ''
    if status not in FinancingApplication.STATUSES:
        status = ''
    return render_template(
        'admin/financing_applications.html',
        pagination=_financing_application_page(page=page, per_page=25, status=status),
        status=status, statuses=FinancingApplication.STATUSES,
    )


@admin_bp.get('/api/financing-applications/notifications')
@admin_required
def financing_application_notifications():
    raw_after = request.args.get('after')
    if raw_after is None:
        after = None
    elif raw_after.isascii() and raw_after.isdigit() and len(raw_after) <= 19:
        after = int(raw_after)
    else:
        return jsonify(success=False, message='Invalid notification cursor.'), 400
    if after is not None and after > 9223372036854775807:
        return jsonify(success=False, message='Invalid notification cursor.'), 400

    latest_id = db.session.query(
        func.max(FinancingApplication.id),
    ).scalar() or 0
    applications = []
    if after is not None:
        rows = FinancingApplication.query.options(
            selectinload(FinancingApplication.vehicle),
        ).filter(
            FinancingApplication.id > after,
        ).order_by(FinancingApplication.id).limit(50).all()
        applications = [
            {
                'id': row.id,
                'vehicle': row.vehicle.title if row.vehicle else 'an inventory vehicle',
            }
            for row in rows
        ]
    return jsonify(success=True, latest_id=latest_id, applications=applications)


@admin_bp.get('/financing-applications/<int:application_id>/download')
@admin_required
def financing_application_download(application_id):
    application = db.get_or_404(FinancingApplication, application_id)
    try:
        pdf_bytes = load_encrypted_pdf(application.encrypted_pdf_filename)
    except FinancingEncryptionUnavailable:
        current_app.logger.error(
            'Financing application %s could not be decrypted; check the configured key.',
            application.id,
        )
        abort(503)
    except InvalidToken:
        current_app.logger.error(
            'Financing application %s failed encrypted-file authentication.',
            application.id,
        )
        abort(503)
    except FileNotFoundError:
        current_app.logger.warning(
            'Financing application %s has no encrypted PDF file.',
            application.id,
        )
        abort(404)
    current_app.logger.info(
        'Staff user %s downloaded financing application %s.',
        current_user.id, application.id,
    )
    return send_file(
        BytesIO(pdf_bytes),
        mimetype='application/pdf',
        as_attachment=True,
        download_name=f'lendmark-application-{application.id}.pdf',
        conditional=False,
    )


@admin_bp.post('/financing-applications/<int:application_id>/delete')
@admin_role_required
def financing_application_delete(application_id):
    application = db.get_or_404(FinancingApplication, application_id)
    application_id = application.id
    delete_application_record(application)
    current_app.logger.info(
        'Administrator %s deleted financing application %s.',
        current_user.id, application_id,
    )
    flash('Financing application and its encrypted PDF were deleted.', 'success')
    return redirect(url_for('admin.financing_applications'))


@admin_bp.route('/vehicles')
@login_required
def vehicles():
    pagination, status = _vehicle_page()
    return render_template('admin/vehicles.html', pagination=pagination, status=status)


def _vehicle_page():
    page = request.args.get('page', 1, type=int)
    status = request.args.get('status', '')
    query = Vehicle.query.options(selectinload(Vehicle.images))
    if status == 'coming_soon':
        query = query.filter_by(status='available', is_coming_soon=True)
    elif status:
        query = query.filter_by(status=status)
    pagination = query.order_by(Vehicle.created_at.desc()).paginate(
        page=page, per_page=20, error_out=False)
    return pagination, status


@admin_bp.get('/mobile/vehicles')
@admin_required
def mobile_vehicles():
    pagination, _ = _vehicle_page()
    return jsonify(
        items=[{
            'id': vehicle.id, 'title': vehicle.title, 'vin': vehicle.vin,
            'stock_number': vehicle.stock_number, 'price': str(vehicle.display_price),
            'mileage': vehicle.mileage, 'status': vehicle.status,
            'is_coming_soon': vehicle.is_coming_soon,
            'created_at': vehicle.created_at.isoformat(),
        } for vehicle in pagination.items],
        page=pagination.page, pages=pagination.pages, has_next=pagination.has_next,
    )


@admin_bp.get('/vehicles/<int:id>/details-print')
@login_required
def vehicle_details_print(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    return render_template(
        'vehicle_details_print.html',
        **vehicle_details_print_context(
            vehicle,
            back_url=url_for('admin.vehicle_edit', id=vehicle.id),
        ),
    )


@admin_bp.get('/vehicles/<int:id>/qr-print')
@login_required
def vehicle_qr_print(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    public_path = url_for('main.vehicle_qr_scan', slug=vehicle.slug)
    public_url = f"{current_app.config['SITE_URL'].rstrip('/')}{public_path}"

    qr_image = qrcode.make(public_url, image_factory=SvgPathImage)
    qr_output = BytesIO()
    qr_image.save(qr_output)
    qr_code = base64.b64encode(qr_output.getvalue()).decode('ascii')

    return render_template(
        'admin/vehicle_qr_print.html',
        vehicle=vehicle,
        public_url=public_url,
        qr_code=qr_code,
    )


@admin_bp.get('/vehicles/<int:id>/hold-deposit')
@login_required
def vehicle_hold_deposit(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    asking = vehicle.display_price
    return render_template(
        'admin/hold_deposit_print.html',
        vehicle=vehicle,
        asking_price=format_currency(asking) if asking is not None else '',
        dealer_name=current_app.config['BUSINESS_NAME'],
        dealer_address=(
            f"{current_app.config['BUSINESS_ADDRESS']}, "
            f"{current_app.config['BUSINESS_CITY']}, "
            f"{current_app.config['BUSINESS_STATE']} "
            f"{current_app.config['BUSINESS_ZIP']}"
        ),
        dealer_phone=current_app.config['BUSINESS_PHONE'],
        dealer_email=current_app.config['BUSINESS_EMAIL'],
        dealer_county='Lee',
        hold_hours=72,
    )


@admin_bp.get('/vehicles/<int:id>/bill-of-sale')
@login_required
def vehicle_bill_of_sale(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    amount = vehicle.sold_price if vehicle.sold_price is not None else vehicle.display_price
    split = split_otd_sale_price(amount) if amount is not None else None
    salesperson = (
        vehicle.salesperson
        or (current_user.salesperson_label if current_user.is_authenticated else '')
        or ''
    )
    return render_template(
        'admin/bill_of_sale_print.html',
        vehicle=vehicle,
        sale_amount=format_currency(split['bill_of_sale_price']) if split else '',
        price_split={
            'otd': format_currency(split['otd_price']),
            'sale': format_currency(split['bill_of_sale_price']),
            'tax': format_currency(split['sales_tax']),
            'fees': format_currency(split['fees']),
            'title': format_currency(split['title_fee']),
            'plate': format_currency(split['license_plate_fee']),
            'fees_applied': split['fees'] > 0,
        } if split else None,
        salesperson=salesperson,
        seller_name=current_app.config['BUSINESS_NAME'],
        seller_address=(
            f"{current_app.config['BUSINESS_ADDRESS']}, "
            f"{current_app.config['BUSINESS_CITY']}, "
            f"{current_app.config['BUSINESS_STATE']} "
            f"{current_app.config['BUSINESS_ZIP']}"
        ),
        seller_county='Lee',
        vehicle_county='Lee',
    )


_MVR_PREVIEW_TTL = timedelta(minutes=30)
_MVR_FORMS = {
    'MVR-180': {
        'config': 'MVR_180_PDF',
        'title': 'MVR-180 Odometer Disclosure',
    },
    'MVR-181': {
        'config': 'MVR_181_PDF',
        'title': 'MVR-181 Damage Disclosure',
    },
}


def _mvr_previews():
    store = current_app.extensions.setdefault('mvr_previews', {})
    cutoff = datetime.now(timezone.utc) - _MVR_PREVIEW_TTL
    expired = [token for token, item in store.items() if item['created_at'] < cutoff]
    for token in expired:
        store.pop(token, None)
    return store


def _store_mvr_preview(vehicle_id, form_code, pdf_bytes, filename):
    token = secrets.token_urlsafe(24)
    _mvr_previews()[token] = {
        'vehicle_id': vehicle_id,
        'form_code': form_code,
        'pdf': pdf_bytes,
        'filename': filename,
        'created_at': datetime.now(timezone.utc),
    }
    return token


def _mvr_editor(vehicle, form_code, values=None, errors=None, preview_token=None):
    spec = _MVR_FORMS[form_code]
    template_path = current_app.config[spec['config']]
    if values is None:
        values = default_overlay_values(form_code, vehicle, current_app.config)
    try:
        fields = overlay_fields(form_code, template_path, values)
    except FileNotFoundError:
        flash(f'The {form_code} form template is missing.', 'danger')
        return redirect(url_for('admin.vehicle_edit', id=vehicle.id))
    preview_url = None
    filename = download_name(form_code, vehicle)
    if preview_token:
        preview_url = url_for('admin.mvr_preview', token=preview_token)
    return render_template(
        'admin/mvr_overlay.html',
        vehicle=vehicle,
        form_code=form_code,
        form_title=spec['title'],
        blank_image=blank_form_image(form_code),
        fields=fields,
        errors=errors or [],
        preview_url=preview_url,
        download_name=filename,
    )


def _mvr_form_page(vehicle, form_code):
    if request.method == 'GET':
        return _mvr_editor(vehicle, form_code)
    values, errors = parse_overlay_submission(form_code, request.form)
    if errors:
        return _mvr_editor(vehicle, form_code, values=values, errors=errors)
    try:
        pdf_bytes = build_overlay_pdf(
            form_code, current_app.config[_MVR_FORMS[form_code]['config']], values,
        )
    except FileNotFoundError:
        flash(f'The {form_code} form template is missing.', 'danger')
        return redirect(url_for('admin.vehicle_edit', id=vehicle.id))
    token = _store_mvr_preview(
        vehicle.id, form_code, pdf_bytes, download_name(form_code, vehicle),
    )
    return _mvr_editor(vehicle, form_code, values=values, preview_token=token)


@admin_bp.route('/vehicles/<int:id>/mvr-180', methods=['GET', 'POST'])
@login_required
def vehicle_mvr_180(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    return _mvr_form_page(vehicle, 'MVR-180')


@admin_bp.route('/vehicles/<int:id>/mvr-181', methods=['GET', 'POST'])
@login_required
def vehicle_mvr_181(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    return _mvr_form_page(vehicle, 'MVR-181')


@admin_bp.get('/mvr-preview/<token>')
@login_required
def mvr_preview(token):
    item = current_app.extensions.get('mvr_previews', {}).get(token)
    if item is None or item['created_at'] < datetime.now(timezone.utc) - _MVR_PREVIEW_TTL:
        abort(404)
    return send_file(
        BytesIO(item['pdf']),
        mimetype='application/pdf',
        as_attachment=False,
        download_name=item['filename'],
        max_age=0,
    )


def _buyers_guide_editor(vehicle, values=None, errors=None, preview_token=None):
    template_path = current_app.config['BUYERS_GUIDE_PDF']
    if values is None:
        guide_type = buyers_guide_form.normalize_guide_type(request.args.get('guide_type'))
        values = buyers_guide_form.default_overlay_values(
            vehicle, current_app.config, guide_type=guide_type,
        )
    guide_type = buyers_guide_form.normalize_guide_type(values.get('guide_type'))
    try:
        fields = buyers_guide_form.overlay_fields(guide_type, template_path, values)
    except FileNotFoundError:
        flash('The Buyers Guide form template is missing.', 'danger')
        return redirect(url_for('admin.vehicle_edit', id=vehicle.id))
    preview_url = None
    filename = buyers_guide_form.download_name(vehicle)
    if preview_token:
        preview_url = url_for('admin.mvr_preview', token=preview_token)
    return render_template(
        'admin/buyers_guide_overlay.html',
        vehicle=vehicle,
        guide_type=guide_type,
        blank_images=buyers_guide_form.blank_form_images(guide_type),
        fields=fields,
        errors=errors or [],
        preview_url=preview_url,
        download_name=filename,
    )


@admin_bp.route('/vehicles/<int:id>/buyers-guide', methods=['GET', 'POST'])
@login_required
def vehicle_buyers_guide(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    if request.method == 'GET':
        return _buyers_guide_editor(vehicle)
    values, errors = buyers_guide_form.parse_overlay_submission(request.form)
    if errors:
        return _buyers_guide_editor(vehicle, values=values, errors=errors)
    try:
        pdf_bytes = buyers_guide_form.build_overlay_pdf(
            current_app.config['BUYERS_GUIDE_PDF'], values,
        )
    except FileNotFoundError:
        flash('The Buyers Guide form template is missing.', 'danger')
        return redirect(url_for('admin.vehicle_edit', id=vehicle.id))
    token = _store_mvr_preview(
        vehicle.id,
        buyers_guide_form.FORM_CODE,
        pdf_bytes,
        buyers_guide_form.download_name(vehicle),
    )
    return _buyers_guide_editor(vehicle, values=values, preview_token=token)


CSV_IMPORT_FIELDS = [
    'year', 'make', 'model', 'trim', 'vin', 'stock_number', 'price', 'sale_price',
    'mileage', 'condition', 'title_status', 'reconstructed', 'status', 'is_coming_soon', 'body_style', 'exterior_color',
    'interior_color', 'engine', 'transmission', 'drivetrain', 'fuel_type',
    'mpg_city', 'mpg_highway', 'mpg_combined', 'doors', 'passenger_capacity', 'gvwr',
    'description', 'features', 'exterior_features', 'interior_features',
    'entertainment_features', 'mechanical_features', 'safety_features',
    'additional_specifications',
]
CSV_REQUIRED_FIELDS = ['year', 'make', 'model', 'price', 'mileage']


def _csv_reconstructed(value):
    return normalize_reconstructed(value)


@admin_bp.route('/vehicles/import', methods=['GET', 'POST'])
@login_required
def vehicle_import():
    import csv
    import io

    if request.method == 'POST':
        file = request.files.get('csv_file')
        if not file or not file.filename:
            flash('Please choose a CSV file to upload.', 'danger')
            return redirect(url_for('admin.vehicle_import'))
        try:
            raw = file.read().decode('utf-8-sig')
        except UnicodeDecodeError:
            flash('Could not read that file. Please upload a UTF-8 CSV file.', 'danger')
            return redirect(url_for('admin.vehicle_import'))

        reader = csv.DictReader(io.StringIO(raw))
        created = 0
        errors = []
        imported_vehicles = []
        for idx, row in enumerate(reader, start=2):  # header is row 1
            row = {(k or '').strip().lower(): (v or '').strip() for k, v in row.items()}
            missing = [f for f in CSV_REQUIRED_FIELDS if not row.get(f)]
            if missing:
                errors.append(f"Row {idx}: missing required field(s) {', '.join(missing)}")
                continue
            try:
                vehicle = Vehicle(
                    year=int(row['year']),
                    make=row['make'][:64],
                    model=row['model'][:64],
                    trim=row.get('trim')[:128] or None if row.get('trim') else None,
                    vin=(row.get('vin') or '').upper()[:17] or None,
                    stock_number=(row.get('stock_number') or '').upper()[:32] or None,
                    price=row['price'],
                    sale_price=row.get('sale_price') or None,
                    mileage=int(row['mileage']),
                    condition=(row.get('condition') or 'used').lower() or 'used',
                    title_status=(row.get('title_status') or 'clean').lower() or 'clean',
                    reconstructed=_csv_reconstructed(row.get('reconstructed')),
                    status=(row.get('status') or 'available').lower() or 'available',
                    is_coming_soon=(
                        (row.get('is_coming_soon') or '').lower() in {'1', 'true', 'yes', 'on'}
                        and (row.get('status') or 'available').lower() == 'available'
                    ),
                    body_style=row.get('body_style')[:64] or None if row.get('body_style') else None,
                    exterior_color=row.get('exterior_color')[:64] or None if row.get('exterior_color') else None,
                    interior_color=row.get('interior_color')[:64] or None if row.get('interior_color') else None,
                    engine=row.get('engine')[:128] or None if row.get('engine') else None,
                    transmission=row.get('transmission')[:128] or None if row.get('transmission') else None,
                    drivetrain=row.get('drivetrain') or None,
                    fuel_type=row.get('fuel_type')[:32] or None if row.get('fuel_type') else None,
                    mpg_city=int(row['mpg_city']) if row.get('mpg_city') else None,
                    mpg_highway=int(row['mpg_highway']) if row.get('mpg_highway') else None,
                    mpg_combined=int(row['mpg_combined']) if row.get('mpg_combined') else None,
                    doors=int(row['doors']) if row.get('doors') else None,
                    passenger_capacity=(
                        int(row['passenger_capacity']) if row.get('passenger_capacity') else None
                    ),
                    gvwr=row.get('gvwr')[:64] or None if row.get('gvwr') else None,
                    description=row.get('description') or None,
                    features=row.get('features') or None,
                    exterior_features=row.get('exterior_features') or None,
                    interior_features=row.get('interior_features') or None,
                    entertainment_features=row.get('entertainment_features') or None,
                    mechanical_features=row.get('mechanical_features') or None,
                    safety_features=row.get('safety_features') or None,
                    additional_specifications=row.get('additional_specifications') or None,
                )
            except (ValueError, TypeError, InvalidOperation) as exc:
                errors.append(f"Row {idx}: invalid value ({exc})")
                continue
            db.session.add(vehicle)
            db.session.flush()
            vehicle.ensure_slug()
            imported_vehicles.append(vehicle)
            created += 1

        if created:
            db.session.commit()
        else:
            db.session.rollback()

        if created:
            attempted_photos = set()
            photo_failures = 0
            for vehicle in imported_vehicles:
                if not vehicle.is_coming_soon:
                    continue
                photo_key = stock_photo_filename(
                    vehicle.year, vehicle.make, vehicle.model,
                    **appearance_details(vehicle),
                )
                if photo_key in attempted_photos:
                    continue
                attempted_photos.add(photo_key)
                photo_failures += bool(_ensure_coming_soon_stock_photo(vehicle))
            flash(f'Imported {created} vehicle(s).', 'success')
            if photo_failures:
                flash(
                    f'Could not generate AI reference photos for {photo_failures} '
                    'Coming Soon vehicle configuration(s). Check the server log and try again.',
                    'warning',
                )
        if errors:
            flash(
                f'{len(errors)} row(s) skipped: ' + '; '.join(errors[:10]) +
                (' …' if len(errors) > 10 else ''),
                'warning',
            )
        return redirect(url_for('admin.vehicles'))

    return render_template('admin/vehicle_import.html', fields=CSV_IMPORT_FIELDS, required=CSV_REQUIRED_FIELDS)


def _marketplace_preview(snapshot):
    if not snapshot:
        return None
    return dict(snapshot, photos=[dict(photo, preview_url=url_for(
        'admin.vehicle_marketplace_photo', token=photo_token(photo['url'], current_user.id),
    )) for photo in snapshot['photos']])


@admin_bp.route('/vehicles/marketplace/photo')
@login_required
def vehicle_marketplace_photo():
    if rate_limit_exceeded(f'marketplace-photo:{current_user.id}', 120, 60):
        abort(429)
    try:
        image = photo_thumbnail(request.args.get('token', ''), current_user.id)
    except MarketplaceError:
        abort(422)
    return Response(image, mimetype='image/jpeg', headers={'Cache-Control': 'private, max-age=300'})


@admin_bp.route('/vehicles/marketplace/preview', methods=['POST'])
@login_required
def vehicle_marketplace_preview():
    if not request.form.get('permission'):
        return jsonify(error='Confirm permission to import the listing and photos.'), 400
    if rate_limit_exceeded(f'marketplace:{current_user.id}', 5, 60):
        return jsonify(error='Too many imports. Please wait a minute.'), 429
    try:
        snapshot = fetch_listing(request.form.get('url', ''))
    except MarketplaceError as exc:
        return jsonify(error=str(exc)), 422
    except ValueError:
        return jsonify(error='Invalid listing URL or data. Use a public Craigslist vehicle or Facebook Marketplace item URL.'), 422
    return jsonify(snapshot=_marketplace_preview(snapshot), token=preview_token(snapshot, current_user.id))


@admin_bp.route('/vehicles/new', methods=['GET', 'POST'])
@login_required
def vehicle_new():
    form = VehicleForm()
    fb_status = configuration_status()
    snapshot = None
    import_valid = True
    if form.marketplace_token.data:
        try:
            snapshot = read_preview(form.marketplace_token.data, current_user.id)
        except MarketplaceError as exc:
            flash(str(exc), 'danger')
            import_valid = False
    if request.method == 'GET' and fb_status.get('auto_post_on_create') and fb_status.get('configured'):
        form.post_to_facebook.data = True
    if form.validate_on_submit() and import_valid:
        created_photos = []
        try:
            if form.marketplace_url.data and not snapshot:
                raise MarketplaceError('Import the source listing before saving, or clear its URL.')
            if snapshot:
                photos, created_photos = stage_photos(snapshot)
            vehicle = _vehicle_from_form(form)
            vehicle.note_price_change(None)
            db.session.add(vehicle)
            db.session.flush()
            vehicle.ensure_slug()
            if snapshot:
                attach_import(vehicle, snapshot, photos, form.marketplace_sync_enabled.data)
            _apply_video_to_vehicle(vehicle, form, request.files.get('video_file'))
            if vehicle.status == 'sold':
                vehicle.sold_at = vehicle.sold_at or utcnow()
                delete_local_video_file(vehicle.video_url)
                vehicle.video_url = None
            db.session.commit()
        except (MarketplaceError, IntegrityError) as exc:
            db.session.rollback()
            discard_photos(created_photos)
            flash(str(exc) if isinstance(exc, MarketplaceError)
                  else 'A vehicle with this VIN or stock number already exists.', 'danger')
        except Exception:
            db.session.rollback()
            discard_photos(created_photos)
            raise
        else:
            _handle_vehicle_images(vehicle, request.files.getlist('images'))
            db.session.refresh(vehicle)
            stock_photo_error = (
                None if _deferred_vehicle_media()
                else _ensure_coming_soon_stock_photo(vehicle)
            )
            _enqueue_highlights_for_vehicle(vehicle)
            if not _deferred_vehicle_media():
                _maybe_publish_vehicle_to_facebook(
                    vehicle, is_new=True, force=bool(form.post_to_facebook.data),
                )
            indexnow_notify_vehicle(vehicle, reason='vehicle-create')
            flash('Vehicle added successfully.', 'success')
            if stock_photo_error:
                flash(stock_photo_error, 'warning')
            return _vehicle_save_response(vehicle)
    if _deferred_vehicle_media():
        from flask import get_flashed_messages
        messages = get_flashed_messages()
        return jsonify(
            success=False,
            message=' '.join(messages) or 'Please correct the vehicle form before uploading.',
            errors=form.errors,
        ), 400
    return render_template(
        'admin/vehicle_form.html',
        form=form,
        vehicle=None,
        title='Add Vehicle',
        facebook_status=fb_status,
        marketplace_draft=None,
        marketplace_preview=_marketplace_preview(snapshot),
    )


@admin_bp.route('/vehicles/<int:id>/edit', methods=['GET', 'POST'])
@login_required
def vehicle_edit(id):
    vehicle = (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter_by(id=id)
        .first_or_404()
    )
    form = VehicleForm(obj=vehicle)
    fb_status = configuration_status()
    if request.method == 'GET' and vehicle.marketplace_sync:
        form.marketplace_sync_enabled.data = vehicle.marketplace_sync.enabled
    if form.validate_on_submit():
        was_sold = vehicle.status == 'sold'
        previous_price = vehicle.display_price
        _apply_vehicle_form(vehicle, form)
        vehicle.note_price_change(previous_price)
        if vehicle.marketplace_sync:
            vehicle.marketplace_sync.enabled = form.marketplace_sync_enabled.data
        vehicle.ensure_slug()
        _apply_video_to_vehicle(vehicle, form, request.files.get('video_file'))
        if vehicle.status == 'sold' and not was_sold:
            # Vehicle just sold — track when, for days-on-lot analytics, and the
            # walkaround video no longer needs to take up VPS storage.
            vehicle.sold_at = utcnow()
            delete_local_video_file(vehicle.video_url)
            vehicle.video_url = None
        elif vehicle.status != 'sold' and was_sold:
            # Relisted — clear the stale sold timestamp so it doesn't skew stats.
            vehicle.sold_at = None
        _handle_vehicle_images(vehicle, request.files.getlist('images'))
        db.session.commit()
        db.session.refresh(vehicle)
        stock_photo_error = (
            None if _deferred_vehicle_media()
            else _ensure_coming_soon_stock_photo(vehicle)
        )
        if vehicle.display_price != previous_price or (vehicle.status == 'sold') != was_sold:
            from app.shopper import process_inventory_alerts
            process_inventory_alerts()
        _enqueue_highlights_for_vehicle(vehicle)
        if not _deferred_vehicle_media():
            _maybe_publish_vehicle_to_facebook(
                vehicle,
                is_new=False,
                force=bool(form.post_to_facebook.data),
            )
        indexnow_notify_vehicle(vehicle, reason='vehicle-update')
        flash('Vehicle updated successfully.', 'success')
        if stock_photo_error:
            flash(stock_photo_error, 'warning')
        return _vehicle_save_response(vehicle)
    if _deferred_vehicle_media():
        return jsonify(
            success=False, message='Please correct the vehicle form before uploading.',
            errors=form.errors,
        ), 400
    draft = build_marketplace_draft(vehicle) if vehicle else None
    return render_template(
        'admin/vehicle_form.html',
        form=form,
        vehicle=vehicle,
        title='Edit Vehicle',
        facebook_status=fb_status,
        marketplace_draft=draft,
        video_job=VideoUploadJob.query.filter_by(vehicle_id=id).order_by(VideoUploadJob.id.desc()).first(),
    )


@admin_bp.route('/vehicles/<int:id>/rebuild', methods=['GET', 'POST'])
@login_required
def vehicle_rebuild_tracker(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    receipt_upload_error = None
    edit_id = request.args.get('edit', type=int)
    edit_entry = None
    if edit_id:
        edit_entry = RebuildCostEntry.query.filter_by(
            id=edit_id, vehicle_id=vehicle.id,
        ).first_or_404()

    acquisition_form = VehicleAcquisitionCostForm()
    entry_form = RebuildCostEntryForm(obj=edit_entry)
    if request.method == 'GET':
        acquisition_form.acquisition_cost.data = vehicle.acquisition_cost
        if edit_entry:
            entry_form.entry_id.data = str(edit_entry.id)

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'save_acquisition':
            if acquisition_form.validate_on_submit():
                vehicle.acquisition_cost = acquisition_form.acquisition_cost.data
                db.session.commit()
                flash('Acquisition cost saved.', 'success')
                return redirect(url_for('admin.vehicle_rebuild_tracker', id=id))
        elif action == 'save_entry':
            if entry_form.validate_on_submit():
                entry_id = entry_form.entry_id.data
                entry = None
                if entry_id:
                    entry = RebuildCostEntry.query.filter_by(
                        id=entry_id, vehicle_id=vehicle.id,
                    ).first_or_404()
                existing_receipt_count = len(entry.receipts) if entry else 0
                uploads = [
                    upload for upload in request.files.getlist('receipt_images')
                    if upload and upload.filename
                ]
                receipt_filenames = []
                try:
                    if existing_receipt_count + len(uploads) > 10:
                        raise ValueError('Upload no more than 10 receipt photos per cost item.')
                    for upload in uploads:
                        size = len(upload.stream.read(MAX_PRIVATE_IMAGE_BYTES + 1))
                        if size > MAX_PRIVATE_IMAGE_BYTES:
                            raise ValueError('Each receipt photo must be 15 MB or smaller.')
                        upload.stream.seek(0)
                        filename = save_uploaded_receipt_image(upload)
                        if not filename:
                            raise ValueError(
                                'Could not save a receipt photo. Use a valid JPEG, PNG, WebP, GIF, or HEIC image.'
                            )
                        receipt_filenames.append(filename)
                except ValueError as exc:
                    for filename in receipt_filenames:
                        delete_receipt_image(filename)
                    receipt_upload_error = str(exc)
                else:
                    try:
                        if not entry:
                            entry = RebuildCostEntry(vehicle_id=vehicle.id)
                            db.session.add(entry)
                        entry.category = entry_form.category.data
                        entry.description = entry_form.description.data.strip()
                        entry.vendor = (entry_form.vendor.data or '').strip() or None
                        entry.purchase_date = entry_form.purchase_date.data
                        entry.quantity = entry_form.quantity.data
                        entry.unit_cost = entry_form.unit_cost.data
                        entry.notes = (entry_form.notes.data or '').strip() or None
                        db.session.flush()
                        entry.receipts.extend(
                            RebuildCostReceipt(filename=filename)
                            for filename in receipt_filenames
                        )
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        for filename in receipt_filenames:
                            delete_receipt_image(filename)
                        raise
                    flash('Rebuild cost saved.', 'success')
                    return redirect(url_for('admin.vehicle_rebuild_tracker', id=id))
        else:
            abort(400)

    entries = (
        RebuildCostEntry.query
        .filter_by(vehicle_id=vehicle.id)
        .order_by(RebuildCostEntry.purchase_date.desc(), RebuildCostEntry.id.desc())
        .all()
    )
    zero = Decimal('0.00')
    expense_total = sum((entry.line_total for entry in entries), zero).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP,
    )
    acquisition_cost = vehicle.acquisition_cost or zero
    total_cost = acquisition_cost + expense_total
    total_cost += STANDARD_VEHICLE_FEES_TOTAL
    service_total = sum(
        (entry.line_total for entry in entries if entry.category == 'service'),
        zero,
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    sale_price = vehicle.sold_price if vehicle.sold_price is not None else vehicle.display_price
    profit = (sale_price - total_cost) if sale_price is not None else None
    profit_margin = (
        (profit / sale_price * 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if profit is not None and sale_price else None
    )
    return_on_cost = (
        (profit / total_cost * 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if profit is not None and total_cost else None
    )
    return render_template(
        'admin/rebuild_tracker.html',
        vehicle=vehicle,
        entries=entries,
        receipt_upload_error=receipt_upload_error,
        acquisition_form=acquisition_form,
        entry_form=entry_form,
        category_labels=dict(entry_form.category.choices),
        acquisition_cost=acquisition_cost,
        expense_total=expense_total,
        service_total=service_total,
        standard_vehicle_fees=STANDARD_VEHICLE_FEES,
        standard_vehicle_fees_total=STANDARD_VEHICLE_FEES_TOTAL,
        cost_breakdown_total=expense_total + STANDARD_VEHICLE_FEES_TOTAL,
        total_cost=total_cost,
        sale_price=sale_price,
        sale_is_actual=vehicle.sold_price is not None,
        profit=profit,
        profit_margin=profit_margin,
        return_on_cost=return_on_cost,
    ), (422 if request.method == 'POST' and (
        acquisition_form.errors or entry_form.errors or receipt_upload_error
    ) else 200)


@admin_bp.post('/vehicles/<int:id>/rebuild/<int:entry_id>/delete')
@login_required
def vehicle_rebuild_cost_delete(id, entry_id):
    entry = RebuildCostEntry.query.filter_by(
        id=entry_id, vehicle_id=id,
    ).first_or_404()
    for receipt in entry.receipts:
        delete_receipt_image(receipt.filename)
    db.session.delete(entry)
    db.session.commit()
    flash('Rebuild cost deleted.', 'success')
    return redirect(url_for('admin.vehicle_rebuild_tracker', id=id))


@admin_bp.get('/vehicles/<int:id>/rebuild/<int:entry_id>/receipts/<int:receipt_id>')
@login_required
def vehicle_rebuild_receipt_view(id, entry_id, receipt_id):
    receipt = (
        RebuildCostReceipt.query
        .join(RebuildCostEntry)
        .filter(
            RebuildCostReceipt.id == receipt_id,
            RebuildCostReceipt.cost_entry_id == entry_id,
            RebuildCostEntry.vehicle_id == id,
        )
        .first_or_404()
    )
    directory = os.path.join(current_app.config['PRIVATE_UPLOAD_FOLDER'], 'rebuild_receipts')
    response = send_from_directory(directory, os.path.basename(receipt.filename), mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@admin_bp.post('/vehicles/<int:id>/rebuild/<int:entry_id>/receipts/<int:receipt_id>/delete')
@login_required
def vehicle_rebuild_receipt_delete(id, entry_id, receipt_id):
    receipt = (
        RebuildCostReceipt.query
        .join(RebuildCostEntry)
        .filter(
            RebuildCostReceipt.id == receipt_id,
            RebuildCostReceipt.cost_entry_id == entry_id,
            RebuildCostEntry.vehicle_id == id,
        )
        .first_or_404()
    )
    delete_receipt_image(receipt.filename)
    db.session.delete(receipt)
    db.session.commit()
    flash('Receipt photo deleted.', 'success')
    return redirect(url_for('admin.vehicle_rebuild_tracker', id=id))


@admin_bp.get('/vehicles/<int:id>/rebuild/edit/<int:entry_id>')
@login_required
def vehicle_rebuild_cost_edit(id, entry_id):
    entry = RebuildCostEntry.query.filter_by(
        id=entry_id, vehicle_id=id,
    ).first_or_404()
    return redirect(url_for('admin.vehicle_rebuild_tracker', id=id, edit=entry.id))


def _deferred_vehicle_media():
    return request.method == 'POST' and request.headers.get('X-Vehicle-Media-Upload') == 'deferred'


def _ensure_coming_soon_stock_photo(vehicle):
    try:
        ensure_stock_photo_for_vehicle(vehicle)
    except (OSError, RuntimeError, ValueError):
        current_app.logger.exception(
            'Could not generate a Coming Soon reference photo for vehicle %s.',
            vehicle.id,
        )
        return (
            'Vehicle saved, but its AI reference photo could not be generated. '
            'Check the server log and try again.'
        )
    return None


def _vehicle_save_response(vehicle):
    destination = (
        url_for('admin.vehicle_sale', id=vehicle.id)
        if vehicle.status == 'sold' else url_for('admin.vehicles')
    )
    if _deferred_vehicle_media():
        return jsonify(
            success=True, vehicle_id=vehicle.id,
            upload_url=url_for('admin.vehicle_media_upload', id=vehicle.id),
            finish_url=url_for('admin.vehicle_media_finish', id=vehicle.id),
            edit_url=url_for('admin.vehicle_edit', id=vehicle.id),
            redirect_url=destination,
        )
    return redirect(destination)


def _delete_sale_image_file(filename):
    path = os.path.join(
        current_app.config['PRIVATE_UPLOAD_FOLDER'], 'licenses', os.path.basename(filename),
    )
    try:
        os.remove(path)
    except FileNotFoundError:
        current_app.logger.warning('Sale ID photo already missing: %s', filename)
    except OSError:
        current_app.logger.exception('Could not delete sale ID photo: %s', filename)
        raise


def _clean_printer_label(value):
    label = ' '.join((value or '').split())
    return label[:128] or None


def _save_buyer_id_scans():
    """Save optional customer ID pages scanned from the selected printer."""
    captured = [item.strip() for item in request.form.getlist('buyer_id_scan_data') if item and item.strip()]
    if len(captured) > 2:
        raise ValueError('Scan no more than the front and back of the customer ID.')
    filenames = []
    for data_url in captured:
        if not data_url.startswith('data:image/'):
            raise ValueError('Could not save a scanned customer ID. Place the ID on the glass and scan again.')
        filename = save_license_image_data_url(data_url)
        if not filename:
            raise ValueError('Could not save a scanned customer ID. Place the ID on the glass and scan again.')
        filenames.append(filename)
    return filenames


def _save_sale_documents(form):
    """Persist every scan from the selected printer for this vehicle."""
    uploads = [file for file in request.files.getlist('scanned_documents') if file.filename]
    captured = [item.strip() for item in request.form.getlist('scanned_document_data') if item and item.strip()]
    if len(uploads) + len(captured) > 20:
        raise ValueError('Save no more than 20 scanned documents at a time.')
    printer_label = _clean_printer_label(form.printer_label.data)
    saved = []
    for upload in uploads:
        size = len(upload.stream.read(25 * 1024 * 1024 + 1))
        if size > 25 * 1024 * 1024:
            raise ValueError('Each scanned document must be 25 MB or smaller.')
        upload.stream.seek(0)
        result = save_uploaded_sale_document(upload)
        if not result:
            raise ValueError('Could not save a scanned document. Use a PDF or a JPEG, PNG, WebP, TIFF, or BMP scan.')
        filename, content_type = result
        saved.append((filename, content_type, os.path.basename(upload.filename)[:255]))
    for data_url in captured:
        result = save_sale_document_data_url(data_url)
        if not result:
            raise ValueError('Could not save a scan from the selected printer. Capture the page again.')
        filename, content_type = result
        saved.append((filename, content_type, None))
    return [
        VehicleSaleDocument(
            filename=filename,
            content_type=content_type,
            original_filename=original_filename,
            printer_label=printer_label,
        )
        for filename, content_type, original_filename in saved
    ]


@admin_bp.route('/vehicles/<int:id>/sale', methods=['GET', 'POST'])
@admin_required
def vehicle_sale(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    if vehicle.status != 'sold':
        flash('Mark this vehicle as sold before editing sale details.', 'warning')
        return redirect(url_for('admin.vehicle_edit', id=id))
    form = VehicleSaleForm(obj=vehicle)
    dealer_tags = _dealer_tag_choices()
    if request.method == 'GET' and not form.salesperson.data:
        _prefill_salesperson(form)
    if form.validate_on_submit():
        uploads = [file for file in request.files.getlist('buyer_id_images') if file.filename]
        filenames = []
        documents = []
        try:
            if len(uploads) > 10:
                raise ValueError('Upload no more than 10 ID photos at a time.')
            filenames.extend(_save_buyer_id_scans())
            for upload in uploads:
                size = len(upload.stream.read(MAX_LICENSE_IMAGE_BYTES + 1))
                if size > MAX_LICENSE_IMAGE_BYTES:
                    raise ValueError('Each buyer ID photo must be 15 MB or smaller.')
                upload.stream.seek(0)
                filename = save_uploaded_license_image(upload)
                if not filename:
                    raise ValueError('Could not save a buyer ID photo. Use a valid JPEG, PNG, or WebP image.')
                filenames.append(filename)
            documents = _save_sale_documents(form)
            vehicle.sold_price = form.sold_price.data
            vehicle.payment_method = form.payment_method.data or None
            vehicle.salesperson = (form.salesperson.data or '').strip() or None
            vehicle.sale_notes = (form.sale_notes.data or '').strip() or None
            for filename in filenames:
                vehicle.sale_images.append(VehicleSaleImage(filename=filename))
            vehicle.sale_documents.extend(documents)
            db.session.commit()
        except ValueError as exc:
            db.session.rollback()
            for filename in filenames:
                _delete_sale_image_file(filename)
            for document in documents:
                delete_sale_document(document.filename)
            current_app.logger.warning('Sale document upload rejected for vehicle %s: %s', id, exc)
            message = str(exc)
            if 'ID photo' in message or 'customer ID' in message:
                form.buyer_id_images.errors.append(message)
            else:
                form.scanned_documents.errors.append(message)
            return render_template(
                'admin/vehicle_sale.html', form=form, vehicle=vehicle, dealer_tags=dealer_tags,
            ), 422
        except Exception:
            db.session.rollback()
            for filename in filenames:
                _delete_sale_image_file(filename)
            for document in documents:
                delete_sale_document(document.filename)
            raise
        flash('Sale details saved.', 'success')
        return redirect(url_for('admin.vehicle_sale', id=id))
    return render_template(
        'admin/vehicle_sale.html', form=form, vehicle=vehicle, dealer_tags=dealer_tags,
    )


MAX_SALE_RECEIPT_CHARGES = 20
MAX_SALE_RECEIPT_AMOUNT = Decimal('99999999.99')


def _parse_sale_receipt_charges(raw):
    if not raw:
        return []
    if len(raw) > 8192:
        raise ValueError('Keep additional receipt charges to 8 KB or less.')
    try:
        values = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError('Additional receipt charges could not be read. Remove and re-enter them.') from exc
    if not isinstance(values, list) or len(values) > MAX_SALE_RECEIPT_CHARGES:
        raise ValueError(f'Enter no more than {MAX_SALE_RECEIPT_CHARGES} additional charges.')

    charges = []
    for item in values:
        if not isinstance(item, dict):
            raise ValueError('Each additional charge needs a description and amount.')
        description = item.get('description')
        if not isinstance(description, str) or not description.strip() or len(description.strip()) > 128:
            raise ValueError('Each additional charge needs a description of 1 to 128 characters.')
        try:
            amount = Decimal(str(item.get('amount')))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError('Enter a valid amount for each additional charge.') from exc
        if not amount.is_finite() or amount < 0 or amount > MAX_SALE_RECEIPT_AMOUNT:
            raise ValueError('Additional charges must be between $0 and $99,999,999.99.')
        charges.append((description.strip(), amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)))
    return charges


def _fee_cents(value):
    return int((Decimal(str(value)) * 100).to_integral_value())


def _sale_receipt_amounts(form):
    """Return the receipt's sale price, tax, and fees.

    Manually entered amounts are used when all three are present and add up to
    the OTD price; otherwise the OTD price is split automatically.
    """
    parts = (form.bill_of_sale_price.data, form.sales_tax_amount.data, form.title_plate_fees.data)
    if all(part is not None for part in parts):
        sale_price, tax, fees = (money(part) for part in parts)
        otd_price = money(form.otd_price.data)
        if sale_price + tax + fees == otd_price:
            return {
                'otd_price': otd_price,
                'bill_of_sale_price': sale_price,
                'sales_tax': tax,
                'fees': fees,
            }
    return split_otd_sale_price(form.otd_price.data)


def _fill_sale_receipt_amount_fields(form, amounts):
    form.bill_of_sale_price.data = amounts['bill_of_sale_price']
    form.sales_tax_amount.data = amounts['sales_tax']
    form.title_plate_fees.data = amounts['fees']


def _render_sale_receipt_form(vehicle, form, status=200):
    if form.otd_price.data is not None and any(
        field.data is None
        for field in (form.bill_of_sale_price, form.sales_tax_amount, form.title_plate_fees)
    ):
        try:
            _fill_sale_receipt_amount_fields(form, split_otd_sale_price(form.otd_price.data))
        except (InvalidOperation, TypeError, ValueError):
            pass
    fees = government_fees()
    return render_template(
        'admin/sale_receipt_form.html',
        vehicle=vehicle,
        form=form,
        existing_receipt=vehicle.sale_receipt,
        dealer_tags=_dealer_tag_choices(),
        format_currency=format_currency,
        title_fee_preview=format_currency(fees['title_fee']),
        plate_fee_preview=format_currency(fees['license_plate_fee']),
        title_fee_cents=_fee_cents(fees['title_fee']),
        plate_fee_cents=_fee_cents(fees['license_plate_fee']),
    ), status


@admin_bp.route('/vehicles/<int:id>/sale/receipt', methods=['GET', 'POST'])
@admin_required
def vehicle_sale_receipt(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    if vehicle.status != 'sold':
        flash('Mark this vehicle as sold before creating a customer receipt.', 'warning')
        return redirect(url_for('admin.vehicle_edit', id=id))

    receipt = vehicle.sale_receipt
    form = VehicleSaleReceiptForm(obj=receipt)
    if request.method == 'GET':
        if receipt:
            form.otd_price.data = (
                (receipt.vehicle_price or 0)
                + (receipt.sales_tax or 0)
                + (receipt.title_registration_fee or 0)
            )
            _fill_sale_receipt_amount_fields(form, {
                'bill_of_sale_price': receipt.vehicle_price,
                'sales_tax': receipt.sales_tax,
                'fees': receipt.title_registration_fee,
            })
            form.other_charges_data.data = json.dumps([
                {'description': charge.description, 'amount': str(charge.amount)}
                for charge in receipt.charges
            ])
        else:
            form.otd_price.data = (
                vehicle.sold_price
                if vehicle.sold_price is not None
                else vehicle.display_price
            )
            form.payment_method.data = vehicle.payment_method or ''
            form.other_charges_data.data = '[]'
        if not form.salesman.data:
            form.salesman.data = vehicle.salesperson or (
                current_user.salesperson_label if current_user.is_authenticated else ''
            )
    if form.validate_on_submit():
        try:
            charges = _parse_sale_receipt_charges(form.other_charges_data.data)
            split = _sale_receipt_amounts(form)
            subtotal = (
                split['otd_price']
                + (form.document_fee.data or Decimal('0'))
                + (form.warranty_fee.data or Decimal('0'))
                + (form.tags_fee.data or Decimal('0'))
                + sum((amount for _, amount in charges), start=Decimal('0'))
            )
            reductions = (form.down_payment.data or Decimal('0')) + (form.trade_allow.data or Decimal('0'))
            if reductions > subtotal:
                raise ValueError('Down payment and trade allowance cannot exceed the itemized charges.')
            cash_due = subtotal - reductions
        except ValueError as exc:
            form.other_charges_data.errors.append(str(exc))
            return _render_sale_receipt_form(vehicle, form, 422)

        if receipt is None:
            receipt = VehicleSaleReceipt(vehicle=vehicle)
        receipt.buyer_name = (form.buyer_name.data or '').strip() or None
        receipt.buyer_address = (form.buyer_address.data or '').strip() or None
        receipt.salesman = (form.salesman.data or '').strip() or None
        receipt.vehicle_price = split['bill_of_sale_price']
        receipt.sales_tax = split['sales_tax']
        receipt.document_fee = form.document_fee.data or Decimal('0')
        receipt.warranty_fee = form.warranty_fee.data or Decimal('0')
        receipt.tags_fee = form.tags_fee.data or Decimal('0')
        receipt.down_payment = form.down_payment.data or Decimal('0')
        receipt.trade_allow = form.trade_allow.data or Decimal('0')
        receipt.highway_use_tax = Decimal('0')
        receipt.title_registration_fee = split['fees']
        receipt.credits = Decimal('0')
        receipt.amount_received = cash_due
        receipt.payment_method = form.payment_method.data or None
        receipt.charges = [
            VehicleSaleReceiptCharge(description=description, amount=amount)
            for description, amount in charges
        ]
        db.session.add(receipt)
        db.session.commit()
        flash('Customer receipt saved.', 'success')
        return redirect(url_for('admin.vehicle_sale_receipt_print', id=id))
    if request.method == 'POST':
        return _render_sale_receipt_form(vehicle, form, 422)
    return _render_sale_receipt_form(vehicle, form)


@admin_bp.get('/vehicles/<int:id>/sale/receipt/print')
@admin_required
def vehicle_sale_receipt_print(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    if vehicle.status != 'sold':
        flash('Mark this vehicle as sold before creating a customer receipt.', 'warning')
        return redirect(url_for('admin.vehicle_edit', id=id))
    receipt = vehicle.sale_receipt
    if receipt is None:
        flash('Enter the sale amounts before printing a customer receipt.', 'warning')
        return redirect(url_for('admin.vehicle_sale_receipt', id=id))

    payment_method_labels = {
        'cash': 'Cash',
        'cashiers_check': "Cashier's Check",
        'certified_check': 'Certified Check',
        'personal_check': 'Personal Check',
        'financing': 'Financing',
        'wire': 'Wire / Bank Transfer',
        'other': 'Other / Mixed Payment',
    }
    return render_template(
        'admin/sale_receipt_print.html',
        vehicle=vehicle,
        receipt=receipt,
        seller_name=current_app.config['BUSINESS_NAME'],
        seller_address=(
            f"{current_app.config['BUSINESS_ADDRESS']}, "
            f"{current_app.config['BUSINESS_CITY']}, "
            f"{current_app.config['BUSINESS_STATE']} "
            f"{current_app.config['BUSINESS_ZIP']}"
        ),
        seller_phone=current_app.config['BUSINESS_PHONE'],
        cash_due=format_currency(receipt.cash_due),
        payment_method_label=payment_method_labels.get(
            receipt.payment_method, receipt.payment_method or '',
        ),
        otd_price=format_currency(
            (receipt.vehicle_price or 0)
            + (receipt.sales_tax or 0)
            + (receipt.title_registration_fee or 0)
        ),
        line_items=[
            ('Bill of Sale Price', receipt.vehicle_price),
            ('Sales Tax', receipt.sales_tax),
            ('Title & Plate Fees', receipt.title_registration_fee),
            ('Doc Fee', receipt.document_fee),
            ('Warranty Fee', receipt.warranty_fee),
            ('Extra Tags Fee', receipt.tags_fee),
            *((charge.description, charge.amount) for charge in receipt.charges),
        ],
        format_currency=format_currency,
    )


@admin_bp.get('/vehicles/<int:id>/sale/images/<int:image_id>')
@admin_required
def vehicle_sale_image(id, image_id):
    image = VehicleSaleImage.query.filter_by(id=image_id, vehicle_id=id).first_or_404()
    directory = os.path.join(current_app.config['PRIVATE_UPLOAD_FOLDER'], 'licenses')
    response = send_from_directory(directory, os.path.basename(image.filename))
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@admin_bp.post('/vehicles/<int:id>/sale/images/<int:image_id>/delete')
@admin_required
def vehicle_sale_image_delete(id, image_id):
    image = VehicleSaleImage.query.filter_by(id=image_id, vehicle_id=id).first_or_404()
    _delete_sale_image_file(image.filename)
    db.session.delete(image)
    db.session.commit()
    flash('Buyer ID photo deleted.', 'success')
    return redirect(url_for('admin.vehicle_sale', id=id))


@admin_bp.get('/vehicles/<int:id>/sale/documents/<int:document_id>')
@admin_required
def vehicle_sale_document(id, document_id):
    document = VehicleSaleDocument.query.filter_by(id=document_id, vehicle_id=id).first_or_404()
    directory = os.path.join(current_app.config['PRIVATE_UPLOAD_FOLDER'], 'sale_documents')
    response = send_from_directory(directory, os.path.basename(document.filename))
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@admin_bp.post('/vehicles/<int:id>/sale/documents/<int:document_id>/delete')
@admin_required
def vehicle_sale_document_delete(id, document_id):
    document = VehicleSaleDocument.query.filter_by(id=document_id, vehicle_id=id).first_or_404()
    delete_sale_document(document.filename)
    db.session.delete(document)
    db.session.commit()
    flash('Scanned document deleted.', 'success')
    return redirect(url_for('admin.vehicle_sale', id=id))


@admin_bp.post('/vehicles/<int:id>/media')
@login_required
def vehicle_media_upload(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    photos = [file for file in request.files.getlist('images') if file.filename]
    video = request.files.get('video_file')
    if len(photos) + bool(video and video.filename) != 1:
        return jsonify(success=False, message='Upload exactly one photo or video per request.'), 400
    if photos:
        ids, failures = _handle_vehicle_images(vehicle, photos, notify=False)
        if failures:
            return jsonify(
                success=False,
                message=f'Could not save {failures[0]}. The image could not be decoded or conversion '
                'exceeded the server resource limit. Convert this photo to JPEG and upload again.',
            ), 422
        return jsonify(success=True, image_id=ids[0])
    job = None
    try:
        job = stage_video_upload(vehicle, video)
        db.session.commit()
    except VideoUploadError as exc:
        db.session.rollback()
        current_app.logger.warning('Video upload rejected for vehicle %s: %s', id, exc)
        return jsonify(success=False, message=str(exc)), 422
    except Exception:
        db.session.rollback()
        if job is not None:
            discard_staged_video(job)
        raise
    flash('Video uploaded and queued for background compression. Check its status on the vehicle edit page.', 'info')
    return jsonify(success=True, video_job_id=job.id, status='queued'), 202


@admin_bp.post('/vehicles/<int:id>/media/finish')
@login_required
def vehicle_media_finish(id):
    vehicle = Vehicle.query.filter_by(id=id).first_or_404()
    photo_error = _ensure_coming_soon_stock_photo(vehicle)
    if photo_error:
        flash(photo_error, 'warning')
    _maybe_publish_vehicle_to_facebook(
        vehicle, is_new=request.form.get('is_new') == '1',
        force=request.form.get('post_to_facebook') == '1',
    )
    return jsonify(
        success=True,
        stock_photo_warning=bool(photo_error),
        redirect_url=url_for('admin.vehicle_sale', id=id)
        if vehicle.status == 'sold' else url_for('admin.vehicles'),
    )


@admin_bp.route('/vehicles/<int:id>/facebook/post', methods=['POST'])
@login_required
def vehicle_facebook_post(id):
    """Manually post (or re-post) a vehicle to the Facebook Page."""
    vehicle = (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter_by(id=id)
        .first_or_404()
    )
    if vehicle.is_coming_soon:
        flash('Coming Soon vehicles are not posted to Facebook until they are ready for sale.', 'warning')
        return redirect(url_for('admin.vehicle_edit', id=id))
    result = post_vehicle_to_page(vehicle, force=True)
    apply_publish_result(vehicle, result)
    db.session.commit()
    if result.ok:
        flash(f'Posted to Facebook Page (post id: {result.post_id}).', 'success')
    elif result.skipped:
        flash(result.error or 'Facebook post skipped.', 'warning')
    else:
        flash(f'Facebook post failed: {result.error}', 'danger')
    return redirect(url_for('admin.vehicle_edit', id=id))


@admin_bp.route('/vehicles/<int:id>/facebook/marketplace-draft')
@login_required
def vehicle_marketplace_draft(id):
    """JSON Marketplace-ready draft for copy/paste (no API listing create)."""
    vehicle = (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter_by(id=id)
        .first_or_404()
    )
    if vehicle.is_coming_soon:
        return jsonify(error='Clear the Coming Soon flag before preparing a Marketplace listing.'), 409
    return jsonify(build_marketplace_draft(vehicle))


@admin_bp.route('/vehicles/<int:id>/delete', methods=['POST'])
@login_required
def vehicle_delete(id):
    vehicle = (
        Vehicle.query
        .options(
            selectinload(Vehicle.images),
            selectinload(Vehicle.carfax_reports),
            selectinload(Vehicle.rebuild_cost_entries).selectinload(RebuildCostEntry.receipts),
        )
        .filter_by(id=id)
        .first_or_404()
    )
    if vehicle.status == 'sold':
        flash('Sold vehicles cannot be deleted.', 'warning')
        return redirect(url_for('admin.vehicles'))
    for img in list(vehicle.images):
        _delete_vehicle_image_file(img)
    for report in list(vehicle.carfax_reports):
        if report.filename:
            _delete_carfax_file(report.filename)
    for image in list(vehicle.sale_images):
        _delete_sale_image_file(image.filename)
    for document in list(vehicle.sale_documents):
        delete_sale_document(document.filename)
    for entry in list(vehicle.rebuild_cost_entries):
        for receipt in list(entry.receipts):
            delete_receipt_image(receipt.filename)
    delete_local_video_file(vehicle.video_url)
    cancel_video_jobs(vehicle)
    stale_urls = []
    try:
        from app.indexnow import collect_vehicle_urls
        stale_urls = collect_vehicle_urls(vehicle)
    except Exception:
        current_app.logger.debug('IndexNow URL collect failed before delete', exc_info=True)
    db.session.delete(vehicle)
    db.session.commit()
    if stale_urls:
        indexnow_submit_urls(stale_urls, reason='vehicle-delete')
    flash('Vehicle deleted.', 'success')
    return redirect(url_for('admin.vehicles'))


@admin_bp.route('/vehicles/<int:id>/images/reorder', methods=['POST'])
@login_required
def vehicle_images_reorder(id):
    vehicle = (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter_by(id=id)
        .first_or_404()
    )
    ordered_ids = request.form.getlist('image_order[]', type=int)
    images = {img.id: img for img in vehicle.images}
    for idx, img_id in enumerate(ordered_ids):
        if img_id in images:
            images[img_id].order_index = idx
            images[img_id].is_primary = (idx == 0)
    db.session.commit()
    flash('Image order updated.', 'success')
    return redirect(url_for('admin.vehicle_edit', id=id))


@admin_bp.get('/vehicles/<int:id>/images/download')
@login_required
def vehicle_images_download(id):
    vehicle = (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter_by(id=id)
        .first_or_404()
    )
    images = [
        image for image in vehicle.ordered_images()
        if os.path.splitext(image.filename)[1].lower() in ('.jpg', '.jpeg')
    ]
    if not images:
        flash('This vehicle has no JPEG photos to download.', 'warning')
        return redirect(url_for('admin.vehicle_edit', id=id))

    archive = BytesIO()
    directory = os.path.join(current_app.config['UPLOAD_FOLDER'], 'vehicles')
    try:
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_STORED) as bundle:
            for index, image in enumerate(images, start=1):
                filename = os.path.basename(image.filename)
                bundle.write(os.path.join(directory, filename), f'{index:03d}_{filename}')
    except OSError:
        archive.close()
        current_app.logger.exception('Could not download JPEG photos for vehicle %s', id)
        flash('Could not download all JPEG photos. A photo may be missing or unreadable.', 'danger')
        return redirect(url_for('admin.vehicle_edit', id=id))

    archive.seek(0)
    return send_file(
        archive, mimetype='application/zip', as_attachment=True,
        download_name=f'vehicle-{id}-jpeg-photos.zip',
    )


@admin_bp.route('/vehicles/images/<int:id>/delete', methods=['POST'])
@login_required
def vehicle_image_delete(id):
    image = db.session.get(VehicleImage, id) or abort(404)
    vehicle_id = image.vehicle_id
    _delete_vehicle_image(image)
    db.session.commit()
    flash('Image deleted.', 'success')
    return redirect(url_for('admin.vehicle_edit', id=vehicle_id))


@admin_bp.route('/vehicles/<int:id>/images/delete-all', methods=['POST'])
@login_required
def vehicle_images_delete_all(id):
    vehicle = (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter_by(id=id)
        .first_or_404()
    )
    images = list(vehicle.images)
    for image in images:
        _delete_vehicle_image(image)
    db.session.commit()
    flash(f'Deleted all {len(images)} vehicle photo(s). You can upload new photos now.', 'success')
    return redirect(url_for('admin.vehicle_edit', id=id))


@admin_bp.route('/vehicles/<int:id>/highlights/analyze', methods=['POST'])
@login_required
def vehicle_highlights_analyze(id):
    """Queue (or re-queue) photo highlight analysis for all images on a vehicle."""
    vehicle = (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter_by(id=id)
        .first_or_404()
    )
    if not current_app.config.get('PHOTO_HIGHLIGHTS_ENABLED', True):
        flash('Photo highlights are disabled in configuration.', 'warning')
        return redirect(url_for('admin.vehicle_edit', id=id))

    force = request.form.get('force') in ('1', 'true', 'on', 'yes')
    queued = enqueue_vehicle_highlight_jobs(vehicle.id, force=force, only_missing=not force)
    flash(
        f'Queued photo highlight analysis for {queued} image(s). '
        'Run the highlight worker if it is not already running.',
        'success',
    )
    return redirect(url_for('admin.vehicle_edit', id=id))


@admin_bp.route('/vehicles/images/<int:id>/highlights/analyze', methods=['POST'])
@login_required
def vehicle_image_highlights_analyze(id):
    image = db.session.get(VehicleImage, id) or abort(404)
    if not current_app.config.get('PHOTO_HIGHLIGHTS_ENABLED', True):
        flash('Photo highlights are disabled in configuration.', 'warning')
        return redirect(url_for('admin.vehicle_edit', id=image.vehicle_id))
    force = request.form.get('force') in ('1', 'true', 'on', 'yes')
    enqueue_image_highlight_job(image.id, force=True if force else False)
    flash('Photo highlight analysis queued for this image.', 'success')
    return redirect(url_for('admin.vehicle_edit', id=image.vehicle_id))


@admin_bp.route('/vehicles/images/<int:image_id>/highlights/<int:highlight_id>/toggle', methods=['POST'])
@login_required
def vehicle_image_highlight_toggle(image_id, highlight_id):
    image = db.session.get(VehicleImage, image_id) or abort(404)
    highlight = db.session.get(VehicleImageHighlight, highlight_id) or abort(404)
    if highlight.vehicle_image_id != image.id:
        abort(404)
    highlight.is_visible = not bool(highlight.is_visible)
    db.session.commit()
    state = 'visible' if highlight.is_visible else 'hidden'
    flash(f'Highlight “{highlight.label}” is now {state}.', 'success')
    return redirect(url_for('admin.vehicle_edit', id=image.vehicle_id))


@admin_bp.route('/vehicles/images/<int:image_id>/highlights/<int:highlight_id>/delete', methods=['POST'])
@login_required
def vehicle_image_highlight_delete(image_id, highlight_id):
    image = db.session.get(VehicleImage, image_id) or abort(404)
    highlight = db.session.get(VehicleImageHighlight, highlight_id) or abort(404)
    if highlight.vehicle_image_id != image.id:
        abort(404)
    label = highlight.label
    db.session.delete(highlight)
    db.session.commit()
    flash(f'Deleted highlight “{label}”.', 'success')
    return redirect(url_for('admin.vehicle_edit', id=image.vehicle_id))


@admin_bp.route('/api/highlight-queue')
@login_required
def highlight_queue_api():
    """Admin JSON snapshot of the photo highlight job queue."""
    return jsonify(queue_stats())


@admin_bp.route('/api/vehicle-catalog')
@login_required
def vehicle_catalog_api():
    """Full suggestion catalog for the vehicle add/edit form (static + inventory)."""
    return jsonify(_vehicle_suggestion_catalog())


@admin_bp.route('/api/vehicle-suggestions')
@login_required
def vehicle_suggestions_api():
    """Filtered typeahead values for a single vehicle form field."""
    field = (request.args.get('field') or '').strip().lower()
    query = (request.args.get('q') or '').strip()
    make = (request.args.get('make') or '').strip()
    model = (request.args.get('model') or '').strip()
    try:
        limit = int(request.args.get('limit', 25))
    except (TypeError, ValueError):
        limit = 25

    allowed = {
        'make', 'model', 'trim', 'body_style', 'transmission', 'drivetrain',
        'fuel_type', 'engine', 'exterior_color', 'interior_color', 'features',
    }
    if field not in allowed:
        return jsonify({'field': field, 'suggestions': []}), 400

    catalog = _vehicle_suggestion_catalog()
    suggestions = suggest_field(
        catalog,
        field=field,
        query=query,
        make=make,
        model=model,
        limit=limit,
    )
    return jsonify({
        'field': field,
        'q': query,
        'make': make,
        'model': model,
        'suggestions': suggestions,
    })


@admin_bp.route('/api/vin-decode', methods=['GET', 'POST'])
@login_required
def vin_decode_api():
    """Decode a VIN via NHTSA vPIC and return form prefills + default features."""
    if request.method == 'POST':
        payload = request.get_json(silent=True) or {}
        raw = payload.get('vin') or request.form.get('vin') or ''
    else:
        raw = request.args.get('vin') or ''

    vin = normalize_vin(raw)
    result = decode_vin(vin)
    if result.get('ok'):
        existing_vehicle = Vehicle.query.filter_by(vin=vin).first()
        if existing_vehicle:
            annotations = collect_grok_photo_annotations(existing_vehicle.id)
            if annotations is not None:
                result = copy.deepcopy(result)
                vehicle_data = result.get('vehicle') or {}
                raw_data = vehicle_data.get('vin_decode_data')
                if isinstance(raw_data, dict):
                    observed_details = merge_grok_photo_annotations(
                        raw_data,
                        annotations,
                    )
                    for field, lines in observed_details.items():
                        if lines:
                            existing = vehicle_data.get(field) or ''
                            vehicle_data[field] = '\n'.join(
                                dict.fromkeys(
                                    part.strip()
                                    for part in [*existing.splitlines(), *lines]
                                    if part.strip()
                                )
                            )
    status = 200 if result.get('ok') else 400
    # 422 for shape errors; 502 when upstream NHTSA fails
    err = (result.get('error') or '').lower()
    if not result.get('ok'):
        if 'nhtsa' in err or 'network' in err or 'timed out' in err:
            status = 502
        elif 'character' in err or 'exactly 17' in err or 'enter a vin' in err:
            status = 422
    return jsonify(result), status


# ------------------------------ SERVICE RECORDS ------------------------------

@admin_bp.route('/service-records')
@login_required
def service_records():
    page = request.args.get('page', 1, type=int)
    pagination = ServiceRecord.query.order_by(ServiceRecord.service_date.desc()).paginate(
        page=page, per_page=20, error_out=False)
    return render_template('admin/service_records.html', pagination=pagination)


@admin_bp.route('/service-records/new', methods=['GET', 'POST'])
@login_required
def service_record_new():
    form = ServiceRecordForm()
    form.vehicle_id.choices = _vehicle_choices()
    if form.validate_on_submit():
        record = ServiceRecord(
            vehicle_id=form.vehicle_id.data,
            service_date=form.service_date.data,
            mileage_at_service=form.mileage_at_service.data,
            service_type=form.service_type.data.strip(),
            provider=(form.provider.data or '').strip() or None,
            description=form.description.data,
        )
        db.session.add(record)
        db.session.commit()
        flash('Service record added.', 'success')
        return redirect(url_for('admin.service_records'))
    return render_template('admin/service_record_form.html', form=form, title='Add Service Record')


@admin_bp.route('/service-records/<int:id>/edit', methods=['GET', 'POST'])
@login_required
def service_record_edit(id):
    record = db.session.get(ServiceRecord, id) or abort(404)
    form = ServiceRecordForm(obj=record)
    form.vehicle_id.choices = _vehicle_choices()
    if form.validate_on_submit():
        form.populate_obj(record)
        record.service_type = (record.service_type or '').strip()
        record.provider = (record.provider or '').strip() or None
        db.session.commit()
        flash('Service record updated.', 'success')
        return redirect(url_for('admin.service_records'))
    return render_template('admin/service_record_form.html', form=form, title='Edit Service Record')


@admin_bp.route('/service-records/<int:id>/delete', methods=['POST'])
@login_required
def service_record_delete(id):
    record = db.session.get(ServiceRecord, id) or abort(404)
    db.session.delete(record)
    db.session.commit()
    flash('Service record deleted.', 'success')
    return redirect(url_for('admin.service_records'))


# ------------------------------ CARFAX REPORTS ------------------------------

@admin_bp.route('/carfax-reports')
@login_required
def carfax_reports():
    page = request.args.get('page', 1, type=int)
    pagination = CarfaxReport.query.order_by(CarfaxReport.created_at.desc()).paginate(
        page=page, per_page=20, error_out=False)
    return render_template('admin/carfax_reports.html', pagination=pagination)


@admin_bp.route('/carfax-reports/new', methods=['GET', 'POST'])
@login_required
def carfax_report_new():
    form = CarfaxReportForm()
    form.vehicle_id.choices = _vehicle_choices()
    if form.validate_on_submit():
        report = CarfaxReport(
            vehicle_id=form.vehicle_id.data,
            report_date=form.report_date.data,
            accidents_reported=form.accidents_reported.data,
            owners_reported=form.owners_reported.data,
            summary=form.summary.data,
            report_url=(form.report_url.data or '').strip() or None,
        )
        if form.report_file.data:
            report.filename = save_uploaded_pdf(form.report_file.data)
        db.session.add(report)
        db.session.commit()
        flash('CarFax report added.', 'success')
        return redirect(url_for('admin.carfax_reports'))
    return render_template('admin/carfax_report_form.html', form=form, title='Add CarFax Report')


@admin_bp.route('/carfax-reports/<int:id>/edit', methods=['GET', 'POST'])
@login_required
def carfax_report_edit(id):
    report = db.session.get(CarfaxReport, id) or abort(404)
    form = CarfaxReportForm(obj=report)
    form.vehicle_id.choices = _vehicle_choices()
    if form.validate_on_submit():
        form.populate_obj(report)
        report.report_url = (report.report_url or '').strip() or None
        if form.report_file.data and getattr(form.report_file.data, 'filename', None):
            if report.filename:
                _delete_carfax_file(report.filename)
            report.filename = save_uploaded_pdf(form.report_file.data)
        db.session.commit()
        flash('CarFax report updated.', 'success')
        return redirect(url_for('admin.carfax_reports'))
    return render_template('admin/carfax_report_form.html', form=form, report=report, title='Edit CarFax Report')


@admin_bp.route('/carfax-reports/<int:id>/delete', methods=['POST'])
@login_required
def carfax_report_delete(id):
    report = db.session.get(CarfaxReport, id) or abort(404)
    if report.filename:
        _delete_carfax_file(report.filename)
    db.session.delete(report)
    db.session.commit()
    flash('CarFax report deleted.', 'success')
    return redirect(url_for('admin.carfax_reports'))


# ------------------------------ TEST DRIVES ------------------------------

def _apply_test_drive_license(test_drive, form):
    """Prefer a printer scan, then a camera capture, then a photo upload."""
    scanned = (request.form.get('license_scan_data') or '').strip()
    if scanned:
        if not scanned.startswith('data:image/'):
            raise ValueError('Could not save the scanned license. Place it on the glass and scan again.')
        new_filename = save_license_image_data_url(scanned)
        if not new_filename:
            raise ValueError('Could not save the scanned license. Place it on the glass and scan again.')
    elif (form.license_image_data.data or '').strip():
        new_filename = save_license_image_data_url(form.license_image_data.data)
    elif form.license_image.data and getattr(form.license_image.data, 'filename', None):
        new_filename = save_uploaded_license_image(form.license_image.data)
    else:
        new_filename = None
    if new_filename:
        if test_drive.license_image_filename:
            delete_license_image(test_drive.license_image_filename)
        test_drive.license_image_filename = new_filename


def _license_analysis_bytes():
    upload = request.files.get('license_image')
    scanned = (request.form.get('license_scan_data') or '').strip()
    if scanned or not (upload and getattr(upload, 'filename', None)):
        data_url = scanned or (request.form.get('license_image_data') or '').strip()
        if not data_url.startswith('data:image/') or ',' not in data_url:
            raise ValueError('Scan or capture a license image first')
        try:
            raw_bytes = base64.b64decode(data_url.split(',', 1)[1], validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError('The captured license image is invalid') from exc
    else:
        raw_bytes = upload.read(MAX_LICENSE_IMAGE_BYTES + 1)
    if len(raw_bytes) > MAX_LICENSE_IMAGE_BYTES:
        raise ValueError('The license image must be 15 MB or smaller')
    return raw_bytes


@admin_bp.route('/test-drives/analyze-license', methods=['POST'])
@login_required
def test_drive_analyze_license():
    if rate_limit_exceeded(
        f'license-analysis:{current_user.get_id()}',
        current_app.config.get('LICENSE_ANALYSIS_RATE_LIMIT', 20),
        current_app.config.get('LICENSE_ANALYSIS_RATE_WINDOW', 300),
    ):
        return jsonify({'ok': False, 'error': 'Too many analysis requests. Please wait and try again.'}), 429
    try:
        result = analyze_license_image(_license_analysis_bytes())
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    except RuntimeError as exc:
        current_app.logger.warning('License analysis unavailable: %s', exc)
        return jsonify({'ok': False, 'error': 'License analysis is unavailable. Enter the details manually.'}), 503
    return jsonify({'ok': True, **result})


@admin_bp.route('/test-drives')
@login_required
def test_drives():
    page = request.args.get('page', 1, type=int)
    status = (request.args.get('status') or '').strip()
    query = TestDrive.query
    if status in ('requested', 'confirmed', 'out', 'returned', 'cancelled'):
        query = query.filter_by(status=status)
    pagination = query.order_by(TestDrive.started_at.desc()).paginate(page=page, per_page=25, error_out=False)
    return render_template(
        'admin/test_drives.html',
        pagination=pagination,
        status=status,
        active_count=TestDrive.query.filter_by(status='out').count(),
        requested_count=TestDrive.query.filter_by(status='requested').count(),
    )


@admin_bp.post('/test-drives/<int:id>/confirm')
@admin_role_required
def test_drive_confirm(id):
    drive = db.session.get(TestDrive, id) or abort(404)
    if drive.status not in ('requested', 'confirmed') or (
        drive.status == 'confirmed' and drive.confirmation_sms_status != 'failed'
    ):
        flash('This test drive cannot be confirmed or retried.', 'warning')
        return redirect(url_for('admin.test_drives'))
    phone = _textbelt_phone(drive.customer_phone)
    api_key = current_app.config.get('TEXTBELT_API_KEY')
    if not phone or not api_key or not drive.scheduled_at:
        flash('Confirmation requires a valid customer phone number, a scheduled time, and TEXTBELT_API_KEY.', 'danger')
        return redirect(url_for('admin.test_drives'))
    if drive.scheduled_at <= dealership_now():
        flash('This appointment time has passed; contact the customer to arrange a new time.', 'warning')
        return redirect(url_for('admin.test_drives'))
    if not drive.vehicle or not drive.vehicle.is_available:
        flash('This vehicle is no longer available. Contact the customer before confirming.', 'warning')
        return redirect(url_for('admin.test_drives'))

    updated = TestDrive.query.filter(
        TestDrive.id == id,
        or_(
            TestDrive.status == 'requested',
            (TestDrive.status == 'confirmed') & (TestDrive.confirmation_sms_status == 'failed'),
        ),
    ).update({
        TestDrive.status: 'confirmed',
        TestDrive.confirmed_at: utcnow(),
        TestDrive.confirmation_sms_status: 'sending',
    }, synchronize_session=False)
    db.session.commit()
    if not updated:
        flash('This confirmation is already being processed or is no longer available.', 'warning')
        return redirect(url_for('admin.test_drives'))
    message = (
        f"Marshall Auto: Your test drive for {drive.vehicle.title} is confirmed for "
        f"{drive.scheduled_at.strftime('%B %d, %Y at %I:%M %p')} Eastern Time."
    )
    sent = _send_textbelt_message(phone, message, api_key)
    drive = db.session.get(TestDrive, id)
    drive.confirmation_sms_status = 'sent' if sent else 'failed'
    db.session.commit()
    if sent:
        flash('Test drive confirmed and confirmation text sent.', 'success')
    else:
        flash('Test drive confirmed, but the text could not be sent. Contact the customer or retry; verify delivery first to avoid duplicate texts.', 'danger')
    return redirect(url_for('admin.test_drives'))


@admin_bp.get('/test-drives/calendar')
@login_required
def test_drive_calendar():
    now = dealership_now()
    year = request.args.get('year', now.year, type=int)
    month = request.args.get('month', now.month, type=int)
    if not 2 <= year <= 9998 or not 1 <= month <= 12:
        abort(400)
    start = datetime(year, month, 1)
    next_month = datetime(year + (month == 12), month % 12 + 1, 1)
    previous = start - timedelta(days=1)
    drives = TestDrive.query.filter(
        TestDrive.confirmed_at.isnot(None),
        TestDrive.status != 'cancelled',
        TestDrive.scheduled_at >= start,
        TestDrive.scheduled_at < next_month,
    ).order_by(TestDrive.scheduled_at).all()
    by_day = {}
    for drive in drives:
        by_day.setdefault(drive.scheduled_at.day, []).append(drive)
    return render_template(
        'admin/test_drive_calendar.html', start=start, previous=previous, next_month=next_month,
        weeks=calendar.Calendar(firstweekday=6).monthdayscalendar(year, month), by_day=by_day,
    )


def _due_test_drive_reminders(user_id):
    now = dealership_now()
    drives = TestDrive.query.filter(
        TestDrive.confirmed_at.isnot(None),
        TestDrive.status != 'cancelled',
        TestDrive.scheduled_at <= now + timedelta(minutes=30),
    ).order_by(TestDrive.scheduled_at).all()
    dismissed = {
        (item.test_drive_id, item.phase)
        for item in TestDriveReminderDismissal.query.filter_by(user_id=user_id).all()
    }
    reminders = []
    for drive in drives:
        for phase in ('upcoming', 'due'):
            if phase == 'due' and drive.scheduled_at > now:
                continue
            if (drive.id, phase) not in dismissed:
                reminders.append((drive, phase))
    return reminders


@admin_bp.get('/api/test-drives/reminders')
@login_required
def test_drive_reminders():
    return jsonify(reminders=[
        {
            'id': drive.id, 'phase': phase, 'customer': drive.customer_name,
            'vehicle': drive.vehicle.title, 'time': drive.scheduled_at.strftime('%b %d, %Y at %I:%M %p ET'),
        }
        for drive, phase in _due_test_drive_reminders(current_user.id)
    ])


@admin_bp.post('/test-drives/<int:id>/reminders/<phase>/dismiss')
@login_required
def test_drive_reminder_dismiss(id, phase):
    if phase not in ('upcoming', 'due'):
        abort(404)
    if not any(drive.id == id and item_phase == phase for drive, item_phase in _due_test_drive_reminders(current_user.id)):
        abort(404)
    db.session.add(TestDriveReminderDismissal(test_drive_id=id, user_id=current_user.id, phase=phase))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if not TestDriveReminderDismissal.query.filter_by(
            test_drive_id=id, user_id=current_user.id, phase=phase,
        ).first():
            raise
    return jsonify(success=True)


@admin_bp.route('/test-drives/new', methods=['GET', 'POST'])
@login_required
def test_drive_new():
    form = TestDriveForm()
    form.vehicle_id.choices = _vehicle_choices()
    dealer_tags = _dealer_tag_choices()
    preselect_vehicle_id = request.args.get('vehicle_id', type=int)
    if request.method == 'GET':
        if preselect_vehicle_id:
            form.vehicle_id.data = preselect_vehicle_id
        _prefill_salesperson(form)
    if form.validate_on_submit():
        test_drive = TestDrive(
            vehicle_id=form.vehicle_id.data,
            customer_name=form.customer_name.data.strip(),
            customer_phone=format_phone_number(form.customer_phone.data) or None,
            customer_email=(form.customer_email.data or '').strip() or None,
            license_number=(form.license_number.data or '').strip() or None,
            license_state=(form.license_state.data or '').strip() or None,
            license_date_of_birth=form.license_date_of_birth.data,
            license_expiration_date=form.license_expiration_date.data,
            license_address=(form.license_address.data or '').strip() or None,
            salesperson=(form.salesperson.data or '').strip() or None,
            start_mileage=form.start_mileage.data,
            notes=form.notes.data,
            started_at=utcnow(),
            status='out',
        )
        try:
            _apply_test_drive_license(test_drive, form)
        except ValueError as exc:
            form.license_image.errors.append(str(exc))
            return render_template(
                'admin/test_drive_form.html', form=form, test_drive=None,
                title='Check Out Test Drive', dealer_tags=dealer_tags,
            ), 422
        db.session.add(test_drive)
        db.session.commit()
        flash('Test drive checked out.', 'success')
        return redirect(url_for('admin.test_drives'))
    return render_template(
        'admin/test_drive_form.html', form=form, test_drive=None,
        title='Check Out Test Drive', dealer_tags=dealer_tags,
    )


@admin_bp.route('/holds')
@login_required
def hold_requests():
    status = (request.args.get('status') or '').strip()
    query = VehicleHoldRequest.query
    if status:
        query = query.filter_by(status=status)
    holds = query.order_by(VehicleHoldRequest.created_at.desc()).limit(100).all()
    return render_template('admin/hold_requests.html', holds=holds, status=status)


@admin_bp.route('/holds/<int:id>/confirm', methods=['POST'])
@login_required
def hold_request_confirm(id):
    hold = db.session.get(VehicleHoldRequest, id) or abort(404)
    from app.shopper import ShopperRequestError, confirm_hold
    try:
        confirm_hold(hold)
    except ShopperRequestError as exc:
        flash(str(exc), 'warning')
    else:
        flash(
            'Hold confirmed for 72 hours. Confirm only after the customer signs in person and pays '
            'with cash or a cashier\'s check plus the issuing bank-branch receipt.',
            'success',
        )
    return redirect(url_for('admin.hold_requests'))


@admin_bp.route('/alerts')
@login_required
def inventory_alerts():
    alerts = InventoryAlert.query.order_by(InventoryAlert.created_at.desc()).limit(100).all()
    return render_template('admin/inventory_alerts.html', alerts=alerts)


@admin_bp.route('/alerts/send-due', methods=['POST'])
@login_required
def inventory_alerts_send_due():
    from app.shopper import process_inventory_alerts
    sent = process_inventory_alerts()
    flash(f'{sent} inventory alert(s) processed.', 'success')
    return redirect(url_for('admin.inventory_alerts'))


@admin_bp.route('/test-drives/<int:id>/edit', methods=['GET', 'POST'])
@login_required
def test_drive_edit(id):
    test_drive = db.session.get(TestDrive, id) or abort(404)
    form = TestDriveEditForm(obj=test_drive)
    if test_drive.status in ('requested', 'confirmed'):
        from wtforms.validators import Optional, NumberRange
        form.status.choices = [(test_drive.status, test_drive.status.title()), ('out', 'Out'), ('cancelled', 'Cancelled')]
        if form.status.data in (test_drive.status, 'cancelled'):
            form.start_mileage.validators = [Optional(), NumberRange(min=0)]
            form.start_mileage.flags.required = False
    dealer_tags = _dealer_tag_choices()
    if request.method == 'GET' and not form.salesperson.data:
        _prefill_salesperson(form)
    if form.validate_on_submit():
        was_out = test_drive.status == 'out'
        test_drive.customer_name = form.customer_name.data.strip()
        test_drive.customer_phone = format_phone_number(form.customer_phone.data) or None
        test_drive.customer_email = (form.customer_email.data or '').strip() or None
        test_drive.license_number = (form.license_number.data or '').strip() or None
        test_drive.license_state = (form.license_state.data or '').strip() or None
        test_drive.license_date_of_birth = form.license_date_of_birth.data
        test_drive.license_expiration_date = form.license_expiration_date.data
        test_drive.license_address = (form.license_address.data or '').strip() or None
        test_drive.salesperson = (form.salesperson.data or '').strip() or None
        test_drive.start_mileage = form.start_mileage.data
        test_drive.end_mileage = form.end_mileage.data
        test_drive.status = form.status.data
        test_drive.notes = form.notes.data
        try:
            _apply_test_drive_license(test_drive, form)
        except ValueError as exc:
            form.license_image.errors.append(str(exc))
            return render_template(
                'admin/test_drive_form.html', form=form, test_drive=test_drive,
                title='Edit Test Drive', dealer_tags=dealer_tags,
            ), 422
        if test_drive.status == 'returned' and was_out and not test_drive.returned_at:
            test_drive.returned_at = utcnow()
        elif test_drive.status == 'out':
            test_drive.returned_at = None
            if not was_out and test_drive.scheduled_at:
                test_drive.started_at = utcnow()
        db.session.commit()
        flash('Test drive updated.', 'success')
        return redirect(url_for('admin.test_drives'))
    return render_template(
        'admin/test_drive_form.html', form=form, test_drive=test_drive,
        title='Edit Test Drive', dealer_tags=dealer_tags,
    )


@admin_bp.route('/test-drives/<int:id>/return', methods=['GET', 'POST'])
@login_required
def test_drive_return(id):
    test_drive = db.session.get(TestDrive, id) or abort(404)
    form = TestDriveReturnForm()
    if request.method == 'GET':
        form.end_mileage.data = test_drive.start_mileage
    if form.validate_on_submit():
        test_drive.end_mileage = form.end_mileage.data
        test_drive.notes = (
            f"{test_drive.notes}\n{form.notes.data}".strip() if form.notes.data else test_drive.notes
        )
        test_drive.returned_at = utcnow()
        test_drive.status = 'returned'
        db.session.commit()
        flash('Vehicle marked as returned.', 'success')
        return redirect(url_for('admin.test_drives'))
    return render_template('admin/test_drive_return.html', form=form, test_drive=test_drive)


@admin_bp.route('/test-drives/<int:id>/delete', methods=['POST'])
@login_required
def test_drive_delete(id):
    test_drive = db.session.get(TestDrive, id) or abort(404)
    if test_drive.license_image_filename:
        delete_license_image(test_drive.license_image_filename)
    db.session.delete(test_drive)
    db.session.commit()
    flash('Test drive record deleted.', 'success')
    return redirect(url_for('admin.test_drives'))


@admin_bp.route('/test-drives/<int:id>/license-image')
@login_required
def test_drive_license_image(id):
    """Serve the stored license photo — never web-servable directly (private upload dir)."""
    test_drive = db.session.get(TestDrive, id) or abort(404)
    if not test_drive.license_image_filename:
        abort(404)
    directory = os.path.join(current_app.config['PRIVATE_UPLOAD_FOLDER'], 'licenses')
    return send_from_directory(directory, test_drive.license_image_filename)


@admin_bp.route('/test-drives/<int:id>/print')
@login_required
def test_drive_print(id):
    test_drive = db.session.get(TestDrive, id) or abort(404)
    return render_template('admin/test_drive_print.html', test_drive=test_drive)


# ------------------------------ ANALYTICS ------------------------------

@admin_bp.route('/analytics')
@login_required
def analytics():
    """Detailed first-party website analytics dashboard."""
    from app.analytics import build_analytics_dashboard, format_duration

    data = build_analytics_dashboard(request.args)
    return render_template(
        'admin/analytics.html',
        **data,
        format_duration=format_duration,
    )


@admin_bp.route('/analytics/monthly-activity')
@login_required
def monthly_activity():
    """All-time monthly and seasonal activity comparison."""
    from app.analytics import build_monthly_activity_report

    return render_template(
        'admin/monthly_activity.html',
        **build_monthly_activity_report(),
    )


@admin_bp.route('/financials')
@login_required
def financials():
    """Monthly profit, cost, and expense charts for staff."""
    from app.financials import build_financial_dashboard

    return render_template(
        'admin/financials.html',
        **build_financial_dashboard(request.args),
    )


# ------------------------------ OUTREACH CONTACTS ------------------------------

@admin_bp.route('/outreach-contacts')
@login_required
def outreach_contacts():
    from app.outreach import outreach_contacts_query

    q = (request.args.get('q') or '').strip()
    status = (request.args.get('status') or 'all').strip().lower()
    roster = outreach_contacts_query()
    query = roster
    if q:
        like = f'%{q}%'
        query = query.filter(or_(
            OutreachContact.name.ilike(like),
            OutreachContact.email.ilike(like),
            OutreachContact.phone.ilike(like),
            OutreachContact.phone_e164.ilike(like),
        ))
    if status == 'sms':
        query = query.filter(OutreachContact.sms_opt_in.is_(True))
    elif status == 'email':
        query = query.filter(OutreachContact.email_opt_in.is_(True))
    elif status == 'stopped':
        query = query.filter(
            OutreachContact.sms_opt_in.is_(False),
            OutreachContact.email_opt_in.is_(False),
        )
    pagination = query.order_by(OutreachContact.updated_at.desc(), OutreachContact.id.desc()).paginate(
        page=request.args.get('page', 1, type=int), per_page=50, error_out=False,
    )
    return render_template(
        'admin/outreach_contacts.html',
        pagination=pagination,
        q=q,
        status=status,
        total=roster.count(),
        sms_active=roster.filter_by(sms_opt_in=True).count(),
        email_active=roster.filter_by(email_opt_in=True).count(),
    )


@admin_bp.route('/outreach-contacts/sync', methods=['POST'])
@login_required
def outreach_contacts_sync():
    from app.outreach import sync_outreach_contacts_from_leads
    stats = sync_outreach_contacts_from_leads()
    flash(
        f"Synced outreach list from leads. "
        f"Created {stats['created']}, updated {stats['updated']}, total {stats['total']}.",
        'success',
    )
    return redirect(url_for('admin.outreach_contacts'))


@admin_bp.route('/outreach-contacts/<int:id>/sms', methods=['POST'])
@login_required
def outreach_contact_toggle_sms(id):
    from app.outreach import opt_out_sms
    contact = db.session.get(OutreachContact, id) or abort(404)
    if contact.sms_opt_in:
        opt_out_sms(contact, reason='admin_toggle')
        flash(f'SMS stopped for {contact.name}.', 'success')
    else:
        contact.sms_opt_in = True
        contact.sms_opted_out_at = None
        contact.updated_at = utcnow()
        flash(f'SMS re-enabled for {contact.name}.', 'success')
    db.session.commit()
    return redirect(url_for(
        'admin.outreach_contacts',
        q=request.form.get('q') or None,
        status=request.form.get('status') or None,
    ))


@admin_bp.route('/outreach-contacts/<int:id>/email', methods=['POST'])
@login_required
def outreach_contact_toggle_email(id):
    from app.outreach import opt_out_email
    contact = db.session.get(OutreachContact, id) or abort(404)
    if contact.email_opt_in:
        opt_out_email(contact, reason='admin_toggle')
        flash(f'Email stopped for {contact.name}.', 'success')
    else:
        contact.email_opt_in = True
        contact.email_opted_out_at = None
        contact.updated_at = utcnow()
        flash(f'Email re-enabled for {contact.name}.', 'success')
    db.session.commit()
    return redirect(url_for(
        'admin.outreach_contacts',
        q=request.form.get('q') or None,
        status=request.form.get('status') or None,
    ))


# ------------------------------ LEADS ------------------------------

@admin_bp.route('/leads')
@login_required
def leads():
    from app.admin_tools import lead_list_filters, staff_choices

    filters = lead_list_filters(request.args)
    pagination, view = _lead_page(filters)
    stage_counts = dict(
        db.session.query(Lead.stage, func.count(Lead.id))
        .filter(Lead.is_spam.is_(False)).group_by(Lead.stage).all()
    )
    link_args = {key: value for key, value in filters.items() if value}
    if view == 'spam':
        link_args['view'] = 'spam'
    return render_template(
        'admin/leads.html',
        pagination=pagination,
        view=view,
        filters=filters,
        link_args=link_args,
        stages=Lead.STAGES,
        stage_counts=stage_counts,
        staff=staff_choices(),
        spam_count=Lead.query.filter(Lead.is_spam.is_(True)).count(),
        inbox_count=Lead.query.filter(Lead.is_spam.is_(False)).count(),
    )


def _lead_page(filters=None):
    """One page of leads. ``filters`` (web list only) also puts overdue follow-ups first."""
    page = request.args.get('page', 1, type=int)
    view = 'spam' if request.args.get('view') == 'spam' else 'inbox'
    query = Lead.query.filter(Lead.is_spam.is_(view == 'spam'))
    lead_id = request.args.get('lead_id', type=int)
    if lead_id is not None:
        query = query.filter(Lead.id == lead_id)
    if filters is not None:
        from app.admin_tools import apply_lead_filters
        query = apply_lead_filters(query, filters)
    pagination = query.order_by(Lead.created_at.desc()).paginate(
        page=page, per_page=25, error_out=False)
    return pagination, view


@admin_bp.get('/mobile/leads')
@admin_required
def mobile_leads():
    pagination, _ = _lead_page()
    return jsonify(
        items=[{
            'id': lead.id, 'created_at': lead.created_at.isoformat(),
            'name': lead.name, 'email': lead.email, 'phone': lead.phone,
            'message': lead.message, 'vehicle': lead.vehicle.title if lead.vehicle else None,
            'is_read': lead.is_read, 'is_spam': lead.is_spam,
            'spam_score': lead.spam_score, 'spam_reasons': lead.spam_reasons,
        } for lead in pagination.items],
        page=pagination.page, pages=pagination.pages, has_next=pagination.has_next,
        inbox_count=Lead.query.filter(Lead.is_spam.is_(False)).count(),
        spam_count=Lead.query.filter(Lead.is_spam.is_(True)).count(),
    )


def _leads_redirect():
    # Return to the same filtered list; ``next`` is only followed within the site.
    next_page = request.form.get('next')
    if is_safe_redirect(next_page):
        return redirect(next_page)
    view = request.form.get('view') or request.args.get('view')
    return redirect(url_for('admin.leads', view='spam' if view == 'spam' else None))


@admin_bp.post('/mobile/leads/<int:id>/read')
@admin_bp.route('/leads/<int:id>/read', methods=['POST'])
@login_required
def lead_mark_read(id):
    lead = db.session.get(Lead, id) or abort(404)
    lead.is_read = True
    db.session.commit()
    if request.is_json:
        return jsonify(state='updated')
    flash('Lead marked as read.', 'success')
    return _leads_redirect()


@admin_bp.post('/mobile/leads/<int:id>/spam')
@admin_bp.route('/leads/<int:id>/spam', methods=['POST'])
@login_required
def lead_toggle_spam(id):
    lead = db.session.get(Lead, id) or abort(404)
    lead.is_spam = not lead.is_spam
    if not lead.is_spam:
        # Keeps the rescan job from re-flagging a lead a human just restored.
        lead.spam_reasons = MANUAL_CLEAR_MARKER
        lead.spam_score = 0
    else:
        lead.spam_reasons = MANUAL_SPAM_MARKER
    db.session.commit()
    if request.is_json:
        return jsonify(state='updated')
    flash('Lead moved to spam.' if lead.is_spam else 'Lead restored to the inbox.', 'success')
    return _leads_redirect()


@admin_bp.route('/leads/spam/empty', methods=['POST'])
@login_required
def leads_empty_spam():
    from app.outreach import delete_lead_record

    spam_leads = Lead.query.filter(Lead.is_spam.is_(True)).all()
    for lead in spam_leads:
        delete_lead_record(lead)
    db.session.commit()
    flash(f'Deleted {len(spam_leads)} spam lead(s).', 'success')
    return redirect(url_for('admin.leads', view='spam'))


@admin_bp.route('/leads/spam/rescan', methods=['POST'])
@login_required
def leads_rescan_spam():
    delete = request.form.get('delete') == '1'
    stats = rescan_leads(current_app.config, delete=delete)
    if delete:
        flash(f"Scanned {stats['scanned']} lead(s); deleted {stats['deleted']} spam lead(s).", 'success')
    else:
        flash(f"Scanned {stats['scanned']} lead(s); moved {stats['flagged']} to spam.", 'success')
    return redirect(url_for('admin.leads', view='spam'))


@admin_bp.post('/mobile/leads/<int:id>/delete')
@admin_bp.route('/leads/<int:id>/delete', methods=['POST'])
@login_required
def lead_delete(id):
    from app.outreach import delete_lead_record

    lead = db.session.get(Lead, id) or abort(404)
    delete_lead_record(lead)
    db.session.commit()
    if request.is_json:
        return jsonify(state='updated')
    flash('Lead deleted.', 'success')
    return _leads_redirect()


# ------------------------------ SETTINGS ------------------------------

@admin_bp.route('/settings', methods=['GET', 'POST'])
@admin_role_required
def settings():
    form = SiteSettingForm()
    was_required = requires_two_factor(current_user)
    if form.validate_on_submit():
        SiteSetting.set('admin_two_factor_required', 'true' if form.admin_two_factor_required.data else 'false')
        SiteSetting.set('site_title', form.site_title.data)
        SiteSetting.set('site_tagline', form.site_tagline.data)
        SiteSetting.set('meta_description', form.meta_description.data)
        SiteSetting.set('meta_keywords', form.meta_keywords.data)
        SiteSetting.set('about_text', form.about_text.data)
        SiteSetting.set('home_hero_title', form.home_hero_title.data)
        SiteSetting.set('home_hero_subtitle', form.home_hero_subtitle.data)
        SiteSetting.set('google_search_console', form.google_search_console.data)
        SiteSetting.set('google_analytics_id', form.google_analytics_id.data)
        SiteSetting.set('google_tag_id', form.google_tag_id.data)
        SiteSetting.set('facebook_pixel_id', form.facebook_pixel_id.data)
        SiteSetting.set('facebook_app_id', form.facebook_app_id.data)
        SiteSetting.set('facebook_page_id', (form.facebook_page_id.data or '').strip())
        # Token: blank keeps existing; clear checkbox wipes stored token (env still works)
        if form.clear_facebook_page_access_token.data:
            SiteSetting.set('facebook_page_access_token', '')
        elif form.facebook_page_access_token.data:
            SiteSetting.set(
                'facebook_page_access_token',
                form.facebook_page_access_token.data.strip(),
            )
        SiteSetting.set(
            'facebook_page_posting_enabled',
            'true' if form.facebook_page_posting_enabled.data else 'false',
        )
        SiteSetting.set(
            'facebook_auto_post_on_create',
            'true' if form.facebook_auto_post_on_create.data else 'false',
        )
        SiteSetting.set(
            'facebook_auto_post_on_edit',
            'true' if form.facebook_auto_post_on_edit.data else 'false',
        )
        SiteSetting.set('twitter_handle', form.twitter_handle.data)
        SiteSetting.set('instagram_url', form.instagram_url.data)
        SiteSetting.set('facebook_url', form.facebook_url.data)
        SiteSetting.set('youtube_url', form.youtube_url.data)
        SiteSetting.set('google_business_url', (form.google_business_url.data or '').strip())
        SiteSetting.set('google_place_id', (form.google_place_id.data or '').strip())
        SiteSetting.set('google_rating', (form.google_rating.data or '').strip())
        SiteSetting.set('google_review_count', (form.google_review_count.data or '').strip())
        SiteSetting.set('business_latitude', form.business_latitude.data)
        SiteSetting.set('business_longitude', form.business_longitude.data)
        db.session.commit()
        SiteSetting.invalidate_cache()
        SiteSetting.load_all()
        flash('Settings saved.', 'success')
        if not was_required and form.admin_two_factor_required.data:
            logout_user()
            session.clear()
            session['_remember'] = 'clear'
            current_app.logger.info('Site-wide admin two-factor authentication enabled.')
            flash('Two-factor authentication enabled. Sign in again to verify or set up your authenticator.', 'info')
            return redirect(url_for('admin.login'))
        return redirect(url_for('admin.settings'))

    # Only populate from DB on GET so validation errors keep user input
    if request.method == 'GET':
        form.admin_two_factor_required.data = was_required
        form.site_title.data = SiteSetting.get('site_title')
        form.site_tagline.data = SiteSetting.get('site_tagline')
        form.meta_description.data = SiteSetting.get('meta_description')
        form.meta_keywords.data = SiteSetting.get('meta_keywords')
        form.about_text.data = SiteSetting.get('about_text')
        form.home_hero_title.data = SiteSetting.get('home_hero_title')
        form.home_hero_subtitle.data = SiteSetting.get('home_hero_subtitle')
        form.google_search_console.data = SiteSetting.get('google_search_console')
        form.google_analytics_id.data = (
            SiteSetting.get('google_analytics_id')
            or current_app.config.get('GOOGLE_ANALYTICS_ID', '')
        )
        form.google_tag_id.data = (
            SiteSetting.get('google_tag_id')
            or current_app.config.get('GOOGLE_TAG_ID', '')
        )
        form.facebook_pixel_id.data = (
            SiteSetting.get('facebook_pixel_id')
            or current_app.config.get('FACEBOOK_PIXEL_ID', '')
        )
        form.facebook_app_id.data = (
            SiteSetting.get('facebook_app_id')
            or current_app.config.get('FACEBOOK_APP_ID', '')
        )
        form.facebook_page_id.data = (
            SiteSetting.get('facebook_page_id')
            or current_app.config.get('FACEBOOK_PAGE_ID', '')
        )
        # Never prefill the token field (password input); blank means keep existing
        form.facebook_page_access_token.data = ''
        form.clear_facebook_page_access_token.data = False
        form.facebook_page_posting_enabled.data = (
            (SiteSetting.get('facebook_page_posting_enabled') or '').lower()
            in ('1', 'true', 'yes', 'on')
            or bool(current_app.config.get('FACEBOOK_AUTO_POST_VEHICLES'))
        )
        form.facebook_auto_post_on_create.data = (
            (SiteSetting.get('facebook_auto_post_on_create') or '').lower()
            in ('1', 'true', 'yes', 'on')
        )
        form.facebook_auto_post_on_edit.data = (
            (SiteSetting.get('facebook_auto_post_on_edit') or '').lower()
            in ('1', 'true', 'yes', 'on')
        )
        form.twitter_handle.data = SiteSetting.get('twitter_handle')
        form.instagram_url.data = SiteSetting.get('instagram_url')
        form.facebook_url.data = SiteSetting.get('facebook_url')
        form.youtube_url.data = SiteSetting.get('youtube_url')
        form.google_business_url.data = (
            SiteSetting.get('google_business_url')
            or current_app.config.get('GOOGLE_BUSINESS_URL', '')
        )
        form.google_place_id.data = (
            SiteSetting.get('google_place_id')
            or current_app.config.get('GOOGLE_PLACE_ID', '')
        )
        form.google_rating.data = SiteSetting.get('google_rating') or ''
        form.google_review_count.data = SiteSetting.get('google_review_count') or ''
        form.business_latitude.data = SiteSetting.get('business_latitude')
        form.business_longitude.data = SiteSetting.get('business_longitude')
    return render_template(
        'admin/settings.html',
        form=form,
        facebook_status=configuration_status(),
        password_form=ChangePasswordForm(),
    )


@admin_bp.route('/settings/password', methods=['POST'])
@admin_role_required
def change_password():
    form = ChangePasswordForm()
    if form.validate_on_submit():
        if not current_user.check_password(form.current_password.data):
            current_app.logger.warning(
                'Admin password change rejected (wrong current password): %s from %s',
                current_user.username, client_ip(),
            )
            flash('Current password is incorrect.', 'danger')
            return redirect(url_for('admin.settings'))
        current_user.set_password(form.new_password.data)
        current_user.failed_login_attempts = 0
        current_user.locked_until = None
        db.session.commit()
        mark_session_verified(current_user)
        current_app.logger.info('Admin password changed: %s from %s', current_user.username, client_ip())
        flash('Password updated successfully.', 'success')
    else:
        for errors in form.errors.values():
            for err in errors:
                flash(err, 'danger')
    return redirect(url_for('admin.settings'))


# ------------------------------ SALESMEN & DEALER TAGS ------------------------------

@admin_bp.route('/salesmen')
@admin_role_required
def salesmen():
    users = (
        User.query.filter(User.role == User.ROLE_SALESMAN)
        .order_by(User.is_active_user.desc(), User.full_name.asc(), User.username.asc())
        .all()
    )
    tags = DealerTag.query.order_by(DealerTag.sort_order.asc(), DealerTag.name.asc()).all()
    return render_template(
        'admin/salesmen.html',
        salesmen=users,
        dealer_tags=tags,
        create_form=SalesmanCreateForm(),
        tag_form=DealerTagForm(),
    )


@admin_bp.route('/salesmen/new', methods=['GET', 'POST'])
@admin_role_required
def salesman_new():
    form = SalesmanCreateForm()
    if form.validate_on_submit():
        username = form.username.data.strip()
        if User.query.filter(db.func.lower(User.username) == username.lower()).first():
            form.username.errors.append('That username is already taken.')
            return render_template('admin/salesman_form.html', form=form, salesman=None, title='Add Salesman'), 422
        user = User(
            username=username,
            role=User.ROLE_SALESMAN,
            full_name=(form.full_name.data or '').strip() or None,
            email=(form.email.data or '').strip() or None,
            phone=format_phone_number(form.phone.data) or None,
            dealer_tag=(form.dealer_tag.data or '').strip() or None,
            is_active_user=bool(form.is_active.data),
            profile_complete=False,
            must_change_password=True,
        )
        user.set_password(form.temporary_password.data)
        db.session.add(user)
        db.session.flush()
        if user.dealer_tag or user.full_name:
            DealerTag.upsert_for_user(user)
        db.session.commit()
        current_app.logger.info('Salesman account created: %s by %s', user.username, current_user.username)
        flash(
            f'Salesman "{user.username}" created. Share the temporary password securely; '
            'they must complete profile setup and two-factor authentication on first login.',
            'success',
        )
        return redirect(url_for('admin.salesmen'))
    return render_template('admin/salesman_form.html', form=form, salesman=None, title='Add Salesman')


@admin_bp.route('/salesmen/<int:id>/edit', methods=['GET', 'POST'])
@admin_role_required
def salesman_edit(id):
    salesman = db.session.get(User, id) or abort(404)
    if not salesman.is_salesman:
        abort(404)
    form = SalesmanEditForm(obj=salesman)
    if form.validate_on_submit():
        salesman.full_name = (form.full_name.data or '').strip() or None
        salesman.email = (form.email.data or '').strip() or None
        salesman.phone = format_phone_number(form.phone.data) or None
        salesman.dealer_tag = (form.dealer_tag.data or '').strip() or None
        salesman.is_active_user = bool(form.is_active.data)
        if form.reset_temporary_password.data:
            salesman.set_password(form.reset_temporary_password.data)
            salesman.must_change_password = True
            salesman.totp_enabled = False
            salesman.totp_secret_encrypted = None
            salesman.totp_last_counter = None
            from app.models import AdminRecoveryCode
            AdminRecoveryCode.query.filter_by(user_id=salesman.id).delete(synchronize_session=False)
        if salesman.dealer_tag or salesman.full_name:
            DealerTag.upsert_for_user(salesman)
        db.session.commit()
        flash('Salesman updated.', 'success')
        return redirect(url_for('admin.salesmen'))
    if request.method == 'GET':
        form.is_active.data = salesman.is_active_user
    return render_template(
        'admin/salesman_form.html', form=form, salesman=salesman, title='Edit Salesman',
    )


@admin_bp.route('/salesmen/<int:id>/deactivate', methods=['POST'])
@admin_role_required
def salesman_deactivate(id):
    salesman = db.session.get(User, id) or abort(404)
    if not salesman.is_salesman:
        abort(404)
    salesman.is_active_user = False
    salesman.auth_version = secrets.token_hex(16)
    db.session.commit()
    flash(f'Salesman "{salesman.username}" deactivated.', 'success')
    return redirect(url_for('admin.salesmen'))


@admin_bp.route('/salesmen/<int:id>/activate', methods=['POST'])
@admin_role_required
def salesman_activate(id):
    salesman = db.session.get(User, id) or abort(404)
    if not salesman.is_salesman:
        abort(404)
    salesman.is_active_user = True
    salesman.failed_login_attempts = 0
    salesman.locked_until = None
    db.session.commit()
    flash(f'Salesman "{salesman.username}" activated.', 'success')
    return redirect(url_for('admin.salesmen'))


@admin_bp.route('/dealer-tags', methods=['POST'])
@admin_role_required
def dealer_tag_create():
    form = DealerTagForm()
    if form.validate_on_submit():
        name = form.name.data.strip()
        existing = DealerTag.query.filter(db.func.lower(DealerTag.name) == name.lower()).first()
        if existing:
            existing.name = name
            existing.is_active = bool(form.is_active.data)
            existing.sort_order = form.sort_order.data or 0
            flash('Dealer tag updated.', 'success')
        else:
            db.session.add(DealerTag(
                name=name,
                is_active=bool(form.is_active.data),
                sort_order=form.sort_order.data or 0,
            ))
            flash('Dealer tag saved for quick-select.', 'success')
        db.session.commit()
    else:
        for errors in form.errors.values():
            for err in errors:
                flash(err, 'danger')
    return redirect(url_for('admin.salesmen'))


@admin_bp.route('/dealer-tags/<int:id>/toggle', methods=['POST'])
@admin_role_required
def dealer_tag_toggle(id):
    tag = db.session.get(DealerTag, id) or abort(404)
    tag.is_active = not tag.is_active
    db.session.commit()
    flash(f'Dealer tag "{tag.name}" {"enabled" if tag.is_active else "disabled"}.', 'success')
    return redirect(url_for('admin.salesmen'))


@admin_bp.route('/dealer-tags/<int:id>/delete', methods=['POST'])
@admin_role_required
def dealer_tag_delete(id):
    tag = db.session.get(DealerTag, id) or abort(404)
    name = tag.name
    db.session.delete(tag)
    db.session.commit()
    flash(f'Dealer tag "{name}" deleted.', 'success')
    return redirect(url_for('admin.salesmen'))


# ------------------------------ HELPERS ------------------------------

def _maybe_publish_vehicle_to_facebook(vehicle, *, is_new: bool, force: bool = False):
    """Post to Facebook Page when checkbox forced or auto-post settings match."""
    try:
        if vehicle.is_coming_soon:
            if force:
                flash('Coming Soon vehicles are not posted to Facebook until they are ready for sale.', 'info')
            return
        if force:
            result = post_vehicle_to_page(vehicle, force=True)
            apply_publish_result(vehicle, result)
            db.session.commit()
        else:
            result = maybe_auto_post_vehicle(vehicle, is_new=is_new)
            if result is None:
                return
            db.session.commit()

        if result.ok:
            flash(f'Facebook Page post created (id: {result.post_id}).', 'success')
        elif result.skipped:
            # Quiet skip for auto path; warn when user checked the box
            if force:
                flash(result.error or 'Facebook post skipped.', 'warning')
        else:
            flash(f'Facebook post failed: {result.error}', 'warning')
    except Exception as exc:
        current_app.logger.exception('Facebook publish hook failed')
        flash(f'Facebook post error: {exc}', 'warning')


def _vehicle_suggestion_catalog():
    """Build make/model/trim/etc suggestions from catalog + existing inventory."""
    def distinct_col(column):
        rows = (
            db.session.query(column)
            .filter(column.isnot(None), column != '')
            .distinct()
            .all()
        )
        return [r[0] for r in rows if r and r[0]]

    feature_values = []
    for (raw,) in db.session.query(Vehicle.features).filter(
        Vehicle.features.isnot(None), Vehicle.features != ''
    ).all():
        for part in str(raw).split(','):
            part = part.strip()
            if part:
                feature_values.append(part)

    make_model_pairs = [
        (m, mo)
        for m, mo in db.session.query(Vehicle.make, Vehicle.model)
        .filter(Vehicle.make.isnot(None), Vehicle.model.isnot(None))
        .distinct()
        .all()
        if m and mo
    ]
    make_model_trim_triples = [
        (m, mo, t)
        for m, mo, t in db.session.query(Vehicle.make, Vehicle.model, Vehicle.trim)
        .filter(
            Vehicle.make.isnot(None),
            Vehicle.model.isnot(None),
            Vehicle.trim.isnot(None),
            Vehicle.trim != '',
        )
        .distinct()
        .all()
        if m and mo and t
    ]

    return build_vehicle_catalog({
        'make': distinct_col(Vehicle.make),
        'model': distinct_col(Vehicle.model),
        'trim': distinct_col(Vehicle.trim),
        'body_style': distinct_col(Vehicle.body_style),
        'transmission': distinct_col(Vehicle.transmission),
        'drivetrain': distinct_col(Vehicle.drivetrain),
        'fuel_type': distinct_col(Vehicle.fuel_type),
        'engine': distinct_col(Vehicle.engine),
        'exterior_color': distinct_col(Vehicle.exterior_color),
        'interior_color': distinct_col(Vehicle.interior_color),
        'features': feature_values,
        'make_model_pairs': make_model_pairs,
        'make_model_trim_triples': make_model_trim_triples,
    })


def _safety_ratings_from_form(form):
    raw = (form.vin_decode_data.data or '').strip()
    if not raw:
        return None
    try:
        decoded = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(decoded, dict):
        return None
    ratings = decoded.get('SafetyRatings')
    return ratings if isinstance(ratings, dict) and ratings else None


def _vehicle_from_form(form):
    vehicle = Vehicle(
        year=form.year.data,
        make=form.make.data.strip(),
        model=form.model.data.strip(),
        trim=form.trim.data.strip() if form.trim.data else None,
        vin=form.vin.data.strip().upper() if form.vin.data else None,
        vin_decode_data=(
            form.vin_decode_data.data.strip() if form.vin_decode_data.data else None
        ),
        stock_number=form.stock_number.data.strip().upper() if form.stock_number.data else None,
        price=form.price.data,
        sale_price=form.sale_price.data,
        market_value=form.market_value.data,
        mileage=form.mileage.data,
        condition=form.condition.data,
        title_status=form.title_status.data,
        reconstructed=form.reconstructed.data or 'auto',
        status=form.status.data,
        is_coming_soon=bool(form.is_coming_soon.data and form.status.data == 'available'),
        body_style=form.body_style.data.strip() if form.body_style.data else None,
        exterior_color=form.exterior_color.data.strip() if form.exterior_color.data else None,
        interior_color=form.interior_color.data.strip() if form.interior_color.data else None,
        engine=form.engine.data.strip() if form.engine.data else None,
        transmission=form.transmission.data.strip() if form.transmission.data else None,
        drivetrain=form.drivetrain.data or None,
        fuel_type=form.fuel_type.data.strip() if form.fuel_type.data else None,
        mpg_city=form.mpg_city.data,
        mpg_highway=form.mpg_highway.data,
        mpg_combined=form.mpg_combined.data,
        doors=form.doors.data,
        passenger_capacity=form.passenger_capacity.data,
        gvwr=form.gvwr.data.strip() if form.gvwr.data else None,
        description=form.description.data,
        features=form.features.data,
        exterior_features=form.exterior_features.data,
        interior_features=form.interior_features.data,
        entertainment_features=form.entertainment_features.data,
        mechanical_features=form.mechanical_features.data,
        safety_features=form.safety_features.data,
        additional_specifications=form.additional_specifications.data,
        seo_title=form.seo_title.data,
        seo_description=form.seo_description.data,
        meta_keywords=form.meta_keywords.data,
    )
    apply_nhtsa_safety_ratings_to_vehicle(vehicle, _safety_ratings_from_form(form))
    return vehicle


def _apply_vehicle_form(vehicle, form):
    vehicle.year = form.year.data
    vehicle.make = form.make.data.strip()
    vehicle.model = form.model.data.strip()
    vehicle.trim = form.trim.data.strip() if form.trim.data else None
    vehicle.vin = form.vin.data.strip().upper() if form.vin.data else None
    vehicle.vin_decode_data = (
        form.vin_decode_data.data.strip() if form.vin_decode_data.data else None
    )
    apply_nhtsa_safety_ratings_to_vehicle(vehicle, _safety_ratings_from_form(form))
    vehicle.stock_number = form.stock_number.data.strip().upper() if form.stock_number.data else None
    vehicle.price = form.price.data
    vehicle.sale_price = form.sale_price.data
    vehicle.market_value = form.market_value.data
    vehicle.mileage = form.mileage.data
    vehicle.condition = form.condition.data
    vehicle.title_status = form.title_status.data
    vehicle.reconstructed = form.reconstructed.data or 'auto'
    vehicle.status = form.status.data
    vehicle.is_coming_soon = bool(form.is_coming_soon.data and form.status.data == 'available')
    vehicle.body_style = form.body_style.data.strip() if form.body_style.data else None
    vehicle.exterior_color = form.exterior_color.data.strip() if form.exterior_color.data else None
    vehicle.interior_color = form.interior_color.data.strip() if form.interior_color.data else None
    vehicle.engine = form.engine.data.strip() if form.engine.data else None
    vehicle.transmission = form.transmission.data.strip() if form.transmission.data else None
    vehicle.drivetrain = form.drivetrain.data or None
    vehicle.fuel_type = form.fuel_type.data.strip() if form.fuel_type.data else None
    vehicle.mpg_city = form.mpg_city.data
    vehicle.mpg_highway = form.mpg_highway.data
    vehicle.mpg_combined = form.mpg_combined.data
    vehicle.doors = form.doors.data
    vehicle.passenger_capacity = form.passenger_capacity.data
    vehicle.gvwr = form.gvwr.data.strip() if form.gvwr.data else None
    vehicle.description = form.description.data
    vehicle.features = form.features.data
    vehicle.exterior_features = form.exterior_features.data
    vehicle.interior_features = form.interior_features.data
    vehicle.entertainment_features = form.entertainment_features.data
    vehicle.mechanical_features = form.mechanical_features.data
    vehicle.safety_features = form.safety_features.data
    vehicle.additional_specifications = form.additional_specifications.data
    vehicle.seo_title = form.seo_title.data
    vehicle.seo_description = form.seo_description.data
    vehicle.meta_keywords = form.meta_keywords.data


def _apply_video_to_vehicle(vehicle, form, video_file):
    """Apply video upload/URL/removal from the vehicle form (one video per vehicle).

    File upload takes precedence over the pasted URL. The background worker keeps
    the current video until compression succeeds, then removes the old local file.
    """
    if form.remove_video.data:
        cancel_video_jobs(vehicle)
        delete_local_video_file(vehicle.video_url)
        vehicle.video_url = None
        return
    if video_file and getattr(video_file, 'filename', None):
        try:
            stage_video_upload(vehicle, video_file)
        except VideoUploadError as exc:
            current_app.logger.warning('Video upload rejected for vehicle %s: %s', vehicle.id, exc)
            flash(str(exc) + ' The existing video, if any, was kept.', 'warning')
        else:
            flash('Video uploaded and queued for background compression. Check the edit page for its status.', 'info')
        return
    new_url = (form.video_url.data or '').strip() or None
    if new_url != vehicle.video_url or vehicle.status == 'sold':
        cancel_video_jobs(vehicle)
    if new_url != vehicle.video_url:
        delete_local_video_file(vehicle.video_url)
        vehicle.video_url = new_url


def _handle_vehicle_images(vehicle, files, *, notify=True):
    existing = list(vehicle.images or [])
    order_offset = len(existing)
    new_image_ids = []
    failed_names = []
    for idx, file in enumerate(files):
        if not file or not getattr(file, 'filename', None):
            continue
        filename, width, height = save_uploaded_image(file, subfolder='vehicles')
        if not filename:
            failed_names.append(os.path.basename(file.filename))
            continue
        is_primary = not any(i.is_primary for i in existing)
        img = VehicleImage(
            vehicle_id=vehicle.id,
            filename=filename,
            is_primary=is_primary,
            order_index=order_offset + idx,
            width=width,
            height=height,
            highlight_status='pending',
        )
        db.session.add(img)
        db.session.flush()
        existing.append(img)
        if img.id:
            new_image_ids.append(img.id)
    db.session.commit()
    if failed_names and notify:
        flash(
            f"Could not save {len(failed_names)} photo(s): {', '.join(failed_names)}. "
            'These photos were not added to the listing. Try uploading them again as JPEG images.',
            'warning' if new_image_ids else 'danger',
        )
    # Enqueue analysis outside the image commit so upload latency stays low
    if new_image_ids and current_app.config.get('PHOTO_HIGHLIGHTS_ENABLED', True) \
            and current_app.config.get('PHOTO_HIGHLIGHTS_AUTO_ENQUEUE', True):
        for image_id in new_image_ids:
            try:
                enqueue_image_highlight_job(image_id, force=False)
            except Exception as exc:
                current_app.logger.warning(
                    'Failed to enqueue highlight job for image %s: %s', image_id, exc
                )
    return new_image_ids, failed_names


def _enqueue_highlights_for_vehicle(vehicle, force=False):
    """Queue first-time photo analyses; reruns require an explicit force request."""
    if not vehicle or not current_app.config.get('PHOTO_HIGHLIGHTS_ENABLED', True):
        return
    if not current_app.config.get('PHOTO_HIGHLIGHTS_AUTO_ENQUEUE', True) and not force:
        return
    try:
        enqueue_vehicle_highlight_jobs(vehicle.id, force=force, only_missing=not force)
    except Exception as exc:
        current_app.logger.warning(
            'Highlight enqueue failed for vehicle %s: %s', vehicle.id, exc
        )


def _delete_vehicle_image_file(image):
    try:
        base = os.path.join(current_app.config['UPLOAD_FOLDER'], 'vehicles')
        # basename() keeps a tampered DB filename from escaping the uploads dir
        stored = os.path.basename(image.filename or '')
        if not stored:
            return
        path = os.path.join(base, stored)
        if os.path.exists(path):
            os.remove(path)
        # Remove responsive variants if present
        if '.' in stored:
            name, ext = stored.rsplit('.', 1)
            for label in current_app.config.get('IMAGE_WIDTHS', {}):
                if label == 'detail':
                    continue
                variant = os.path.join(base, f'{name}_{label}.{ext}')
                if os.path.exists(variant):
                    os.remove(variant)
    except OSError:
        pass


def _delete_vehicle_image(image):
    _delete_vehicle_image_file(image)
    db.session.delete(image)


def _delete_carfax_file(filename):
    try:
        path = os.path.join(current_app.config['UPLOAD_FOLDER'], 'carfax', os.path.basename(filename))
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
