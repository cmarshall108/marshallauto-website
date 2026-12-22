import os
from datetime import timedelta

basedir = os.path.abspath(os.path.dirname(__file__))


def _normalize_database_url(url):
    """Normalize legacy postgres:// URLs used by some hosts (e.g. Heroku)."""
    if url and url.startswith('postgres://'):
        return url.replace('postgres://', 'postgresql://', 1)
    return url


class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY') or 'dev-secret-key-change-in-production'
    SQLALCHEMY_DATABASE_URI = _normalize_database_url(
        os.environ.get('DATABASE_URL') or 'sqlite:///marshall_auto.db'
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        'pool_pre_ping': True,
    }

    # Session / cookie hardening
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = 'Lax'
    REMEMBER_COOKIE_DURATION = timedelta(days=14)
    WTF_CSRF_TIME_LIMIT = 3600 * 8  # 8 hours
    PERMANENT_SESSION_LIFETIME = timedelta(days=3)
    TWO_FACTOR_SESSION_LIFETIME = timedelta(hours=12)
    SALESMAN_SESSION_LIFETIME = timedelta(days=3)

    # Uploads
    UPLOAD_FOLDER = os.path.join(basedir, 'app', 'static', 'uploads')
    # Sensitive documents (driver's license scans, etc.) — kept outside app/static so they
    # are never directly web-servable; only reachable via an authenticated admin route.
    PRIVATE_UPLOAD_FOLDER = os.path.join(basedir, 'instance', 'private_uploads')
    LENDMARK_APPLICATION_PDF = os.path.join(
        basedir, 'app', 'private_assets', 'lendmark_credit_application.pdf',
    )
    # Official NC DMV blanks. Filled copies are generated per vehicle; these files
    # are never written and are outside app/static so they are not web-served.
    MVR_180_PDF = os.path.join(basedir, 'app', 'private_assets', 'MVR-180.pdf')
    MVR_181_PDF = os.path.join(basedir, 'app', 'private_assets', 'MVR-181.pdf')
    # Official FTC Buyers Guide blank. Filled copies are generated per vehicle;
    # this file is never written and stays outside app/static.
    BUYERS_GUIDE_PDF = os.path.join(
        basedir, 'app', 'private_assets', 'cfr_buyers_guides_english.pdf',
    )
    # Generate with Fernet.generate_key(); back up securely and keep stable while
    # encrypted applications exist. No application data is accepted without it.
    FINANCING_ENCRYPTION_KEY = os.environ.get('FINANCING_ENCRYPTION_KEY')
    # Dedicated secret for offline data backups (AES-256-GCM). Keep out of the
    # backup repository; without it encrypted .mbak files cannot be restored.
    # python -c "import secrets; print(secrets.token_urlsafe(48))"
    BACKUP_ENCRYPTION_KEY = os.environ.get('BACKUP_ENCRYPTION_KEY')
    BACKUP_ENABLED = os.environ.get('BACKUP_ENABLED', 'true').lower() in (
        '1', 'true', 'yes', 'on',
    )
    # Private GitHub repo clone URL for ciphertext only (HTTPS or SSH).
    BACKUP_GIT_URL = (os.environ.get('BACKUP_GIT_URL') or '').strip()
    BACKUP_GIT_BRANCH = (os.environ.get('BACKUP_GIT_BRANCH') or 'main').strip() or 'main'
    # Optional fine-grained/classic PAT with contents:write on the backup repo.
    # Used only to authenticate HTTPS BACKUP_GIT_URL; prefer a deploy key for SSH.
    BACKUP_GITHUB_TOKEN = (os.environ.get('BACKUP_GITHUB_TOKEN') or '').strip()
    BACKUP_RETENTION_COUNT = int(os.environ.get('BACKUP_RETENTION_COUNT', '30'))
    BACKUP_INCLUDE_PUBLIC_UPLOADS = os.environ.get(
        'BACKUP_INCLUDE_PUBLIC_UPLOADS', 'true',
    ).lower() in ('1', 'true', 'yes', 'on')
    BACKUP_INCLUDE_COMING_SOON_STOCK = os.environ.get(
        'BACKUP_INCLUDE_COMING_SOON_STOCK', 'true',
    ).lower() in ('1', 'true', 'yes', 'on')
    # Optional on-server copy of the latest encrypted artifacts (in addition to git).
    BACKUP_LOCAL_DIR = (os.environ.get('BACKUP_LOCAL_DIR') or '').strip()
    FINANCING_MAX_CONTENT_LENGTH = int(
        os.environ.get('FINANCING_MAX_CONTENT_LENGTH', 96 * 1024),
    )
    FINANCING_RATE_LIMIT = int(os.environ.get('FINANCING_RATE_LIMIT', 5))
    FINANCING_RATE_WINDOW = int(os.environ.get('FINANCING_RATE_WINDOW', 3600))
    FINANCING_ADMIN_TWO_FACTOR_REQUIRED = True
    TEXTBELT_API_KEY = os.environ.get('TEXTBELT_API_KEY')
    # Total request body size (all images in one form submit). Default 256MB for bulk vehicle photos.
    MAX_CONTENT_LENGTH = int(os.environ.get('MAX_CONTENT_LENGTH', 256 * 1024 * 1024))
    # Stay below the 100 MB request ceiling on common Cloudflare plans.
    MEDIA_UPLOAD_MAX_CONTENT_LENGTH = int(os.environ.get('MEDIA_UPLOAD_MAX_CONTENT_LENGTH', 90 * 1024 * 1024))
    # HEIC/HEIF (iPhone) uploads are accepted but always re-encoded to JPEG on save.
    ALLOWED_IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'heic', 'heif'}
    ALLOWED_PDF_EXTENSIONS = {'pdf'}
    IMAGE_WIDTHS = {
        'thumbnail': 300,
        'card': 600,
        'detail': 1200,
    }
    IMAGE_QUALITY = 85
    HEIC_CONVERSION_TIMEOUT = int(os.environ.get('HEIC_CONVERSION_TIMEOUT', '45'))
    HEIC_CONVERSION_MEMORY_MB = int(os.environ.get('HEIC_CONVERSION_MEMORY_MB', '512'))

    # Carvana-style photo highlights (worker only; never blocks web requests)
    # Primary engine: Grok vision via xAI (XAI_API_KEY). Fallback: OpenCV.
    PHOTO_HIGHLIGHTS_ENABLED = os.environ.get('PHOTO_HIGHLIGHTS_ENABLED', 'true').lower() in (
        '1', 'true', 'yes', 'on',
    )
    PHOTO_HIGHLIGHTS_AUTO_ENQUEUE = os.environ.get('PHOTO_HIGHLIGHTS_AUTO_ENQUEUE', 'true').lower() in (
        '1', 'true', 'yes', 'on',
    )
    PHOTO_HIGHLIGHTS_MAX = int(os.environ.get('PHOTO_HIGHLIGHTS_MAX', '12'))
    PHOTO_HIGHLIGHTS_ENGINE = (os.environ.get('PHOTO_HIGHLIGHTS_ENGINE') or 'grok').strip().lower()
    PHOTO_HIGHLIGHTS_GROK_MODEL = (os.environ.get('PHOTO_HIGHLIGHTS_GROK_MODEL') or 'grok-4.7').strip()
    XAI_API_KEY = (os.environ.get('XAI_API_KEY') or os.environ.get('GROK_API_KEY') or '').strip()
    VIN_GROK_MODEL = (
        os.environ.get('VIN_GROK_MODEL')
        or 'grok-4.20-0309-non-reasoning'
    ).strip()
    LICENSE_GROK_MODEL = (os.environ.get('LICENSE_GROK_MODEL') or 'grok-4.5').strip()
    LICENSE_GROK_TIMEOUT = float(os.environ.get('LICENSE_GROK_TIMEOUT', '45'))
    LICENSE_ANALYSIS_RATE_LIMIT = int(os.environ.get('LICENSE_ANALYSIS_RATE_LIMIT', '20'))
    LICENSE_ANALYSIS_RATE_WINDOW = int(os.environ.get('LICENSE_ANALYSIS_RATE_WINDOW', '300'))
    # Legacy optional YOLO path (unused when engine=grok)
    PHOTO_HIGHLIGHTS_USE_YOLO = os.environ.get('PHOTO_HIGHLIGHTS_USE_YOLO', 'false').lower() in (
        '1', 'true', 'yes', 'on',
    )

    # Admin auth
    ADMIN_USERNAME = os.environ.get('ADMIN_USERNAME') or 'admin'
    ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD') or 'admin'
    ADMIN_TWO_FACTOR_REQUIRED = False
    TWO_FACTOR_CHALLENGE_SECONDS = 300

    # Simple in-process rate limits (per worker)
    LOGIN_RATE_LIMIT = 10          # attempts
    LOGIN_RATE_WINDOW = 300        # seconds
    # Per-account lockout (persisted on the User row) — protects a known/guessed
    # username even if an attacker spreads attempts across many IPs.
    LOGIN_LOCKOUT_THRESHOLD = int(os.environ.get('LOGIN_LOCKOUT_THRESHOLD', 5))
    LOGIN_LOCKOUT_MINUTES = int(os.environ.get('LOGIN_LOCKOUT_MINUTES', 15))
    CONTACT_RATE_LIMIT = 8
    CONTACT_RATE_WINDOW = 600
    # Lead spam scoring (app/spam_filter.py); raise the threshold to be more permissive
    LEAD_SPAM_THRESHOLD = int(os.environ.get('LEAD_SPAM_THRESHOLD', 5))
    LEAD_SPAM_SUSPICIOUS_THRESHOLD = int(os.environ.get('LEAD_SPAM_SUSPICIOUS_THRESHOLD', 3))
    LEAD_SPAM_ALLOWED_HOSTS = [
        h.strip().lower() for h in (os.environ.get('LEAD_SPAM_ALLOWED_HOSTS') or '').split(',') if h.strip()
    ]
    # libphonenumber regions treated as local; numbers elsewhere score higher
    LEAD_SPAM_PHONE_REGIONS = os.environ.get('LEAD_SPAM_PHONE_REGIONS') or 'US,CA'
    # Languages a real customer might write in (langid detection)
    LEAD_SPAM_LANGUAGES = os.environ.get('LEAD_SPAM_LANGUAGES') or 'en,es'
    # DNS MX lookup on the submitted email domain (adds latency to each submit)
    LEAD_SPAM_CHECK_EMAIL_MX = (os.environ.get('LEAD_SPAM_CHECK_EMAIL_MX') or '').lower() in ('1', 'true', 'yes')
    # Optional Akismet integration (https://akismet.com); unset = disabled
    AKISMET_API_KEY = os.environ.get('AKISMET_API_KEY')
    AKISMET_SITE_URL = os.environ.get('AKISMET_SITE_URL')
    AKISMET_TIMEOUT = float(os.environ.get('AKISMET_TIMEOUT', 3))
    AKISMET_IS_TEST = (os.environ.get('AKISMET_IS_TEST') or '').lower() in ('1', 'true', 'yes')
    # Let an Akismet "ham" verdict rescue a lead the local rules flagged
    AKISMET_TRUST_HAM = (os.environ.get('AKISMET_TRUST_HAM') or '').lower() in ('1', 'true', 'yes')
    # First-party analytics beacon (pageviews + events)
    ANALYTICS_RATE_LIMIT = int(os.environ.get('ANALYTICS_RATE_LIMIT', 120))
    ANALYTICS_RATE_WINDOW = int(os.environ.get('ANALYTICS_RATE_WINDOW', 60))

    # Business info
    SITE_URL = os.environ.get('SITE_URL') or 'https://marshallautosanford.com'
    CANONICAL_IP_REDIRECT = False
    BUSINESS_NAME = os.environ.get('BUSINESS_NAME') or 'Marshall Auto, LLC'
    BUSINESS_PHONE = os.environ.get('BUSINESS_PHONE') or '(919)-215-0702'
    TYLER_PHONE = os.environ.get('TYLER_PHONE') or '(919)-935-7376'
    BUSINESS_EMAIL = os.environ.get('BUSINESS_EMAIL') or 'sales@marshallautosanford.com'
    BUSINESS_ADDRESS = os.environ.get('BUSINESS_ADDRESS') or '360 Wilson Rd'
    BUSINESS_CITY = os.environ.get('BUSINESS_CITY') or 'Sanford'
    BUSINESS_STATE = os.environ.get('BUSINESS_STATE') or 'NC'
    BUSINESS_ZIP = os.environ.get('BUSINESS_ZIP') or '27332'
    # Geocoded for 360 Wilson Rd, Sanford, NC 27332
    BUSINESS_LATITUDE = os.environ.get('BUSINESS_LATITUDE') or '35.4438494'
    BUSINESS_LONGITUDE = os.environ.get('BUSINESS_LONGITUDE') or '-79.1374067'
    BUSINESS_HOURS_STANDARD_CLOSE = '5:30 PM'
    BUSINESS_HOURS_DAYLIGHT_CLOSE = '6:30 PM'
    BUSINESS_HOURS = {
        'Monday': '10:00 AM - 5:30 PM',
        'Tuesday': '10:00 AM - 5:30 PM',
        'Wednesday': '10:00 AM - 5:30 PM',
        'Thursday': '10:00 AM - 5:30 PM',
        'Friday': '10:00 AM - 5:30 PM',
        'Saturday': '10:00 AM - 5:30 PM',
        'Sunday': 'Closed'
    }

    # Local SEO service areas (city, state)
    SERVICE_AREAS = [
        ('Sanford', 'NC'),
        ('Chapel Hill', 'NC'),
        ('Durham', 'NC'),
        ('Raleigh', 'NC'),
        ('Cary', 'NC'),
        ('Apex', 'NC'),
        ('Fayetteville', 'NC'),
        ('Greensboro', 'NC'),
        ('Asheboro', 'NC'),
        ('Pinehurst', 'NC'),
        ('Southern Pines', 'NC'),
        ('Lillington', 'NC'),
        ('Siler City', 'NC'),
        ('Pittsboro', 'NC'),
    ]
    # City-centre (latitude, longitude), used only for approximate straight-line distances.
    SERVICE_AREA_COORDINATES = {
        'Sanford': (35.480, -79.180),
        'Chapel Hill': (35.913, -79.056),
        'Durham': (35.994, -78.899),
        'Raleigh': (35.780, -78.638),
        'Cary': (35.792, -78.781),
        'Apex': (35.733, -78.850),
        'Fayetteville': (35.053, -78.878),
        'Greensboro': (36.073, -79.792),
        'Asheboro': (35.708, -79.814),
        'Pinehurst': (35.195, -79.470),
        'Southern Pines': (35.174, -79.392),
        'Lillington': (35.399, -78.816),
        'Siler City': (35.723, -79.462),
        'Pittsboro': (35.720, -79.177),
    }

    # Integrations
    GOOGLE_TAG_ID = os.environ.get('GOOGLE_TAG_ID') or ''
    GOOGLE_ANALYTICS_ID = os.environ.get('GOOGLE_ANALYTICS_ID') or ''
    # Google Business Profile / Places reviews
    GOOGLE_BUSINESS_URL = (
        os.environ.get('GOOGLE_BUSINESS_URL') or 'https://share.google/jRec671UblSEwqZTa'
    ).strip()
    GOOGLE_PLACE_ID = (os.environ.get('GOOGLE_PLACE_ID') or '').strip()
    GOOGLE_PLACES_API_KEY = (os.environ.get('GOOGLE_PLACES_API_KEY') or '').strip()
    GOOGLE_PLACES_LIVE_API_KEY = (os.environ.get('GOOGLE_PLACES_LIVE_API_KEY') or '').strip()
    FACEBOOK_PIXEL_ID = os.environ.get('FACEBOOK_PIXEL_ID') or ''
    FACEBOOK_APP_ID = os.environ.get('FACEBOOK_APP_ID') or ''
    # Facebook Page publishing (Graph API). Token stays in env only — never commit real tokens.
    # Note: Meta does not allow ordinary apps to auto-create Marketplace listings.
    FACEBOOK_PAGE_ID = os.environ.get('FACEBOOK_PAGE_ID') or ''
    FACEBOOK_PAGE_ACCESS_TOKEN = os.environ.get('FACEBOOK_PAGE_ACCESS_TOKEN') or ''
    FACEBOOK_AUTO_POST_VEHICLES = os.environ.get('FACEBOOK_AUTO_POST_VEHICLES', 'false').lower() in (
        '1', 'true', 'yes', 'on',
    )
    TWITTER_HANDLE = os.environ.get('TWITTER_HANDLE') or ''
    INSTAGRAM_URL = os.environ.get('INSTAGRAM_URL') or ''
    FACEBOOK_URL = os.environ.get('FACEBOOK_URL') or ''
    YOUTUBE_URL = os.environ.get('YOUTUBE_URL') or ''

    # Feature flags
    SEND_LEAD_EMAIL = os.environ.get('SEND_LEAD_EMAIL', 'false').lower() in ('1', 'true', 'yes')
    MAIL_SERVER = os.environ.get('MAIL_SERVER', '')
    MAIL_PORT = int(os.environ.get('MAIL_PORT', '587'))
    MAIL_USE_TLS = os.environ.get('MAIL_USE_TLS', 'true').lower() in ('1', 'true', 'yes')
    MAIL_USE_SSL = os.environ.get('MAIL_USE_SSL', 'false').lower() in ('1', 'true', 'yes')
    MAIL_USERNAME = os.environ.get('MAIL_USERNAME', '')
    MAIL_PASSWORD = os.environ.get('MAIL_PASSWORD', '')
    # DealerCenter (app/dealercenter.py). Dry run prepares messages without sending them.
    DEALERCENTER_DRY_RUN = os.environ.get('DEALERCENTER_DRY_RUN', 'false').lower() in ('1', 'true', 'yes')
    DEALERCENTER_BACKGROUND = True
    MAIL_DEFAULT_SENDER = os.environ.get('MAIL_DEFAULT_SENDER') or os.environ.get('BUSINESS_EMAIL') or ''

    # Diagnostic software, LamboDiag (app/software*.py). See "Software licenses" in README.md.
    SOFTWARE_PRICE_CENTS = int(os.environ.get('SOFTWARE_PRICE_CENTS', '29900'))
    SOFTWARE_VIN_PRICE_CENTS = int(os.environ.get('SOFTWARE_VIN_PRICE_CENTS', '9900'))
    SOFTWARE_DEVICE_LIMIT = int(os.environ.get('SOFTWARE_DEVICE_LIMIT', '3'))
    # Outside instance/, which is copied at every deploy and goes into the backups.
    SOFTWARE_RELEASES_DIR = os.environ.get('SOFTWARE_RELEASES_DIR') or os.path.join(basedir, 'software_releases')
    SOFTWARE_RELEASES_KEPT = 3  # versions whose files are kept, for each platform
    SOFTWARE_LEASE_PRIVATE_KEY = (os.environ.get('SOFTWARE_LEASE_PRIVATE_KEY') or '').strip()
    SOFTWARE_RELEASE_PUBLIC_KEY = (os.environ.get('SOFTWARE_RELEASE_PUBLIC_KEY') or '').strip()
    SOFTWARE_RELEASE_TOKEN = (os.environ.get('SOFTWARE_RELEASE_TOKEN') or '').strip()
    # The keys that open our own programs in the app: MSHAN101:key, with a comma between two of them.
    SOFTWARE_PROGRAM_KEYS = (os.environ.get('SOFTWARE_PROGRAM_KEYS') or '').strip()
    # Sends all of the site's emails (resend.com). Without it they go through MAIL_SERVER.
    RESEND_API_KEY = (os.environ.get('RESEND_API_KEY') or '').strip()
    STRIPE_SECRET_KEY = (os.environ.get('STRIPE_SECRET_KEY') or '').strip()
    STRIPE_WEBHOOK_SECRET = (os.environ.get('STRIPE_WEBHOOK_SECRET') or '').strip()
    STRIPE_ALLOW_TEST_KEYS = True  # not in production, see below
    STRIPE_AUTOMATIC_TAX = os.environ.get('STRIPE_AUTOMATIC_TAX', 'false').lower() in ('1', 'true', 'yes', 'on')

    # Shopping estimates. Highway-use tax is calculated; these fees vary by county and transaction.
    ESTIMATE_TITLE_FEE = float(os.environ.get('ESTIMATE_TITLE_FEE', '66.75'))
    ESTIMATE_LICENSE_PLATE_FEE = float(os.environ.get('ESTIMATE_LICENSE_PLATE_FEE', '46.25'))
    ESTIMATE_NOTARY_FEE = float(os.environ.get('ESTIMATE_NOTARY_FEE', '15.00'))
    ESTIMATE_DOC_FEE = float(os.environ.get('ESTIMATE_DOC_FEE', '0'))
    ESTIMATE_PROPERTY_TAX = float(os.environ.get('ESTIMATE_PROPERTY_TAX', '0'))

    # Optional production services. Empty values preserve local SQLite behavior.
    REDIS_URL = os.environ.get('REDIS_URL', '')
    PUBLIC_CACHE_ENABLED = os.environ.get('PUBLIC_CACHE_ENABLED', 'false').lower() in ('1', 'true', 'yes')
    PUBLIC_CACHE_SECONDS = int(os.environ.get('PUBLIC_CACHE_SECONDS', '60'))
    IMAGE_CDN_BASE_URL = os.environ.get('IMAGE_CDN_BASE_URL', '').rstrip('/')
    SENTRY_DSN = os.environ.get('SENTRY_DSN', '')
    SENTRY_ENVIRONMENT = os.environ.get('SENTRY_ENVIRONMENT', 'production')
    SENTRY_TRACES_SAMPLE_RATE = float(os.environ.get('SENTRY_TRACES_SAMPLE_RATE', '0'))
    ALERT_WORKER_INTERVAL_SECONDS = int(os.environ.get('ALERT_WORKER_INTERVAL_SECONDS', '300'))

    # Monthly new-car outreach to formatted lead contacts (app/outreach.py).
    OUTREACH_ENABLED = os.environ.get('OUTREACH_ENABLED', 'true').lower() in (
        '1', 'true', 'yes', 'on',
    )
    OUTREACH_SEND_SMS = os.environ.get('OUTREACH_SEND_SMS', 'true').lower() in (
        '1', 'true', 'yes', 'on',
    )
    OUTREACH_SEND_EMAIL = os.environ.get('OUTREACH_SEND_EMAIL', 'true').lower() in (
        '1', 'true', 'yes', 'on',
    )
    # Minimum days between outreach to the same contact (timer may fire monthly).
    OUTREACH_MIN_DAYS = int(os.environ.get('OUTREACH_MIN_DAYS', '28'))
    OUTREACH_VEHICLE_LIMIT = int(os.environ.get('OUTREACH_VEHICLE_LIMIT', '5'))
    # Log-only mode: mark sends successful without calling Textbelt/SMTP.
    OUTREACH_DRY_RUN = os.environ.get('OUTREACH_DRY_RUN', 'false').lower() in (
        '1', 'true', 'yes', 'on',
    )

    # IndexNow (Bing/Yandex and partners). Google ignores it today; leave key empty to disable.
    # Generate once: python -c "import secrets; print(secrets.token_hex(16))"
    INDEXNOW_ENABLED = os.environ.get('INDEXNOW_ENABLED', 'true').lower() in (
        '1', 'true', 'yes', 'on',
    )
    INDEXNOW_KEY = (os.environ.get('INDEXNOW_KEY') or '').strip()
    INDEXNOW_TIMEOUT = float(os.environ.get('INDEXNOW_TIMEOUT', '3'))


