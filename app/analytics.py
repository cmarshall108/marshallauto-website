"""First-party website analytics: collection helpers and admin aggregations."""
from __future__ import annotations

import calendar
import hashlib
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlparse

from flask import current_app, has_request_context, request
from flask_login import current_user
from sqlalchemy import case, func

from app import db
from app.models import AnalyticsEvent, Lead, PageView, Vehicle, utcnow
from app.utils import (
    DEALERSHIP_TIMEZONE, client_ip, dealership_local_to_utc,
    rate_limit_exceeded, to_dealership_time,
)

# ---- limits / sanitization -------------------------------------------------

_MAX_PATH = 512
_MAX_TITLE = 255
_MAX_REF = 512
_MAX_UA = 512
_MAX_META = 1500
_MAX_EVENTS_PER_REQUEST = 20
_UUID_RE = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',
    re.I,
)

PAGE_TYPE_LABELS = {
    'home': 'Home',
    'inventory': 'Inventory',
    'vehicle_detail': 'Vehicle Detail',
    'contact': 'Contact',
    'about': 'About',
    'financing': 'Financing',
    'sell_your_car': 'Sell Your Car',
    'service_area': 'Service Area',
    'other': 'Other',
}

EVENT_LABELS = {
    'page_view': 'Page View',
    'view_item': 'Vehicle View',
    'view_search_results': 'Inventory Search Results',
    'search': 'Search',
    'inventory_filter': 'Inventory Filter',
    'homepage_inventory_click': 'Homepage Inventory Click',
    'featured_vehicle_click': 'Featured Vehicle Click',
    'homepage_inventory_search': 'Homepage Inventory Search',
    'click_to_call': 'Click to Call',
    'click_to_sms': 'Click to Text',
    'click_to_email': 'Click to Email',
    'generate_lead': 'Lead Submitted',
    'file_download': 'File Download',
    'gallery_engagement': 'Gallery Engagement',
    'payment_calculated': 'Payment Calculator',
    'qr_scan': 'Lot QR Scan',
    'select_content': 'Content Click',
    'outbound_click': 'Outbound Click',
    'scroll_depth': 'Scroll Depth',
    'engaged_time': 'Engaged Time',
}

EVENT_CATEGORIES = {
    'view_item': 'interest',
    'view_search_results': 'interest',
    'search': 'interest',
    'inventory_filter': 'interest',
    'homepage_inventory_click': 'interest',
    'featured_vehicle_click': 'interest',
    'homepage_inventory_search': 'interest',
    'click_to_call': 'conversion',
    'click_to_sms': 'conversion',
    'click_to_email': 'conversion',
    'generate_lead': 'conversion',
    'file_download': 'engagement',
    'gallery_engagement': 'engagement',
    'payment_calculated': 'interest',
    'qr_scan': 'interest',
    'select_content': 'engagement',
    'outbound_click': 'engagement',
    'scroll_depth': 'engagement',
    'engaged_time': 'engagement',
}


def _clip(value, max_len):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:max_len]


def _valid_id(value):
    if not value or not isinstance(value, str):
        return None
    value = value.strip()
    if _UUID_RE.match(value):
        return value.lower()
    # Allow compact hex ids from older clients
    if re.match(r'^[0-9a-f]{16,64}$', value, re.I):
        return value.lower()[:64]
    return None


def _safe_int(value, default=None, min_v=None, max_v=None):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    if min_v is not None and n < min_v:
        n = min_v
    if max_v is not None and n > max_v:
        n = max_v
    return n


def _safe_float(value, default=None, min_v=None, max_v=None):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    if min_v is not None and n < min_v:
        n = min_v
    if max_v is not None and n > max_v:
        n = max_v
    return n


def hash_ip(ip=None):
    """One-way IP hash for unique-visitor estimates without storing raw IPs."""
    raw = (ip or client_ip() or 'unknown').strip()
    secret = current_app.config.get('SECRET_KEY') or 'marshall-auto'
    return hashlib.sha256(f'{secret}|{raw}'.encode('utf-8')).hexdigest()[:40]


def parse_user_agent(ua_string):
    """Lightweight UA parse (no external dependency)."""
    ua = (ua_string or '').strip()
    low = ua.lower()

    device = 'desktop'
    if re.search(r'bot|crawl|spider|slurp|facebookexternalhit|preview', low):
        device = 'bot'
    elif re.search(r'ipad|tablet|kindle|silk|playbook', low):
        device = 'tablet'
    elif re.search(r'mobile|iphone|ipod|android.*mobile|windows phone|opera mini', low):
        device = 'mobile'
    elif 'android' in low:
        device = 'tablet'

    browser = 'Other'
    if 'edg/' in low or 'edge/' in low:
        browser = 'Edge'
    elif 'opr/' in low or 'opera' in low:
        browser = 'Opera'
    elif 'chrome/' in low and 'chromium' not in low and 'edg' not in low:
        browser = 'Chrome'
    elif 'safari/' in low and 'chrome' not in low and 'chromium' not in low:
        browser = 'Safari'
    elif 'firefox/' in low:
        browser = 'Firefox'
    elif 'msie' in low or 'trident/' in low:
        browser = 'IE'

    os_name = 'Other'
    if 'windows' in low:
        os_name = 'Windows'
    elif 'android' in low:
        os_name = 'Android'
    elif 'iphone' in low or 'ipad' in low or 'ios' in low:
        os_name = 'iOS'
    elif 'mac os' in low or 'macintosh' in low:
        os_name = 'macOS'
    elif 'cros' in low:
        os_name = 'ChromeOS'
    elif 'linux' in low:
        os_name = 'Linux'

    return {
        'device_type': device,
        'browser': browser,
        'os': os_name,
        'user_agent': _clip(ua, _MAX_UA),
    }


def _referrer_host(referrer):
    if not referrer:
        return None
    try:
        host = urlparse(referrer).netloc.lower()
        if host.startswith('www.'):
            host = host[4:]
        return _clip(host, 255)
    except Exception:
        return None


def _normalize_path(path):
    path = _clip(path, _MAX_PATH) or '/'
    if not path.startswith('/'):
        path = '/' + path
    # Never track admin or static/health endpoints from public beacon
    blocked_prefixes = ('/admin', '/static/', '/healthz', '/api/analytics', '/software/')
    if any(path.startswith(p) for p in blocked_prefixes):
        return None
    return path


def _meta_json(data):
    if not data:
        return None
    if isinstance(data, str):
        return _clip(data, _MAX_META)
    try:
        return _clip(json.dumps(data, separators=(',', ':'), default=str), _MAX_META)
    except (TypeError, ValueError):
        return None


def collection_rate_limited():
    limit = current_app.config.get('ANALYTICS_RATE_LIMIT', 120)
    window = current_app.config.get('ANALYTICS_RATE_WINDOW', 60)
    return rate_limit_exceeded(f'analytics:{client_ip()}', limit, window)


