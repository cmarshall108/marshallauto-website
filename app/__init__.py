import ipaddress
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from dotenv import load_dotenv
from flask import Flask, Request, abort, current_app, redirect, request
from flask_login import LoginManager
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect
from markupsafe import Markup
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

# Project-root .env (cwd-independent). DOTENV_PATH can override.
_ROOT = Path(__file__).resolve().parent.parent
_ENV_PATH = Path(os.environ.get('DOTENV_PATH') or _ROOT / '.env')
load_dotenv(_ENV_PATH if _ENV_PATH.is_file() else _ROOT / '.env')

from config import get_config
from app.utils import (
    format_currency, format_mileage, format_mileage_badge, format_price,
    is_low_mileage,
    sanitize_blog_html,
    to_dealership_time,
)

# Reasonably strict CSP covering the third-party origins this site actually loads
# (Bootstrap/fonts CDN, GTM/GA4, Facebook Pixel, Google Maps embed, YouTube/Vimeo video embeds).
# Inline scripts are still allowed ('unsafe-inline') because several first-party bootstrap/
# analytics snippets are inline; tightening further would require a nonce-based rewrite.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://www.googletagmanager.com "
    "https://www.google-analytics.com https://connect.facebook.net; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
    "font-src 'self' https://fonts.gstatic.com https://cdn.jsdelivr.net data:; "
    "img-src 'self' data: https: blob:; "
    "connect-src 'self' http://127.0.0.1:8765 http://127.0.0.1:8766 http://127.0.0.1:8767 "
    "http://127.0.0.1:8768 http://127.0.0.1:8769 http://127.0.0.1:8770 "
    "http://127.0.0.1:8771 http://127.0.0.1:8772 http://127.0.0.1:8773 "
    "http://127.0.0.1:8774 http://127.0.0.1:8775 https://www.google-analytics.com "
    "https://www.googletagmanager.com https://region1.google-analytics.com; "
    "frame-src 'self' https://www.googletagmanager.com https://www.google.com https://maps.google.com "
    "https://www.youtube-nocookie.com https://player.vimeo.com; "
    "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self';"
)

db = SQLAlchemy()
migrate = Migrate()
login_manager = LoginManager()
csrf = CSRFProtect()

# Backwards-compatible password helpers (Werkzeug, not bcrypt)
password_hasher = type('PasswordHasher', (), {
    'generate_password_hash': staticmethod(generate_password_hash),
    'check_password_hash': staticmethod(check_password_hash),
})()
# Keep old name so existing imports of `bcrypt` continue to work
bcrypt = password_hasher


class MediaUploadRequest(Request):
    @property
    def max_content_length(self):
        limit = super().max_content_length
        if self.endpoint == 'admin.vehicle_media_upload':
            media_limit = current_app.config['MEDIA_UPLOAD_MAX_CONTENT_LENGTH']
            return min(limit, media_limit) if limit is not None else media_limit
        if self.endpoint == 'main.financing_apply':
            form_limit = current_app.config['FINANCING_MAX_CONTENT_LENGTH']
            return min(limit, form_limit) if limit is not None else form_limit
        return limit


