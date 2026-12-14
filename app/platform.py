"""Optional production services that stay disabled for local SQLite tests.

Redis is used for shared rate limiting and short-lived response caching when
REDIS_URL is configured. Sentry is initialized only when SENTRY_DSN is set.
Image delivery can use a CDN base URL without moving the stored files.
"""
import time
from collections import defaultdict, deque
from urllib.parse import urlsplit

from flask import current_app, request, session

_memory_buckets = defaultdict(deque)
_memory_cache = {}


def _redact_financing_request(event, hint):
    request_data = event.get('request') if event else None
    path = urlsplit(str((request_data or {}).get('url') or '')).path
    # The admin pages can hold an applicant's contact details or a staff note.
    is_financing_submission = (
        path == '/financing/apply' or path.startswith('/admin/financing-applications/')
    )
    # Passwords and license keys of software customers.
    if is_financing_submission or path.startswith(('/software/', '/api/software/')):
        for key in ('data', 'cookies', 'headers'):
            request_data.pop(key, None)
        event.pop('user', None)
        # Local variables in a traceback can hold the submitted application.
        for error in (event.get('exception') or {}).get('values') or []:
            for frame in (error.get('stacktrace') or {}).get('frames') or []:
                frame.pop('vars', None)
    return event


def init_error_tracking(app):
    dsn = app.config.get('SENTRY_DSN')
    if not dsn:
        return False
    try:
        import sentry_sdk
        from sentry_sdk.integrations.flask import FlaskIntegration
    except ImportError:
        app.logger.warning('SENTRY_DSN is set but sentry-sdk is not installed.')
        return False

    sentry_sdk.init(
        dsn=dsn,
        integrations=[FlaskIntegration()],
        traces_sample_rate=float(app.config.get('SENTRY_TRACES_SAMPLE_RATE', 0)),
        environment=app.config.get('SENTRY_ENVIRONMENT', 'production'),
        send_default_pii=False,
        before_send=_redact_financing_request,
    )
    return True


def _redis():
    url = current_app.config.get('REDIS_URL')
    if not url:
        return None
    try:
        import redis
    except ImportError:
        current_app.logger.warning('REDIS_URL is set but redis is not installed.')
        return None
    return redis.Redis.from_url(url, socket_timeout=0.25)


def rate_limit_exceeded(bucket_key, limit, window_seconds):
    """Shared rate limit when Redis is configured; otherwise per-process memory."""
    client = _redis()
    if client is not None:
        try:
            key = f'marshallauto:rate:{bucket_key}'
            current = client.incr(key)
            if current == 1:
                client.expire(key, int(window_seconds))
            return current > limit
        except Exception as exc:
            current_app.logger.warning('Redis rate limit unavailable: %s', exc)
    now = time.time()
    bucket = _memory_buckets[bucket_key]
    cutoff = now - window_seconds
    while bucket and bucket[0] < cutoff:
        bucket.popleft()
    if len(bucket) >= limit:
        return True
    bucket.append(now)
    return False


def cache_get(key):
    client = _redis()
    if client is not None:
        try:
            return client.get(f'marshallauto:cache:{key}')
        except Exception:
            return None
    item = _memory_cache.get(key)
    if not item or item[0] < time.time():
        return None
    return item[1]


def cache_set(key, value, ttl):
    client = _redis()
    if client is not None:
        try:
            client.setex(f'marshallauto:cache:{key}', int(ttl), value)
            return
        except Exception:
            pass
    _memory_cache[key] = (time.time() + ttl, value)


def cached_public_response(ttl=60):
    """Cache GET HTML that is identical for everyone, when caching is enabled.

    A page rendered with a session holds that person's CSRF token, and for staff
    the chat monitor, so it is never stored or replaced by a stored copy. Checking
    the response for Set-Cookie is not enough: Flask adds that header later.
    """
    def decorator(view):
        from functools import wraps

        @wraps(view)
        def wrapped(*args, **kwargs):
            if request.method != 'GET' or not current_app.config.get('PUBLIC_CACHE_ENABLED'):
                return view(*args, **kwargs)
            if session:
                return view(*args, **kwargs)
            key = f'{request.path}?{request.query_string.decode()}'
            cached = cache_get(key)
            if cached:
                return current_app.response_class(cached, mimetype='text/html')
            response = current_app.make_response(view(*args, **kwargs))
            if (
                response.status_code == 200
                and not session
                and not response.headers.get('Set-Cookie')
                and 'text/html' in response.mimetype
            ):
                cache_set(key, response.get_data(), ttl)
            return response
        return wrapped
    return decorator


def cdn_url(path):
    base = (current_app.config.get('IMAGE_CDN_BASE_URL') or '').rstrip('/')
    if not base or not path:
        return path
    return f'{base}{path if path.startswith("/") else "/" + path}'