def record_page_view(payload):
    """Create a page view from a client payload. Returns (page_view, error)."""
    visitor_id = _valid_id(payload.get('visitor_id'))
    session_id = _valid_id(payload.get('session_id'))
    if not visitor_id or not session_id:
        return None, 'invalid_identity'

    path = _normalize_path(payload.get('path') or payload.get('page_path'))
    if not path:
        return None, 'invalid_path'

    ua_info = parse_user_agent(payload.get('user_agent') or request.headers.get('User-Agent', ''))
    referrer = _clip(payload.get('referrer'), _MAX_REF)
    # Prefer client document.referrer; fall back to header
    if not referrer:
        referrer = _clip(request.referrer, _MAX_REF)

    vehicle_id = _safe_int(payload.get('vehicle_id'), default=None, min_v=1)
    if vehicle_id and not db.session.get(Vehicle, vehicle_id):
        vehicle_id = None

    page_view = PageView(
        visitor_id=visitor_id,
        session_id=session_id,
        path=path,
        page_type=_clip(payload.get('page_type'), 64) or 'other',
        page_title=_clip(payload.get('page_title') or payload.get('title'), _MAX_TITLE),
        vehicle_id=vehicle_id,
        referrer=referrer,
        referrer_host=_referrer_host(referrer),
        landing_path=_normalize_path(payload.get('landing_path') or path) or path,
        query_string=_clip(payload.get('query_string') or payload.get('query'), 512),
        utm_source=_clip(payload.get('utm_source'), 128),
        utm_medium=_clip(payload.get('utm_medium'), 128),
        utm_campaign=_clip(payload.get('utm_campaign'), 128),
        utm_term=_clip(payload.get('utm_term'), 128),
        utm_content=_clip(payload.get('utm_content'), 128),
        gclid=_clip(payload.get('gclid'), 255),
        fbclid=_clip(payload.get('fbclid'), 255),
        device_type=ua_info['device_type'],
        browser=ua_info['browser'],
        os=ua_info['os'],
        language=_clip(payload.get('language'), 32),
        screen_width=_safe_int(payload.get('screen_width'), min_v=0, max_v=10000),
        screen_height=_safe_int(payload.get('screen_height'), min_v=0, max_v=10000),
        timezone=_clip(payload.get('timezone'), 64),
        ip_hash=hash_ip(),
        user_agent=ua_info['user_agent'],
        duration_seconds=0,
        scroll_depth_pct=0,
        is_bounce=True,
        is_engaged=False,
        is_exit=False,
        heartbeat_count=0,
    )
    db.session.add(page_view)
    db.session.flush()
    return page_view, None


def update_page_view(payload):
    """Heartbeat / exit update for an existing page view."""
    page_view_id = _safe_int(payload.get('page_view_id') or payload.get('id'), min_v=1)
    visitor_id = _valid_id(payload.get('visitor_id'))
    session_id = _valid_id(payload.get('session_id'))
    if not page_view_id or not visitor_id or not session_id:
        return None, 'invalid_identity'

    page_view = db.session.get(PageView, page_view_id)
    if not page_view or page_view.visitor_id != visitor_id or page_view.session_id != session_id:
        return None, 'not_found'

    duration = _safe_int(payload.get('duration_seconds'), default=page_view.duration_seconds, min_v=0, max_v=86400)
    scroll = _safe_int(payload.get('scroll_depth_pct'), default=page_view.scroll_depth_pct, min_v=0, max_v=100)

    # Only move metrics forward (monotonic)
    if duration is not None and duration > (page_view.duration_seconds or 0):
        page_view.duration_seconds = duration
    if scroll is not None and scroll > (page_view.scroll_depth_pct or 0):
        page_view.scroll_depth_pct = scroll

    engaged = bool(payload.get('is_engaged')) or (page_view.duration_seconds or 0) >= 15 or (page_view.scroll_depth_pct or 0) >= 50
    page_view.is_engaged = bool(page_view.is_engaged or engaged)

    # Bounce = left quickly with little engagement
    if page_view.is_engaged or (page_view.duration_seconds or 0) >= 10 or (page_view.heartbeat_count or 0) >= 1:
        page_view.is_bounce = False

    if payload.get('is_exit'):
        page_view.is_exit = True

    if payload.get('heartbeat'):
        page_view.heartbeat_count = (page_view.heartbeat_count or 0) + 1

    page_view.updated_at = utcnow()
    return page_view, None


def record_event(payload, page_view=None):
    """Record a discrete analytics event."""
    visitor_id = _valid_id(payload.get('visitor_id'))
    session_id = _valid_id(payload.get('session_id'))
    event_name = _clip(payload.get('event_name') or payload.get('name') or payload.get('event'), 64)
    if not visitor_id or not session_id or not event_name:
        return None, 'invalid_event'

    # Normalize common aliases
    event_name = event_name.lower().replace(' ', '_')
    if event_name == 'click' and payload.get('outbound'):
        event_name = 'outbound_click'

    vehicle_id = _safe_int(payload.get('vehicle_id'), default=None, min_v=1)
    if vehicle_id and not db.session.get(Vehicle, vehicle_id):
        vehicle_id = None

    path = _normalize_path(payload.get('path') or payload.get('page_path'))
    page_view_id = None
    if page_view is not None:
        page_view_id = page_view.id
    else:
        page_view_id = _safe_int(payload.get('page_view_id'), min_v=1)

    category = _clip(payload.get('event_category') or payload.get('category'), 64)
    if not category:
        category = EVENT_CATEGORIES.get(event_name, 'other')

    meta = payload.get('meta') or payload.get('params') or {}
    # Pull common fields out of nested params if present
    if isinstance(meta, dict):
        if not vehicle_id:
            vehicle_id = _safe_int(meta.get('vehicle_id'), min_v=1)
        label = payload.get('label') or meta.get('label') or meta.get('link_text') or meta.get('search_term') or meta.get('cta_type')
    else:
        label = payload.get('label')

    event = AnalyticsEvent(
        visitor_id=visitor_id,
        session_id=session_id,
        page_view_id=page_view_id,
        event_name=event_name,
        event_category=category,
        label=_clip(label, 255),
        value=_safe_float(payload.get('value'), min_v=0, max_v=1_000_000),
        path=path,
        page_type=_clip(payload.get('page_type'), 64),
        vehicle_id=vehicle_id,
        meta_json=_meta_json(meta if meta else None),
    )
    db.session.add(event)
    return event, None