def create_app(config_class=None):
    if config_class is None:
        config_class = get_config()

    app = Flask(__name__, static_folder='static', template_folder='templates')
    app.request_class = MediaUploadRequest
    app.config.from_object(config_class)

    if hasattr(config_class, 'init_app'):
        config_class.init_app(app)
    from app.platform import init_error_tracking
    init_error_tracking(app)

    # Trust X-Forwarded-* headers behind reverse proxies (Heroku, nginx, etc.)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    @app.before_request
    def redirect_ip_host_to_canonical_domain():
        if not app.config.get('CANONICAL_IP_REDIRECT') or request.method not in ('GET', 'HEAD'):
            return None

        canonical = urlsplit(app.config.get('SITE_URL') or '')
        request_host = urlsplit(request.host_url).hostname
        if not canonical.hostname or not request_host:
            return None
        try:
            requested_ip = ipaddress.ip_address(request_host)
        except ValueError:
            return None
        try:
            if requested_ip == ipaddress.ip_address(canonical.hostname):
                return None
        except ValueError:
            pass

        target = urlunsplit((
            canonical.scheme,
            canonical.netloc,
            request.path,
            request.query_string.decode('latin-1'),
            '',
        ))
        return redirect(target, code=301)

    # Ensure upload directories exist
    os.makedirs(os.path.join(app.config['UPLOAD_FOLDER'], 'vehicles'), exist_ok=True)
    os.makedirs(os.path.join(app.config['UPLOAD_FOLDER'], 'carfax'), exist_ok=True)
    os.makedirs(os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], 'licenses'), mode=0o700, exist_ok=True)
    os.makedirs(os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], 'rebuild_receipts'), mode=0o700, exist_ok=True)
    os.makedirs(
        os.path.join(app.config['PRIVATE_UPLOAD_FOLDER'], 'financing_applications'),
        mode=0o700, exist_ok=True,
    )

    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)

    csrf.init_app(app)

    login_manager.login_view = 'admin.login'
    login_manager.login_message = 'Please log in to access the admin panel.'
    login_manager.login_message_category = 'warning'
    login_manager.session_protection = 'strong'

    from app.models import User

    @login_manager.user_loader
    def load_user(user_id):
        from app.two_factor import session_verified
        try:
            user = db.session.get(User, int(user_id))
        except (TypeError, ValueError):
            return None
        return user if user and user.is_active and session_verified(user) else None

    @app.before_request
    def protect_carfax_static_files():
        """Apply listing visibility rules to PDFs requested through Flask's static route."""
        if request.endpoint != 'static':
            return None
        filename = (request.view_args or {}).get('filename', '')
        prefix = 'uploads/carfax/'
        if not filename.startswith(prefix):
            return None
        stored_filename = filename[len(prefix):]
        if not stored_filename or '/' in stored_filename or '\\' in stored_filename:
            abort(404)
        from app.models import CarfaxReport, Vehicle
        report = CarfaxReport.query.filter_by(filename=stored_filename).first()
        if not report:
            abort(404)
        vehicle = db.session.get(Vehicle, report.vehicle_id)
        if not vehicle:
            abort(404)
        from flask_login import current_user
        is_public_listing = vehicle.status == 'available' and not vehicle.is_coming_soon
        if not is_public_listing and not current_user.is_authenticated:
            abort(404)
        return None

    from app.admin import admin_bp
    from app import admin_tools, dealercenter_admin, software_admin  # noqa: F401  (add their routes to admin_bp)
    from app.routes import analytics_collect, inject_globals, main

    app.register_blueprint(main)
    app.register_blueprint(admin_bp, url_prefix='/admin')
    from app.chat import chat_bp
    app.register_blueprint(chat_bp)
    from app.software_billing import register_commands as register_software_commands
    from app.software_routes import software_bp
    app.register_blueprint(software_bp)
    register_software_commands(app)
    from app.two_factor import register_commands
    register_commands(app)
    from app.buyer_guides import register_commands as register_buyer_guide_commands
    register_buyer_guide_commands(app)
    from app.vin_backfill import register_commands as register_vin_backfill_commands
    register_vin_backfill_commands(app)
    from app.coming_soon_stock_photos import (
        existing_stock_photo_filename,
        register_commands as register_coming_soon_photo_commands,
    )
    register_coming_soon_photo_commands(app)
    from app.backup import register_commands as register_backup_commands
    register_backup_commands(app)
    from app.outreach import register_commands as register_outreach_commands
    register_outreach_commands(app)

    # Public analytics beacon (sendBeacon / no form token)
    csrf.exempt(analytics_collect)

    # App-level context processor so error handlers (404/500) also get
    # site_setting / business_* vars used by base.html.
    app.context_processor(inject_globals)

    # Template filters and globals
    app.jinja_env.filters['format_price'] = format_price
    app.jinja_env.filters['format_currency'] = format_currency
    app.jinja_env.filters['format_mileage'] = format_mileage
    app.jinja_env.filters['format_mileage_badge'] = format_mileage_badge
    app.jinja_env.filters['to_dealership_time'] = to_dealership_time
    app.jinja_env.filters['is_low_mileage'] = is_low_mileage
    app.jinja_env.filters['sanitize_blog_html'] = (
        lambda value: Markup(sanitize_blog_html(value))
    )
    app.jinja_env.globals['is_low_mileage'] = is_low_mileage

    # Cache-busted static asset URLs: static files are cached for a week (immutable)
    # by set_security_headers below, so CSS/JS edits need a version query string or
    # visitors silently keep serving the old file until that cache expires.
    def asset_url(filename):
        from flask import url_for
        try:
            path = os.path.join(app.static_folder, filename)
            version = str(int(os.path.getmtime(path)))
        except OSError:
            version = '0'
        return f"{url_for('static', filename=filename)}?v={version}"

    app.jinja_env.globals['asset_url'] = asset_url
    app.jinja_env.globals['existing_stock_photo_filename'] = existing_stock_photo_filename

    # Security headers
    @app.after_request
    def set_security_headers(response):
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
        response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
        response.headers.setdefault('Permissions-Policy', 'geolocation=(), microphone=(), camera=(self)')
        response.headers.setdefault('Content-Security-Policy', CONTENT_SECURITY_POLICY)
        if request.is_secure:
            response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
        if request.endpoint in {
            'main.financing', 'main.financing_apply', 'main.financing_received',
        }:
            response.headers['Cache-Control'] = 'private, no-store, max-age=0'
            response.headers['Pragma'] = 'no-cache'
            response.headers['Referrer-Policy'] = 'same-origin'
            response.headers['Content-Security-Policy'] = (
                "default-src 'self'; "
                "script-src 'self'; "
                "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com "
                "https://cdn.jsdelivr.net; "
                "font-src 'self' https://fonts.gstatic.com https://cdn.jsdelivr.net data:; "
                "img-src 'self' data:; connect-src 'self'; "
                "object-src 'none'; base-uri 'self'; form-action 'self'; "
                "frame-src 'none'; frame-ancestors 'self';"
            )
        if request.path.startswith('/software/'):
            # Buying starts with a form here that leads to Stripe's page, which 'self' would block.
            response.headers['Content-Security-Policy'] = CONTENT_SECURITY_POLICY.replace(
                "form-action 'self';",
                "form-action 'self' https://checkout.stripe.com https://billing.stripe.com;")
        if request.path.startswith('/static/uploads/carfax/'):
            response.headers['Cache-Control'] = 'private, no-store'
            response.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
        # Cache static assets aggressively; HTML stays short-lived
        elif request_is_static(response):
            response.headers.setdefault('Cache-Control', 'public, max-age=604800, immutable')
        return response

    def request_is_static(response):
        from flask import request
        return request.path.startswith('/static/') and response.status_code == 200

    # Error handlers
    from app.routes import internal_server_error, page_not_found
    from werkzeug.exceptions import RequestEntityTooLarge
    from flask_wtf.csrf import CSRFError

    app.register_error_handler(404, page_not_found)
    app.register_error_handler(500, internal_server_error)

    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        from flask import flash, jsonify, redirect, request, session, url_for
        message = 'Your session expired or the security token was missing. Please try that again.'
        # The flashed message is deliberately generic, so log the specific reason
        # (token missing / session token missing / mismatch / expired / missing referrer)
        # to make these failures diagnosable without exposing token values.
        app.logger.warning(
            'CSRF validation failed on %s %s (endpoint=%s): %s '
            '[session_seed=%s, session_keys=%d, form_token=%s, cookie=%s, referrer=%s]',
            request.method, request.path, request.endpoint, e.description,
            'present' if session.get('csrf_token') else 'missing',
            len(session),
            'present' if request.form.get('csrf_token') else 'missing',
            'present' if request.cookies.get(app.config['SESSION_COOKIE_NAME']) else 'missing',
            'present' if request.referrer else 'missing',
        )
        wants_json = (
            request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            or request.accept_mimetypes.best == 'application/json'
        )
        if wants_json:
            return jsonify({'success': False, 'message': message}), 400
        flash(message, 'danger')
        # Prefer staying on the admin auth flow when Referer was stripped (e.g. no-referrer).
        if request.path.startswith('/admin/login'):
            return redirect(request.path)
        if request.path.startswith('/admin/'):
            return redirect(request.referrer or url_for('admin.login'))
        return redirect(request.referrer or url_for('main.index'))

    @app.errorhandler(RequestEntityTooLarge)
    def request_entity_too_large(e):
        from flask import flash, jsonify, redirect, request, url_for
        limit_mb = int((request.max_content_length or 0) / (1024 * 1024))
        message = (
            f'Upload too large. Maximum total size is {limit_mb}MB per request. '
            'Try fewer photos at a time, compress the file, or use a video URL.'
        )
        if request.accept_mimetypes.best == 'application/json':
            return jsonify(success=False, message=message), 413
        # Prefer a flash + redirect back to the admin form when possible
        if request.path.startswith('/admin'):
            flash(message, 'danger')
            referrer = request.referrer
            if referrer:
                return redirect(referrer)
            return redirect(url_for('admin.dashboard'))
        return message, 413

    # Health check (no DB dependency for basic liveness)
    @app.get('/healthz')
    def healthz():
        # ?deep=1 also verifies the database, used by the deploy rollback gate.
        from flask import request
        if request.args.get('deep'):
            from sqlalchemy import text
            try:
                db.session.execute(text('SELECT 1'))
            except Exception as exc:
                app.logger.error('Deep health check failed: %s', exc)
                return {'status': 'error', 'database': 'unavailable'}, 503
            return {'status': 'ok', 'database': 'ok'}, 200
        return {'status': 'ok'}, 200

    # Bootstrap schema + defaults (safe for SQLite/dev; production should use migrations)
    with app.app_context():
        if not app.config.get('TESTING'):
            db.create_all()
            _ensure_schema_columns(app)
            # Guarded individually: a pending `flask db upgrade` (schema not yet caught up
            # with the models below) must not prevent the app — and thus the migration
            # command itself — from loading.
            try:
                _ensure_admin_exists(app)
            except Exception as e:
                app.logger.warning('Admin bootstrap skipped (schema pending migration?): %s', e)
            try:
                _ensure_default_settings()
            except Exception as e:
                app.logger.warning('Default settings bootstrap skipped: %s', e)

    return app