class DevelopmentConfig(Config):
    DEBUG = True
    SESSION_COOKIE_SECURE = False
    REMEMBER_COOKIE_SECURE = False


class ProductionConfig(Config):
    DEBUG = False
    TESTING = False
    SESSION_COOKIE_SECURE = True
    REMEMBER_COOKIE_SECURE = True
    PREFERRED_URL_SCHEME = 'https'
    SITE_URL = 'https://marshallautosanford.com'
    CANONICAL_IP_REDIRECT = True
    STRIPE_ALLOW_TEST_KEYS = False

    @classmethod
    def init_app(cls, app):
        secret = app.config.get('SECRET_KEY') or ''
        admin_password = app.config.get('ADMIN_PASSWORD') or ''
        weak_secrets = {
            '',
            'dev-secret-key-change-in-production',
            'change-me-to-a-random-32-char-string',
        }
        weak_passwords = {'', 'admin', 'change-me-strong-password', 'password'}
        if secret in weak_secrets or len(secret) < 16:
            raise RuntimeError(
                'Refusing to start: set a strong SECRET_KEY environment variable in production.'
            )
        if admin_password in weak_passwords:
            raise RuntimeError(
                'Refusing to start: set a strong ADMIN_PASSWORD environment variable in production.'
            )


class TestingConfig(Config):
    TESTING = True
    DEBUG = True
    WTF_CSRF_ENABLED = False
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
    SECRET_KEY = 'test-secret-key'
    ADMIN_USERNAME = 'admin'
    ADMIN_PASSWORD = 'test-admin-password'
    # All tests sign in from one address, and the limiter counts for the whole run.
    LOGIN_RATE_LIMIT = 1_000_000
    SERVER_NAME = 'localhost'
    SITE_URL = 'http://localhost'
    # Unrelated feature tests isolate password-only fixtures; 2FA tests enable enforcement.
    ADMIN_TWO_FACTOR_REQUIRED = False
    FINANCING_ADMIN_TWO_FACTOR_REQUIRED = False
    # Off by default so vehicle/blog admin tests do not call the public IndexNow API.
    INDEXNOW_ENABLED = False
    INDEXNOW_KEY = 'test-indexnow-key'
    INDEXNOW_TIMEOUT = 1.0
    OUTREACH_ENABLED = True
    OUTREACH_DRY_RUN = True
    OUTREACH_MIN_DAYS = 28
    DEALERCENTER_BACKGROUND = False
    # Never a real key from a developer's .env.
    STRIPE_SECRET_KEY = STRIPE_WEBHOOK_SECRET = RESEND_API_KEY = ''
    MAIL_SERVER = ''


config_by_name = {
    'development': DevelopmentConfig,
    'production': ProductionConfig,
    'testing': TestingConfig,
    'default': DevelopmentConfig,
}


def get_config(name=None):
    env = (name or os.environ.get('FLASK_ENV') or os.environ.get('APP_ENV') or 'development').lower()
    if env in ('prod', 'production'):
        return ProductionConfig
    if env in ('test', 'testing'):
        return TestingConfig
    return DevelopmentConfig