def process_collect_payload(data):
    """
    Handle a collect POST body.

    Supported shapes:
      { "type": "pageview", ...fields }
      { "type": "update", page_view_id, duration_seconds, ... }
      { "type": "event", event_name, ... }
      { "type": "batch", items: [ ... ] }
    """
    if not isinstance(data, dict):
        return {'ok': False, 'error': 'invalid_json'}, 400

    # Signed-in staff are not visitors; accept and discard so tabs opened
    # before login (or stale cached pages) cannot add views.
    if current_user.is_authenticated:
        return {'ok': True, 'ignored': 'staff'}, 200

    if collection_rate_limited():
        return {'ok': False, 'error': 'rate_limited'}, 429

    kind = (data.get('type') or data.get('action') or 'pageview').lower().strip()
    result = {'ok': True}

    try:
        if kind == 'batch':
            items = data.get('items') or []
            if not isinstance(items, list):
                return {'ok': False, 'error': 'invalid_batch'}, 400
            items = items[:_MAX_EVENTS_PER_REQUEST]
            accepted = 0
            page_view_id = None
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_type = (item.get('type') or 'event').lower()
                # Inherit identity from envelope
                for key in ('visitor_id', 'session_id', 'page_view_id'):
                    item.setdefault(key, data.get(key))
                if item_type in ('pageview', 'page_view'):
                    pv, err = record_page_view(item)
                    if pv:
                        accepted += 1
                        page_view_id = pv.id
                elif item_type == 'update':
                    pv, err = update_page_view(item)
                    if pv:
                        accepted += 1
                        page_view_id = pv.id
                else:
                    ev, err = record_event(item)
                    if ev:
                        accepted += 1
            db.session.commit()
            result['accepted'] = accepted
            if page_view_id:
                result['page_view_id'] = page_view_id
            return result, 200

        if kind in ('pageview', 'page_view'):
            page_view, err = record_page_view(data)
            if err:
                db.session.rollback()
                return {'ok': False, 'error': err}, 400
            # Optional nested events with the page view
            events = data.get('events') or []
            if isinstance(events, list):
                for item in events[:_MAX_EVENTS_PER_REQUEST]:
                    if isinstance(item, dict):
                        item.setdefault('visitor_id', data.get('visitor_id'))
                        item.setdefault('session_id', data.get('session_id'))
                        record_event(item, page_view=page_view)
            db.session.commit()
            result['page_view_id'] = page_view.id
            return result, 200

        if kind == 'update':
            page_view, err = update_page_view(data)
            if err:
                db.session.rollback()
                return {'ok': False, 'error': err}, 400
            db.session.commit()
            result['page_view_id'] = page_view.id
            return result, 200

        if kind == 'event':
            event, err = record_event(data)
            if err:
                db.session.rollback()
                return {'ok': False, 'error': err}, 400
            db.session.commit()
            result['event_id'] = event.id
            return result, 200

        return {'ok': False, 'error': 'unknown_type'}, 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Analytics collect failed')
        return {'ok': False, 'error': 'server_error'}, 500


# ---- admin aggregations ----------------------------------------------------

def _parse_date_range(args):
    """Return UTC database bounds for ranges defined in Sanford local time."""
    local_now = datetime.now(DEALERSHIP_TIMEZONE)
    now = local_now.astimezone(timezone.utc).replace(tzinfo=None)
    end = now
    range_key = (args.get('range') or '30d').strip().lower()

    custom_start = args.get('start')
    custom_end = args.get('end')
    if range_key == 'custom' and custom_start:
        try:
            start_local = datetime.strptime(custom_start, '%Y-%m-%d').replace(
                tzinfo=DEALERSHIP_TIMEZONE,
            )
            if custom_end:
                end_local = (
                    datetime.strptime(custom_end, '%Y-%m-%d')
                    + timedelta(days=1) - timedelta(microseconds=1)
                ).replace(tzinfo=DEALERSHIP_TIMEZONE)
                end = dealership_local_to_utc(end_local)
            else:
                end = now
            start = dealership_local_to_utc(start_local)
            local_end_date = end_local.date() if custom_end else local_now.date()
            days = max(1, (local_end_date - start_local.date()).days + 1)
            return start, end, days, 'custom'
        except ValueError:
            range_key = '30d'

    mapping = {
        '24h': 1,
        '7d': 7,
        '14d': 14,
        '30d': 30,
        '90d': 90,
        '180d': 180,
        '365d': 365,
    }
    days = mapping.get(range_key, 30)
    if range_key == '24h':
        start = now - timedelta(hours=24)
    else:
        start_local = (local_now - timedelta(days=days - 1)).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        start = dealership_local_to_utc(start_local)
    return start, end, days, range_key if range_key in mapping else '30d'


def _pv_filter(query, start, end, page_type=None, device=None):
    query = query.filter(PageView.created_at >= start, PageView.created_at <= end)
    query = query.filter(PageView.device_type != 'bot')
    if page_type:
        query = query.filter(PageView.page_type == page_type)
    if device:
        query = query.filter(PageView.device_type == device)
    return query


def _ev_filter(query, start, end):
    return query.filter(
        AnalyticsEvent.created_at >= start,
        AnalyticsEvent.created_at <= end,
    )


def _pct(part, whole):
    if not whole:
        return 0.0
    return round((part / whole) * 100.0, 1)


def _avg(total, count):
    if not count:
        return 0.0
    return round(total / count, 1)


MONTHLY_ACTIVITY_METRICS = (
    ('page_views', 'Page views'),
    ('vehicle_views', 'Vehicle views'),
    ('qr_scans', 'Lot QR scans'),
    ('contact_clicks', 'Call / text / email clicks'),
    ('other_events', 'Other tracked events'),
    ('leads', 'Non-spam leads'),
    ('sales', 'Vehicles sold'),
)


def build_monthly_activity_report(now=None):
    """Compare recorded activity by local calendar month, independently of dashboard filters."""
    now = now or utcnow()
    current_month = to_dealership_time(now).date().replace(day=1)
    buckets = defaultdict(lambda: defaultdict(int))
    first_month = {}

    def add(timestamp, metric):
        month = to_dealership_time(timestamp).date().replace(day=1)
        buckets[month][metric] += 1
        if metric not in first_month or month < first_month[metric]:
            first_month[metric] = month

    views = db.session.query(PageView.created_at, PageView.page_type).filter(
        PageView.created_at <= now,
        PageView.device_type != 'bot',
    )
    for timestamp, page_type in views.yield_per(1000):
        add(timestamp, 'page_views')
        if page_type == 'vehicle_detail':
            add(timestamp, 'vehicle_views')

    events = db.session.query(AnalyticsEvent.created_at, AnalyticsEvent.event_name).outerjoin(
        PageView, AnalyticsEvent.page_view_id == PageView.id,
    ).filter(
        AnalyticsEvent.created_at <= now,
        (PageView.id.is_(None)) | (PageView.device_type != 'bot'),
    )
    contact_events = {'click_to_call', 'click_to_sms', 'click_to_email'}
    for timestamp, name in events.yield_per(1000):
        if name == 'qr_scan':
            add(timestamp, 'qr_scans')
        elif name in contact_events:
            add(timestamp, 'contact_clicks')
        elif name not in {'page_view', 'view_item', 'generate_lead'}:
            add(timestamp, 'other_events')

    leads = db.session.query(Lead.created_at).filter(
        Lead.created_at <= now, Lead.is_spam.is_(False),
    )
    for (timestamp,) in leads.yield_per(1000):
        add(timestamp, 'leads')

    sales = db.session.query(Vehicle.sold_at).filter(
        Vehicle.status == 'sold', Vehicle.sold_at.isnot(None), Vehicle.sold_at <= now,
    )
    for (timestamp,) in sales.yield_per(1000):
        add(timestamp, 'sales')

    months = []
    if first_month:
        month = min(first_month.values())
        while month <= current_month:
            values = {
                metric: buckets[month][metric]
                if metric in first_month and month >= first_month[metric] else None
                for metric, _ in MONTHLY_ACTIVITY_METRICS
            }
            months.append({'month': month, 'partial': month == current_month, 'values': values})
            month = date(month.year + (month.month == 12), month.month % 12 + 1, 1)

    seasonal = []
    for month_number in range(1, 13):
        values = {}
        for metric, _ in MONTHLY_ACTIVITY_METRICS:
            samples = [
                row['values'][metric] for row in months
                if row['month'].month == month_number
                and not row['partial']
                and metric in first_month and row['month'] > first_month[metric]
            ]
            values[metric] = {
                'average': sum(samples) / len(samples) if samples else None,
                'samples': len(samples),
            }
        seasonal.append({'label': calendar.month_name[month_number], 'values': values})

    comparisons = []
    for metric, label in MONTHLY_ACTIVITY_METRICS:
        available = [row for row in seasonal if row['values'][metric]['samples']]
        if len(available) < 2:
            continue
        lowest = min(row['values'][metric]['average'] for row in available)
        highest = max(row['values'][metric]['average'] for row in available)
        comparisons.append({
            'label': label,
            'lowest': [row['label'] for row in available if row['values'][metric]['average'] == lowest],
            'highest': [row['label'] for row in available if row['values'][metric]['average'] == highest],
            'low_value': lowest,
            'high_value': highest,
        })

    return {
        'metrics': MONTHLY_ACTIVITY_METRICS,
        'months': list(reversed(months)),
        'seasonal': seasonal,
        'comparisons': comparisons,
        'undated_sales': Vehicle.query.filter(
            Vehicle.status == 'sold', Vehicle.sold_at.is_(None),
        ).count(),
    }