def _ensure_schema_columns(app):
    """
    Lightweight additive schema fixes for columns added after initial create_all
    without a full migration history (SQLite-friendly).

    Each ALTER is independent and ignores "duplicate column" races (multi-worker boot).
    """
    from sqlalchemy import inspect, text
    from sqlalchemy.exc import OperationalError, ProgrammingError

    def _add_column(conn, table_name, column_name, ddl):
        # Re-check immediately before ALTER to reduce multi-process races.
        cols = {c['name'] for c in inspect(conn).get_columns(table_name)}
        if column_name in cols:
            return
        try:
            conn.execute(text(ddl))
        except (OperationalError, ProgrammingError) as exc:
            msg = str(exc).lower()
            if 'duplicate column' in msg or 'already exists' in msg:
                return
            raise

    try:
        inspector = inspect(db.engine)
        tables = set(inspector.get_table_names())
        if 'vehicle_images' in tables:
            with db.engine.begin() as conn:
                _add_column(conn, 'vehicle_images', 'width',
                            'ALTER TABLE vehicle_images ADD COLUMN width INTEGER')
                _add_column(conn, 'vehicle_images', 'height',
                            'ALTER TABLE vehicle_images ADD COLUMN height INTEGER')
                _add_column(
                    conn, 'vehicle_images', 'highlight_status',
                    "ALTER TABLE vehicle_images ADD COLUMN highlight_status VARCHAR(20) "
                    "DEFAULT 'pending' NOT NULL",
                )
                _add_column(conn, 'vehicle_images', 'highlight_error',
                            'ALTER TABLE vehicle_images ADD COLUMN highlight_error VARCHAR(500)')
                _add_column(conn, 'vehicle_images', 'highlight_scene',
                            'ALTER TABLE vehicle_images ADD COLUMN highlight_scene VARCHAR(64)')
                _add_column(conn, 'vehicle_images', 'highlight_analyzed_at',
                            'ALTER TABLE vehicle_images ADD COLUMN highlight_analyzed_at DATETIME')
                _add_column(conn, 'vehicle_images', 'highlight_version',
                            'ALTER TABLE vehicle_images ADD COLUMN highlight_version INTEGER')
        if 'vehicles' in tables:
            with db.engine.begin() as conn:
                _add_column(
                    conn, 'vehicles', 'title_status',
                    "ALTER TABLE vehicles ADD COLUMN title_status VARCHAR(20) "
                    "DEFAULT 'clean' NOT NULL",
                )
                _add_column(conn, 'vehicles', 'meta_keywords',
                            'ALTER TABLE vehicles ADD COLUMN meta_keywords VARCHAR(255)')
                _add_column(conn, 'vehicles', 'facebook_post_id',
                            'ALTER TABLE vehicles ADD COLUMN facebook_post_id VARCHAR(64)')
                _add_column(conn, 'vehicles', 'facebook_posted_at',
                            'ALTER TABLE vehicles ADD COLUMN facebook_posted_at DATETIME')
                _add_column(conn, 'vehicles', 'facebook_last_error',
                            'ALTER TABLE vehicles ADD COLUMN facebook_last_error VARCHAR(500)')
                _add_column(conn, 'vehicles', 'facebook_last_status',
                            'ALTER TABLE vehicles ADD COLUMN facebook_last_status VARCHAR(32)')
                _add_column(conn, 'vehicles', 'previous_price',
                            'ALTER TABLE vehicles ADD COLUMN previous_price NUMERIC(10, 2)')
                _add_column(conn, 'vehicles', 'price_dropped_at',
                            'ALTER TABLE vehicles ADD COLUMN price_dropped_at DATETIME')
                _add_column(conn, 'vehicles', 'salesperson',
                            'ALTER TABLE vehicles ADD COLUMN salesperson VARCHAR(128)')
        if 'reviews' in tables:
            with db.engine.begin() as conn:
                _add_column(conn, 'reviews', 'source',
                            'ALTER TABLE reviews ADD COLUMN source VARCHAR(64)')
                _add_column(conn, 'reviews', 'source_url',
                            'ALTER TABLE reviews ADD COLUMN source_url VARCHAR(1024)')
                _add_column(
                    conn, 'reviews', 'is_featured',
                    'ALTER TABLE reviews ADD COLUMN is_featured BOOLEAN DEFAULT 0 NOT NULL',
                )
        if 'leads' in tables:
            with db.engine.begin() as conn:
                for col, ddl in [
                    ('utm_source', 'ALTER TABLE leads ADD COLUMN utm_source VARCHAR(128)'),
                    ('utm_medium', 'ALTER TABLE leads ADD COLUMN utm_medium VARCHAR(128)'),
                    ('utm_campaign', 'ALTER TABLE leads ADD COLUMN utm_campaign VARCHAR(128)'),
                    ('utm_term', 'ALTER TABLE leads ADD COLUMN utm_term VARCHAR(128)'),
                    ('utm_content', 'ALTER TABLE leads ADD COLUMN utm_content VARCHAR(128)'),
                    ('gclid', 'ALTER TABLE leads ADD COLUMN gclid VARCHAR(255)'),
                    ('fbclid', 'ALTER TABLE leads ADD COLUMN fbclid VARCHAR(255)'),
                    ('landing_path', 'ALTER TABLE leads ADD COLUMN landing_path VARCHAR(512)'),
                    ('referrer', 'ALTER TABLE leads ADD COLUMN referrer VARCHAR(512)'),
                    ('is_spam', 'ALTER TABLE leads ADD COLUMN is_spam BOOLEAN DEFAULT 0 NOT NULL'),
                    ('spam_score', 'ALTER TABLE leads ADD COLUMN spam_score INTEGER DEFAULT 0 NOT NULL'),
                    ('spam_reasons', 'ALTER TABLE leads ADD COLUMN spam_reasons VARCHAR(512)'),
                ]:
                    _add_column(conn, 'leads', col, ddl)
        if 'user' in tables:
            with db.engine.begin() as conn:
                for col, ddl in [
                    ("role", "ALTER TABLE user ADD COLUMN role VARCHAR(20) DEFAULT 'admin' NOT NULL"),
                    ('full_name', 'ALTER TABLE user ADD COLUMN full_name VARCHAR(128)'),
                    ('email', 'ALTER TABLE user ADD COLUMN email VARCHAR(120)'),
                    ('phone', 'ALTER TABLE user ADD COLUMN phone VARCHAR(32)'),
                    ('dealer_tag', 'ALTER TABLE user ADD COLUMN dealer_tag VARCHAR(64)'),
                    (
                        'profile_complete',
                        'ALTER TABLE user ADD COLUMN profile_complete BOOLEAN DEFAULT 1 NOT NULL',
                    ),
                    (
                        'must_change_password',
                        'ALTER TABLE user ADD COLUMN must_change_password BOOLEAN DEFAULT 0 NOT NULL',
                    ),
                    ('totp_secret_encrypted', 'ALTER TABLE user ADD COLUMN totp_secret_encrypted TEXT'),
                    (
                        'totp_enabled',
                        'ALTER TABLE user ADD COLUMN totp_enabled BOOLEAN DEFAULT 0 NOT NULL',
                    ),
                    ('totp_last_counter', 'ALTER TABLE user ADD COLUMN totp_last_counter BIGINT'),
                    ('auth_version', 'ALTER TABLE user ADD COLUMN auth_version VARCHAR(32)'),
                    (
                        'failed_login_attempts',
                        'ALTER TABLE user ADD COLUMN failed_login_attempts INTEGER DEFAULT 0 NOT NULL',
                    ),
                    ('locked_until', 'ALTER TABLE user ADD COLUMN locked_until DATETIME'),
                    ('last_login_at', 'ALTER TABLE user ADD COLUMN last_login_at DATETIME'),
                    ('last_login_ip', 'ALTER TABLE user ADD COLUMN last_login_ip VARCHAR(64)'),
                ]:
                    _add_column(conn, 'user', col, ddl)
    except Exception as e:
        app.logger.warning('Schema ensure skipped: %s', e)


def _ensure_admin_exists(app):
    from app.models import User
    username = app.config['ADMIN_USERNAME']
    existing = User.query.filter_by(username=username).first()
    if existing:
        # Keep the bootstrap admin elevated if an older DB had no role column default applied.
        if not existing.role:
            existing.role = User.ROLE_ADMIN
            db.session.commit()
        return
    user = User(
        username=username,
        role=User.ROLE_ADMIN,
        profile_complete=True,
        must_change_password=False,
    )
    user.set_password(app.config['ADMIN_PASSWORD'])
    db.session.add(user)
    db.session.commit()


def _ensure_default_settings():
    from app.models import SiteSetting
    defaults = {
        'site_title': 'Marshall Auto, LLC',
        'site_tagline': 'Quality Used Cars You Can Trust',
        'meta_description': 'Marshall Auto, LLC is a used car dealer in Sanford, NC offering quality pre-owned vehicles and financing through Lendmark Financial Services. Visit us to apply for a vehicle you are interested in; approval and terms vary.',
        'meta_keywords': 'used cars Sanford NC, used car dealer Sanford, pre-owned vehicles, car dealership, auto sales, financing, CarFax, Marshall Auto LLC',
        'facebook_page_id': '',
        'facebook_page_access_token': '',
        'facebook_page_posting_enabled': 'false',
        'facebook_auto_post_on_create': 'false',
        'facebook_auto_post_on_edit': 'false',
        'about_text': 'Marshall Auto, LLC is a family-owned used car dealership in Sanford, NC committed to transparent pricing, quality vehicles, and exceptional customer service. Every vehicle on our lot is inspected, and CarFax history reports are available on qualifying vehicles.',
        'home_hero_title': 'Used Cars for Sale in Sanford, NC',
        'home_hero_subtitle': 'Browse our hand-picked inventory of quality used cars, trucks, and SUVs in Sanford, NC. Financing is available through Lendmark Financial Services.',
        'google_search_console': '',
        'google_analytics_id': '',
        'google_tag_id': '',
        'facebook_pixel_id': '',
        'facebook_app_id': '',
        'twitter_handle': '',
        'instagram_url': '',
        'facebook_url': '',
        'youtube_url': '',
        'google_business_url': 'https://share.google/jRec671UblSEwqZTa',
        'google_place_id': '',
        'google_rating': '',
        'google_review_count': '',
        'business_latitude': '35.4438494',
        'business_longitude': '-79.1374067',
    }
    changed = False
    for key, value in defaults.items():
        if not SiteSetting.query.filter_by(key=key).first():
            db.session.add(SiteSetting(key=key, value=value))
            changed = True
    if changed:
        db.session.commit()
    SiteSetting.invalidate_cache()
    SiteSetting.load_all()