def build_acquisition_report(start, end, page_type=None, device=None):
    """Attribute in-range inquiries to the first recorded page of each session."""
    eligible = _pv_filter(
        db.session.query(PageView.visitor_id, PageView.session_id),
        start, end, page_type=page_type, device=device,
    ).distinct().subquery()
    ranked = (
        db.session.query(
            PageView.visitor_id, PageView.session_id, PageView.created_at,
            PageView.utm_source, PageView.utm_medium, PageView.utm_campaign,
            PageView.gclid, PageView.fbclid, PageView.referrer_host,
            func.row_number().over(
                partition_by=(PageView.visitor_id, PageView.session_id),
                order_by=(PageView.created_at, PageView.id),
            ).label('position'),
        )
        .join(eligible, (PageView.visitor_id == eligible.c.visitor_id)
              & (PageView.session_id == eligible.c.session_id))
        .filter(PageView.device_type != 'bot', PageView.created_at <= end)
        .subquery()
    )
    # Rank before applying date/page filters so later pages cannot steal credit.
    landings = db.session.query(ranked).filter(ranked.c.position == 1).subquery()
    event_names = ('click_to_call', 'click_to_sms', 'click_to_email', 'generate_lead')
    events = _ev_filter(
        db.session.query(
            AnalyticsEvent.visitor_id, AnalyticsEvent.session_id,
            *[
                func.sum(case((AnalyticsEvent.event_name == name, 1), else_=0)).label(name)
                for name in event_names
            ],
        ),
        start, end,
    ).join(
        landings,
        (AnalyticsEvent.visitor_id == landings.c.visitor_id)
        & (AnalyticsEvent.session_id == landings.c.session_id),
    ).filter(
        AnalyticsEvent.event_name.in_(event_names),
        AnalyticsEvent.created_at >= landings.c.created_at,
    )
    if page_type:
        events = events.filter(AnalyticsEvent.page_type == page_type)
    counts = events.group_by(
        AnalyticsEvent.visitor_id, AnalyticsEvent.session_id,
    ).subquery()
    sessions = db.session.query(
        landings,
        *[func.coalesce(counts.c[name], 0).label(name) for name in event_names],
    ).outerjoin(
        counts,
        (landings.c.visitor_id == counts.c.visitor_id)
        & (landings.c.session_id == counts.c.session_id),
    )

    own_hosts = {_referrer_host(current_app.config.get('SITE_URL', ''))}
    if has_request_context():
        own_hosts.add(_referrer_host(request.url_root))
    groups = {}
    for session in sessions.yield_per(500):
        referrer = session.referrer_host
        external = bool(referrer and referrer not in own_hosts)
        source = session.utm_source or (
            'google' if session.gclid else
            'facebook' if session.fbclid else
            referrer if external else '(direct)'
        )
        medium = session.utm_medium or (
            'cpc' if session.gclid else
            '(not set)' if session.utm_source or session.fbclid else
            'referral' if external else '(none)'
        )
        campaign = session.utm_campaign or '(not set)'
        key = (source, medium, campaign)
        if key not in groups:
            groups[key] = {
                'source': source, 'medium': medium, 'campaign': campaign,
                'sessions': 0, 'converting_sessions': 0,
                'calls': 0, 'texts': 0, 'emails': 0, 'leads': 0,
            }
        row = groups[key]
        row['sessions'] += 1
        values = [getattr(session, name) for name in event_names]
        row['converting_sessions'] += int(any(values))
        for metric, value in zip(('calls', 'texts', 'emails', 'leads'), values):
            row[metric] += value

    rows = sorted(
        groups.values(),
        key=lambda row: (
            -row['converting_sessions'], -row['sessions'],
            row['source'], row['medium'], row['campaign'],
        ),
    )
    totals = {
        key: sum(row[key] for row in rows)
        for key in ('sessions', 'converting_sessions', 'calls', 'texts', 'emails', 'leads')
    }
    for row in [*rows, totals]:
        row['conversion_rate'] = _pct(row['converting_sessions'], row['sessions'])
    return {'rows': rows, 'totals': totals}


def build_analytics_dashboard(args):
    """Build the full admin analytics context dict."""
    start, end, days, range_key = _parse_date_range(args)
    page_type = (args.get('page_type') or '').strip() or None
    device = (args.get('device') or '').strip() or None

    # Previous period for comparison
    period_len = end - start
    prev_end = start - timedelta(seconds=1)
    prev_start = prev_end - period_len

    def base_q():
        return _pv_filter(PageView.query, start, end, page_type=page_type, device=device)

    def prev_q():
        return _pv_filter(PageView.query, prev_start, prev_end, page_type=page_type, device=device)

    total_views = base_q().count()
    prev_views = prev_q().count()

    unique_visitors = base_q().with_entities(func.count(func.distinct(PageView.visitor_id))).scalar() or 0
    prev_visitors = prev_q().with_entities(func.count(func.distinct(PageView.visitor_id))).scalar() or 0

    unique_sessions = base_q().with_entities(func.count(func.distinct(PageView.session_id))).scalar() or 0
    prev_sessions = prev_q().with_entities(func.count(func.distinct(PageView.session_id))).scalar() or 0

    engaged_views = base_q().filter(PageView.is_engaged.is_(True)).count()
    bounce_views = base_q().filter(PageView.is_bounce.is_(True)).count()

    inventory_data = build_inventory_analytics(start, end)

    duration_row = base_q().with_entities(
        func.coalesce(func.avg(PageView.duration_seconds), 0),
        func.coalesce(func.avg(PageView.scroll_depth_pct), 0),
        func.coalesce(func.sum(PageView.duration_seconds), 0),
    ).first()
    avg_duration = round(float(duration_row[0] or 0), 1)
    avg_scroll = round(float(duration_row[1] or 0), 1)
    total_time = int(duration_row[2] or 0)

    prev_duration = prev_q().with_entities(func.coalesce(func.avg(PageView.duration_seconds), 0)).scalar() or 0

    # Events
    event_q = _ev_filter(AnalyticsEvent.query, start, end)
    if page_type:
        event_q = event_q.filter(AnalyticsEvent.page_type == page_type)
    total_events = event_q.count()
    lead_events = event_q.filter(AnalyticsEvent.event_name == 'generate_lead').count()
    call_events = event_q.filter(AnalyticsEvent.event_name == 'click_to_call').count()
    sms_events = event_q.filter(AnalyticsEvent.event_name == 'click_to_sms').count()
    email_events = event_q.filter(AnalyticsEvent.event_name == 'click_to_email').count()
    filter_events = event_q.filter(AnalyticsEvent.event_name == 'inventory_filter').count()
    gallery_events = event_q.filter(AnalyticsEvent.event_name == 'gallery_engagement').count()
    payment_events = event_q.filter(AnalyticsEvent.event_name == 'payment_calculated').count()
    download_events = event_q.filter(AnalyticsEvent.event_name == 'file_download').count()
    vehicle_view_events = event_q.filter(AnalyticsEvent.event_name == 'view_item').count()

    homepage_event_counts = {
        row.event_name: row.count
        for row in _ev_filter(db.session.query(
            AnalyticsEvent.event_name,
            func.count(AnalyticsEvent.id).label('count'),
        ), start, end)
        .filter(
            AnalyticsEvent.page_type == 'home',
            AnalyticsEvent.event_name.in_(
                ('homepage_inventory_click', 'featured_vehicle_click', 'homepage_inventory_search'),
            ),
        )
        .group_by(AnalyticsEvent.event_name)
        .all()
    }
    homepage_shopper_ids = _ev_filter(
        AnalyticsEvent.query, start, end,
    ).filter(
        AnalyticsEvent.page_type == 'home',
        AnalyticsEvent.event_name.in_(
            ('homepage_inventory_click', 'featured_vehicle_click', 'homepage_inventory_search'),
        ),
    ).with_entities(AnalyticsEvent.visitor_id).distinct()
    unique_homepage_shoppers = homepage_shopper_ids.count()
    homepage_visitor_ids = _pv_filter(
        db.session.query(PageView.visitor_id), start, end, page_type='home',
    ).union(homepage_shopper_ids).subquery()
    homepage_visitors = db.session.query(func.count()).select_from(
        homepage_visitor_ids,
    ).scalar() or 0
    homepage_engagement = {
        'inventory_clicks': homepage_event_counts.get('homepage_inventory_click', 0),
        'vehicle_clicks': homepage_event_counts.get('featured_vehicle_click', 0),
        'searches': homepage_event_counts.get('homepage_inventory_search', 0),
        'unique_shoppers': unique_homepage_shoppers,
        'visitors': homepage_visitors,
        'shopper_rate': _pct(unique_homepage_shoppers, homepage_visitors),
    }

    def delta(current, previous):
        if previous == 0:
            return None if current == 0 else 100.0
        return round(((current - previous) / previous) * 100.0, 1)

    kpis = {
        'page_views': total_views,
        'page_views_delta': delta(total_views, prev_views),
        'unique_visitors': unique_visitors,
        'unique_visitors_delta': delta(unique_visitors, prev_visitors),
        'sessions': unique_sessions,
        'sessions_delta': delta(unique_sessions, prev_sessions),
        'avg_duration': avg_duration,
        'avg_duration_delta': delta(avg_duration, float(prev_duration or 0)),
        'avg_scroll': avg_scroll,
        'bounce_rate': _pct(bounce_views, total_views),
        'engagement_rate': _pct(engaged_views, total_views),
        'pages_per_session': _avg(total_views, unique_sessions),
        'total_time_seconds': total_time,
        'total_events': total_events,
        'leads': lead_events,
        'calls': call_events,
        'sms': sms_events,
        'emails': email_events,
        'vehicle_views': vehicle_view_events,
        'filters': filter_events,
        'gallery': gallery_events,
        'payments': payment_events,
        'downloads': download_events,
    }

    # Stored timestamps are naive UTC; reporting buckets use Sanford local time.
    ts_rows = (
        _pv_filter(db.session.query(
            PageView.created_at,
            PageView.visitor_id,
            PageView.session_id,
            PageView.duration_seconds,
            PageView.is_engaged,
        ), start, end, page_type=page_type, device=device)
        .all()
    )
    daily_buckets = defaultdict(lambda: {
        'views': 0, 'visitors': set(), 'sessions': set(),
        'duration_total': 0, 'duration_count': 0,
    })
    hourly_buckets = defaultdict(lambda: {'views': 0, 'visitors': set(), 'sessions': set()})
    hour_counts = [0] * 24
    hour_engaged = [0] * 24
    dow_counts = [0] * 7
    for row in ts_rows:
        if not row.created_at:
            continue
        local_time = to_dealership_time(row.created_at)
        day_bucket = daily_buckets[local_time.date()]
        day_bucket['views'] += 1
        if row.visitor_id is not None:
            day_bucket['visitors'].add(row.visitor_id)
        if row.session_id is not None:
            day_bucket['sessions'].add(row.session_id)
        if row.duration_seconds is not None:
            day_bucket['duration_total'] += row.duration_seconds
            day_bucket['duration_count'] += 1

        hour_bucket = hourly_buckets[row.created_at.replace(
            minute=0, second=0, microsecond=0,
        )]
        hour_bucket['views'] += 1
        if row.visitor_id is not None:
            hour_bucket['visitors'].add(row.visitor_id)
        if row.session_id is not None:
            hour_bucket['sessions'].add(row.session_id)
        hour_counts[local_time.hour] += 1
        if row.is_engaged:
            hour_engaged[local_time.hour] += 1
        dow_counts[local_time.weekday()] += 1

    daily_map = {
        day.isoformat(): {
            'views': bucket['views'],
            'visitors': len(bucket['visitors']),
            'sessions': len(bucket['sessions']),
            'avg_duration': round(
                bucket['duration_total'] / bucket['duration_count'], 1,
            ) if bucket['duration_count'] else 0,
        }
        for day, bucket in daily_buckets.items()
    }
    daily_labels = []
    daily_views = []
    daily_visitors = []
    daily_sessions = []
    daily_duration = []
    local_start = to_dealership_time(start)
    local_end = to_dealership_time(end)
    if range_key == '24h':
        hour_utc = start.replace(minute=0, second=0, microsecond=0)
        end_hour_utc = end.replace(minute=0, second=0, microsecond=0)
        while hour_utc <= end_hour_utc:
            local_hour = to_dealership_time(hour_utc)
            daily_labels.append(local_hour.strftime('%m/%d %I %p %Z'))
            bucket = hourly_buckets.get(
                hour_utc, {'views': 0, 'visitors': set(), 'sessions': set()},
            )
            daily_views.append(bucket['views'])
            daily_visitors.append(len(bucket['visitors']))
            daily_sessions.append(len(bucket['sessions']))
            daily_duration.append(0)
            hour_utc += timedelta(hours=1)
    else:
        d = local_start.date()
        while d <= local_end.date():
            key = str(d)
            daily_labels.append(d.strftime('%b %d'))
            cell = daily_map.get(key, {'views': 0, 'visitors': 0, 'sessions': 0, 'avg_duration': 0})
            daily_views.append(cell['views'])
            daily_visitors.append(cell['visitors'])
            daily_sessions.append(cell['sessions'])
            daily_duration.append(cell['avg_duration'])
            d += timedelta(days=1)

    # ---- top pages ----
    top_pages = (
        _pv_filter(db.session.query(
            PageView.path,
            PageView.page_type,
            func.count(PageView.id).label('views'),
            func.count(func.distinct(PageView.visitor_id)).label('visitors'),
            func.coalesce(func.avg(PageView.duration_seconds), 0).label('avg_duration'),
            func.coalesce(func.avg(PageView.scroll_depth_pct), 0).label('avg_scroll'),
            func.sum(case((PageView.is_bounce.is_(True), 1), else_=0)).label('bounces'),
        ), start, end, page_type=page_type, device=device)
        .group_by(PageView.path, PageView.page_type)
        .order_by(func.count(PageView.id).desc())
        .limit(20)
        .all()
    )
    top_pages_data = [{
        'path': r.path,
        'page_type': r.page_type or 'other',
        'page_type_label': PAGE_TYPE_LABELS.get(r.page_type or 'other', r.page_type or 'Other'),
        'views': r.views,
        'visitors': r.visitors,
        'avg_duration': round(float(r.avg_duration or 0), 1),
        'avg_scroll': round(float(r.avg_scroll or 0), 1),
        'bounce_rate': _pct(int(r.bounces or 0), r.views),
    } for r in top_pages]

    # ---- page type breakdown ----
    page_type_rows = (
        _pv_filter(db.session.query(
            PageView.page_type,
            func.count(PageView.id).label('views'),
            func.count(func.distinct(PageView.visitor_id)).label('visitors'),
            func.coalesce(func.avg(PageView.duration_seconds), 0).label('avg_duration'),
        ), start, end, page_type=None, device=device)
        .group_by(PageView.page_type)
        .order_by(func.count(PageView.id).desc())
        .all()
    )
    page_types_data = [{
        'key': r.page_type or 'other',
        'label': PAGE_TYPE_LABELS.get(r.page_type or 'other', r.page_type or 'Other'),
        'views': r.views,
        'visitors': r.visitors,
        'avg_duration': round(float(r.avg_duration or 0), 1),
        'share': _pct(r.views, total_views) if not page_type else _pct(r.views, sum(x.views for x in page_type_rows) or 1),
    } for r in page_type_rows]

    # ---- devices / browsers / OS ----
    def breakdown(column):
        rows = (
            _pv_filter(db.session.query(
                column,
                func.count(PageView.id).label('views'),
                func.count(func.distinct(PageView.visitor_id)).label('visitors'),
            ), start, end, page_type=page_type, device=None if column is PageView.device_type else device)
            .group_by(column)
            .order_by(func.count(PageView.id).desc())
            .all()
        )
        return [{
            'label': (r[0] or 'Unknown').title() if column is PageView.device_type else (r[0] or 'Unknown'),
            'views': r.views,
            'visitors': r.visitors,
            'share': _pct(r.views, total_views if total_views else sum(x.views for x in rows) or 1),
        } for r in rows if (r[0] or '') != 'bot']

    devices_data = breakdown(PageView.device_type)
    browsers_data = breakdown(PageView.browser)
    os_data = breakdown(PageView.os)

    # ---- traffic sources ----
    referrer_rows = (
        _pv_filter(db.session.query(
            PageView.referrer_host,
            func.count(PageView.id).label('views'),
            func.count(func.distinct(PageView.visitor_id)).label('visitors'),
        ), start, end, page_type=page_type, device=device)
        .group_by(PageView.referrer_host)
        .order_by(func.count(PageView.id).desc())
        .limit(15)
        .all()
    )
    referrers_data = []
    direct_views = 0
    for r in referrer_rows:
        if not r.referrer_host:
            direct_views += r.views
            continue
        referrers_data.append({
            'host': r.referrer_host,
            'views': r.views,
            'visitors': r.visitors,
            'share': _pct(r.views, total_views),
        })
    if direct_views:
        referrers_data.insert(0, {
            'host': '(direct / none)',
            'views': direct_views,
            'visitors': 0,
            'share': _pct(direct_views, total_views),
        })

    utm_source_rows = (
        _pv_filter(db.session.query(
            PageView.utm_source,
            func.count(PageView.id).label('views'),
            func.count(func.distinct(PageView.visitor_id)).label('visitors'),
        ), start, end, page_type=page_type, device=device)
        .filter(PageView.utm_source.isnot(None), PageView.utm_source != '')
        .group_by(PageView.utm_source)
        .order_by(func.count(PageView.id).desc())
        .limit(15)
        .all()
    )
    utm_sources_data = [{
        'source': r.utm_source,
        'views': r.views,
        'visitors': r.visitors,
    } for r in utm_source_rows]

    utm_campaign_rows = (
        _pv_filter(db.session.query(
            PageView.utm_campaign,
            PageView.utm_source,
            func.count(PageView.id).label('views'),
            func.count(func.distinct(PageView.visitor_id)).label('visitors'),
        ), start, end, page_type=page_type, device=device)
        .filter(PageView.utm_campaign.isnot(None), PageView.utm_campaign != '')
        .group_by(PageView.utm_campaign, PageView.utm_source)
        .order_by(func.count(PageView.id).desc())
        .limit(15)
        .all()
    )
    utm_campaigns_data = [{
        'campaign': r.utm_campaign,
        'source': r.utm_source or '—',
        'views': r.views,
        'visitors': r.visitors,
    } for r in utm_campaign_rows]

    # Paid click ids
    gclid_views = base_q().filter(PageView.gclid.isnot(None), PageView.gclid != '').count()
    fbclid_views = base_q().filter(PageView.fbclid.isnot(None), PageView.fbclid != '').count()

    # ---- top vehicles ----
    vehicle_rows = (
        _pv_filter(db.session.query(
            PageView.vehicle_id,
            func.count(PageView.id).label('views'),
            func.count(func.distinct(PageView.visitor_id)).label('visitors'),
            func.coalesce(func.avg(PageView.duration_seconds), 0).label('avg_duration'),
            func.coalesce(func.avg(PageView.scroll_depth_pct), 0).label('avg_scroll'),
        ), start, end, page_type=page_type, device=device)
        .filter(PageView.vehicle_id.isnot(None))
        .group_by(PageView.vehicle_id)
        .order_by(func.count(PageView.id).desc())
        .limit(15)
        .all()
    )
    page_view_vehicle_ids = {r.vehicle_id for r in vehicle_rows}
    qr_scan_rows = (
        _ev_filter(db.session.query(
            AnalyticsEvent.vehicle_id,
            func.count(AnalyticsEvent.id).label('scans'),
        ), start, end)
        .filter(
            AnalyticsEvent.event_name == 'qr_scan',
            AnalyticsEvent.vehicle_id.isnot(None),
        )
        .group_by(AnalyticsEvent.vehicle_id)
        .order_by(func.count(AnalyticsEvent.id).desc())
        .limit(15)
        .all()
    )
    vehicle_ids = list(dict.fromkeys([
        *page_view_vehicle_ids,
        *(r.vehicle_id for r in qr_scan_rows),
    ]))
    vehicles_by_id = {}
    if vehicle_ids:
        for v in Vehicle.query.filter(Vehicle.id.in_(vehicle_ids)).all():
            vehicles_by_id[v.id] = v

    # Interest events per vehicle
    vehicle_interest = defaultdict(
        lambda: {'calls': 0, 'leads': 0, 'gallery': 0, 'payments': 0, 'qr_scans': 0},
    )
    if vehicle_ids:
        interest_rows = (
            _ev_filter(db.session.query(
                AnalyticsEvent.vehicle_id,
                AnalyticsEvent.event_name,
                func.count(AnalyticsEvent.id),
            ), start, end)
            .filter(AnalyticsEvent.vehicle_id.in_(vehicle_ids))
            .group_by(AnalyticsEvent.vehicle_id, AnalyticsEvent.event_name)
            .all()
        )
        for vid, ename, cnt in interest_rows:
            if ename == 'click_to_call':
                vehicle_interest[vid]['calls'] += cnt
            elif ename == 'generate_lead':
                vehicle_interest[vid]['leads'] += cnt
            elif ename == 'gallery_engagement':
                vehicle_interest[vid]['gallery'] += cnt
            elif ename == 'payment_calculated':
                vehicle_interest[vid]['payments'] += cnt
            elif ename == 'qr_scan':
                vehicle_interest[vid]['qr_scans'] += cnt

    top_vehicles_data = []
    for r in vehicle_rows:
        v = vehicles_by_id.get(r.vehicle_id)
        interest = vehicle_interest.get(r.vehicle_id, {})
        top_vehicles_data.append({
            'id': r.vehicle_id,
            'title': v.title if v else f'Vehicle #{r.vehicle_id}',
            'slug': v.slug if v else None,
            'status': v.status if v else None,
            'price': float(v.display_price) if v and v.display_price is not None else None,
            'views': r.views,
            'visitors': r.visitors,
            'avg_duration': round(float(r.avg_duration or 0), 1),
            'avg_scroll': round(float(r.avg_scroll or 0), 1),
            'calls': interest.get('calls', 0),
            'leads': interest.get('leads', 0),
            'gallery': interest.get('gallery', 0),
            'payments': interest.get('payments', 0),
            'qr_scans': interest.get('qr_scans', 0),
        })

    for r in qr_scan_rows:
        if r.vehicle_id in page_view_vehicle_ids:
            continue
        v = vehicles_by_id.get(r.vehicle_id)
        top_vehicles_data.append({
            'id': r.vehicle_id,
            'title': v.title if v else f'Vehicle #{r.vehicle_id}',
            'slug': v.slug if v else None,
            'status': v.status if v else None,
            'price': float(v.display_price) if v and v.display_price is not None else None,
            'views': 0,
            'visitors': 0,
            'avg_duration': 0,
            'avg_scroll': 0,
            'calls': 0,
            'leads': 0,
            'gallery': 0,
            'payments': 0,
            'qr_scans': r.scans,
        })

    # ---- event breakdown ----
    event_rows = (
        _ev_filter(db.session.query(
            AnalyticsEvent.event_name,
            AnalyticsEvent.event_category,
            func.count(AnalyticsEvent.id).label('count'),
        ), start, end)
        .group_by(AnalyticsEvent.event_name, AnalyticsEvent.event_category)
        .order_by(func.count(AnalyticsEvent.id).desc())
        .all()
    )
    events_data = [{
        'name': r.event_name,
        'label': EVENT_LABELS.get(r.event_name, r.event_name.replace('_', ' ').title()),
        'category': r.event_category or 'other',
        'count': r.count,
    } for r in event_rows]

    # ---- landing pages ----
    landing_rows = (
        _pv_filter(db.session.query(
            PageView.landing_path,
            func.count(func.distinct(PageView.session_id)).label('sessions'),
            func.count(PageView.id).label('views'),
        ), start, end, page_type=page_type, device=device)
        .filter(PageView.landing_path.isnot(None))
        .group_by(PageView.landing_path)
        .order_by(func.count(func.distinct(PageView.session_id)).desc())
        .limit(12)
        .all()
    )
    landings_data = [{
        'path': r.landing_path,
        'sessions': r.sessions,
        'views': r.views,
    } for r in landing_rows]

    # ---- recent activity ----
    recent_views = (
        _pv_filter(PageView.query, start, end, page_type=page_type, device=device)
        .order_by(PageView.created_at.desc())
        .limit(25)
        .all()
    )
    recent_view_vehicle_ids = [pv.vehicle_id for pv in recent_views if pv.vehicle_id]
    recent_vehicles = {}
    if recent_view_vehicle_ids:
        for v in Vehicle.query.filter(Vehicle.id.in_(recent_view_vehicle_ids)).all():
            recent_vehicles[v.id] = v

    recent_views_data = [{
        'id': pv.id,
        'created_at': pv.created_at,
        'path': pv.path,
        'page_type': pv.page_type,
        'page_type_label': PAGE_TYPE_LABELS.get(pv.page_type or 'other', pv.page_type or 'Other'),
        'device_type': pv.device_type,
        'browser': pv.browser,
        'os': pv.os,
        'duration_seconds': pv.duration_seconds or 0,
        'scroll_depth_pct': pv.scroll_depth_pct or 0,
        'is_engaged': pv.is_engaged,
        'is_bounce': pv.is_bounce,
        'referrer_host': pv.referrer_host or 'direct',
        'utm_source': pv.utm_source,
        'vehicle_title': recent_vehicles[pv.vehicle_id].title if pv.vehicle_id in recent_vehicles else None,
        'visitor_short': (pv.visitor_id or '')[:8],
    } for pv in recent_views]

    recent_events = (
        _ev_filter(AnalyticsEvent.query, start, end)
        .order_by(AnalyticsEvent.created_at.desc())
        .limit(25)
        .all()
    )
    recent_events_data = [{
        'created_at': ev.created_at,
        'name': ev.event_name,
        'label': EVENT_LABELS.get(ev.event_name, ev.event_name.replace('_', ' ').title()),
        'category': ev.event_category or 'other',
        'path': ev.path,
        'event_label': ev.label,
        'vehicle_id': ev.vehicle_id,
        'value': ev.value,
    } for ev in recent_events]

    # ---- languages / screens (interest signals) ----
    lang_rows = (
        _pv_filter(db.session.query(
            PageView.language,
            func.count(PageView.id).label('views'),
        ), start, end, page_type=page_type, device=device)
        .filter(PageView.language.isnot(None), PageView.language != '')
        .group_by(PageView.language)
        .order_by(func.count(PageView.id).desc())
        .limit(8)
        .all()
    )
    languages_data = [{'label': r.language, 'views': r.views} for r in lang_rows]

    # Engagement duration buckets
    duration_buckets = [
        ('0–10s', 0, 10),
        ('10–30s', 10, 30),
        ('30–60s', 30, 60),
        ('1–3m', 60, 180),
        ('3–10m', 180, 600),
        ('10m+', 600, 10**9),
    ]
    # Single query then bucket in Python
    dur_values = [
        row[0] or 0
        for row in _pv_filter(
            db.session.query(PageView.duration_seconds),
            start, end, page_type=page_type, device=device,
        ).all()
    ]
    duration_dist = []
    for label, lo, hi in duration_buckets:
        count = sum(1 for d in dur_values if lo <= d < hi)
        duration_dist.append({'label': label, 'count': count, 'share': _pct(count, len(dur_values))})

    scroll_buckets = [
        ('0–25%', 0, 25),
        ('25–50%', 25, 50),
        ('50–75%', 50, 75),
        ('75–100%', 75, 101),
    ]
    scroll_values = [
        row[0] or 0
        for row in _pv_filter(
            db.session.query(PageView.scroll_depth_pct),
            start, end, page_type=page_type, device=device,
        ).all()
    ]
    scroll_dist = []
    for label, lo, hi in scroll_buckets:
        count = sum(1 for s in scroll_values if lo <= s < hi)
        scroll_dist.append({'label': label, 'count': count, 'share': _pct(count, len(scroll_values))})

    return {
        'range_key': range_key,
        'start': start,
        'end': end,
        'days': days,
        'page_type_filter': page_type or '',
        'device_filter': device or '',
        'kpis': kpis,
        'charts': {
            'daily_labels': daily_labels,
            'daily_views': daily_views,
            'daily_visitors': daily_visitors,
            'daily_sessions': daily_sessions,
            'daily_duration': daily_duration,
            'hour_labels': [f'{h:02d}:00' for h in range(24)],
            'hour_counts': hour_counts,
            'hour_engaged': hour_engaged,
            'dow_labels': ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'],
            'dow_counts': dow_counts,
            'duration_dist_labels': [d['label'] for d in duration_dist],
            'duration_dist_counts': [d['count'] for d in duration_dist],
            'scroll_dist_labels': [d['label'] for d in scroll_dist],
            'scroll_dist_counts': [d['count'] for d in scroll_dist],
            'page_type_labels': [p['label'] for p in page_types_data],
            'page_type_views': [p['views'] for p in page_types_data],
            'device_labels': [d['label'] for d in devices_data],
            'device_views': [d['views'] for d in devices_data],
            'browser_labels': [b['label'] for b in browsers_data[:8]],
            'browser_views': [b['views'] for b in browsers_data[:8]],
            'event_labels': [e['label'] for e in events_data[:12]],
            'event_counts': [e['count'] for e in events_data[:12]],
            'aging_labels': inventory_data['aging_labels'],
            'aging_counts': inventory_data['aging_counts'],
        },
        'top_pages': top_pages_data,
        'page_types': page_types_data,
        'devices': devices_data,
        'browsers': browsers_data,
        'os_list': os_data,
        'referrers': referrers_data,
        'utm_sources': utm_sources_data,
        'utm_campaigns': utm_campaigns_data,
        'acquisition': build_acquisition_report(start, end, page_type=page_type, device=device),
        'gclid_views': gclid_views,
        'fbclid_views': fbclid_views,
        'top_vehicles': top_vehicles_data,
        'events': events_data,
        'homepage_engagement': homepage_engagement,
        'landings': landings_data,
        'recent_views': recent_views_data,
        'recent_events': recent_events_data,
        'languages': languages_data,
        'duration_dist': duration_dist,
        'scroll_dist': scroll_dist,
        'page_type_choices': PAGE_TYPE_LABELS,
        'has_data': total_views > 0 or total_events > 0,
        'inventory': inventory_data,
    }


def build_inventory_analytics(start, end):
    """Listing-duration / sell-through stats: how fast inventory moves.

    Unlike the page-view metrics above, this is derived from vehicle records
    themselves (created_at / sold_at), not from analytics beacons.
    """
    sold_vehicles = (
        Vehicle.query
        .filter(Vehicle.status == 'sold', Vehicle.sold_at.isnot(None))
        .filter(Vehicle.sold_at >= start, Vehicle.sold_at <= end)
        .all()
    )

    rows = []
    for v in sold_vehicles:
        days = v.days_on_lot
        if days is None:
            continue
        rows.append({
            'id': v.id,
            'title': v.title,
            'slug': v.slug,
            'body_style': v.body_style or 'Other',
            'make': v.make,
            'price': float(v.display_price) if v.display_price is not None else None,
            'days': days,
            'sold_at': v.sold_at,
            'listed_at': v.created_at,
        })

    durations = [r['days'] for r in rows]
    sold_count = len(rows)
    avg_days_to_sell = round(sum(durations) / sold_count, 1) if sold_count else None
    median_days_to_sell = None
    if durations:
        s = sorted(durations)
        mid = len(s) // 2
        median_days_to_sell = s[mid] if len(s) % 2 else round((s[mid - 1] + s[mid]) / 2, 1)

    fastest_sellers = sorted(rows, key=lambda r: r['days'])[:10]
    slowest_sellers = sorted(rows, key=lambda r: r['days'], reverse=True)[:10]

    def _grouped(key):
        buckets = defaultdict(list)
        for r in rows:
            buckets[r[key]].append(r['days'])
        return sorted(
            [
                {'label': label, 'count': len(days), 'avg_days': round(sum(days) / len(days), 1)}
                for label, days in buckets.items()
            ],
            key=lambda x: -x['count'],
        )

    by_body_style = _grouped('body_style')
    by_make = _grouped('make')[:10]

    # Aging of currently listed (not yet sold) inventory
    available = Vehicle.query.filter(Vehicle.status.in_(['available', 'pending'])).all()
    aging_buckets = [
        ('0–30 days', 0, 30),
        ('31–60 days', 31, 60),
        ('61–90 days', 61, 90),
        ('90+ days', 91, 10 ** 6),
    ]
    aging_counts = {label: 0 for label, _, _ in aging_buckets}
    aging_rows = []
    for v in available:
        days = v.days_on_lot
        if days is None:
            continue
        aging_rows.append({
            'id': v.id,
            'title': v.title,
            'slug': v.slug,
            'status': v.status,
            'days': days,
            'price': float(v.display_price) if v.display_price is not None else None,
        })
        for label, lo, hi in aging_buckets:
            if lo <= days <= hi:
                aging_counts[label] += 1
                break
    aging_rows.sort(key=lambda r: -r['days'])
    avg_current_age = round(sum(r['days'] for r in aging_rows) / len(aging_rows), 1) if aging_rows else None

    return {
        'sold_count': sold_count,
        'avg_days_to_sell': avg_days_to_sell,
        'median_days_to_sell': median_days_to_sell,
        'fastest_sellers': fastest_sellers,
        'slowest_sellers': slowest_sellers,
        'by_body_style': by_body_style,
        'by_make': by_make,
        'aging_labels': [label for label, _, _ in aging_buckets],
        'aging_counts': [aging_counts[label] for label, _, _ in aging_buckets],
        'aging_top': aging_rows[:15],
        'avg_current_age': avg_current_age,
        'available_count': len(aging_rows),
    }


def format_duration(seconds):
    """Human-readable duration for templates."""
    try:
        seconds = int(seconds or 0)
    except (TypeError, ValueError):
        return '0s'
    if seconds < 60:
        return f'{seconds}s'
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f'{minutes}m {sec}s'
    hours, minutes = divmod(minutes, 60)
    return f'{hours}h {minutes}m'
