import math
import os
import re
from uuid import uuid4
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from flask import (
    Blueprint, after_this_request, current_app, flash, jsonify, make_response, redirect,
    render_template, request, send_from_directory, url_for as flask_url_for, abort
)
from sqlalchemy import and_, case, func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload

from app import db
from app.forms import (
    ContactForm, InventoryAlertForm, InventorySearchAlertForm, TestDriveRequestForm,
)
from app.models import (
    AnalyticsEvent, CarfaxReport, Lead, Review, SiteSetting, Vehicle,
)
from app.models import BlogPost
from app.dealercenter import dispatch_new_application, dispatch_new_lead
from app.financing import (
    FinancingEncryptionUnavailable, notify_salespeople_by_textbelt,
    financing_spam_detected, online_application_available, save_application,
    validate_application,
)
from app.buyer_guides import published_buyer_guides
from app.platform import cached_public_response
from app.smart_search import literal_search, parse_search
from app.software_billing import license_price
from app.spam_filter import check_lead_spam_for_request
from app.vehicle_sheet import vehicle_details_print_context
from app.vin_decode import (
    group_vin_decode_data, is_valid_vin, normalize_vin, nhtsa_safety_seo_blurb,
    safety_ratings_from_vehicle,
)
from app.utils import (
    LOW_MILEAGE_THRESHOLD, OLDER_VEHICLE_AGE_YEARS, OLDER_VEHICLE_LOW_MILEAGE_THRESHOLD,
    aggregate_rating_data, business_hours, client_ip, dealership_open_status, dealership_now, format_email_address,
    format_mileage, format_mileage_badge, format_price,
    format_phone_number, notify_new_lead, parse_optional_int, rate_limit_exceeded, sanitize_gsc_tag,
    slugify,
    send_lead_confirmation, structured_data_breadcrumb, structured_data_faq,
    structured_data_how_to, structured_data_item_list, structured_data_local_business,
    structured_data_vehicle, structured_data_website,
)

main = Blueprint('main', __name__)


def _blog_post_description(post):
    """Build a useful search/share description when the editor left it blank."""
    for source, truncate in (
        (post.seo_description, False),
        (post.excerpt, False),
        (post.content, True),
    ):
        text = BeautifulSoup(source or '', 'html.parser').get_text(' ', strip=True)
        text = ' '.join(text.split())
        if text:
            if truncate and len(text) > 160:
                text = text[:157].rsplit(' ', 1)[0].rstrip('.,;:') + '...'
            return text
    return ''


def url_for(endpoint, **values):
    """Use the configured site origin for absolute URLs, not the proxy host."""
    external = values.pop('_external', False)
    url = flask_url_for(endpoint, **values)
    if external:
        return f"{current_app.config['SITE_URL'].rstrip('/')}{url}"
    return url


def _canonical_url():
    """Build a canonical URL without query tracking params."""
    args = dict(request.view_args or {})
    page = request.args.get('page', 1, type=int)
    if page and page > 1 and request.endpoint in {
        'main.inventory', 'main.vehicle_archive', 'main.blog_list',
        'main.inventory_by_city', 'main.inventory_by_make_or_body_city',
        'main.inventory_rebuilt_by_city', 'main.inventory_cheap_by_city',
        'main.inventory_luxury_by_city', 'main.inventory_certified_by_city',
    }:
        args['page'] = page
    return current_app.config['SITE_URL'].rstrip('/') + url_for(request.endpoint, **args)


def _service_area_map():
    """Return dict of slug -> (city, state) for configured service areas."""
    areas = current_app.config.get('SERVICE_AREAS', [])
    return {
        f"{city.lower().replace(' ', '-')}-{state.lower()}": (city, state)
        for city, state in areas
    }


def _available_makes():
    return [
        m[0] for m in db.session.query(Vehicle.make)
        .filter_by(status='available', is_coming_soon=False)
        .distinct()
        .order_by(Vehicle.make)
        .all()
    ]


def _available_body_styles():
    return [
        b[0] for b in db.session.query(Vehicle.body_style)
        .filter_by(status='available', is_coming_soon=False)
        .distinct()
        .order_by(Vehicle.body_style)
        .all()
        if b[0]
    ]


def _brand():
    """Business name without the legal suffix, for length-limited search titles."""
    return re.sub(r',?\s+(?:LLC|Inc\.?)$', '', current_app.config['BUSINESS_NAME'])


def _search_title(text, *suffixes, limit=62):
    """Longest "text | suffix" that fits a search result; the text itself always stays."""
    for suffix in suffixes or (_brand(),):
        candidate = f'{text} | {suffix}'
        if len(candidate) <= limit:
            return candidate
    return text


def _snippet(text, limit=160):
    text = ' '.join(str(text or '').split())
    if len(text) <= limit:
        return text
    return text[:limit - 1].rsplit(' ', 1)[0].rstrip(' ,;:.') + '\u2026'


def _vehicle_title_parts(vehicle):
    """Title facts for a listing, dropping the least useful ones first when too long."""
    city = current_app.config['BUSINESS_CITY']
    state = current_app.config['BUSINESS_STATE']
    facts = f'{vehicle.title}, {format_mileage(vehicle.mileage)}, {format_price(vehicle.display_price)}'
    for text, suffix in (
        (facts, f'{_brand()} {city} {state}'),
        (facts, _brand()),
        (f'{vehicle.title}, {format_price(vehicle.display_price)}', _brand()),
    ):
        candidate = f'{text} | {suffix}'
        if len(candidate) <= 65:
            return candidate
    return f'{vehicle.title}, {format_price(vehicle.display_price)}'


RECENTLY_SOLD_DAYS = 183
RECENTLY_SOLD_LIMIT = 8


def _recently_sold_vehicles():
    """Vehicles sold within roughly the last six months, newest first."""
    from datetime import timedelta
    from app.models import utcnow

    return (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter(
            Vehicle.status == 'sold',
            Vehicle.is_coming_soon.is_(False),
            Vehicle.sold_at.isnot(None),
            Vehicle.sold_at >= utcnow() - timedelta(days=RECENTLY_SOLD_DAYS),
        )
        .order_by(Vehicle.sold_at.desc(), Vehicle.id.desc())
        .limit(RECENTLY_SOLD_LIMIT)
        .all()
    )


def _vehicle_list_query():
    """Base available-vehicle query with images eagerly loaded."""
    return (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter_by(status='available', is_coming_soon=False)
    )


def _coming_soon_query():
    """Public teaser vehicles; these are not yet part of sale inventory."""
    return (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter_by(status='available', is_coming_soon=True)
        .order_by(Vehicle.created_at.desc())
    )


def _available_model_landings():
    """Return unique, inventory-backed make/model landing-page facts."""
    rows = (
        db.session.query(
            Vehicle.make,
            Vehicle.model,
            db.func.count(Vehicle.id).label('vehicle_count'),
            db.func.min(Vehicle.year).label('min_year'),
            db.func.max(Vehicle.year).label('max_year'),
            db.func.min(Vehicle.display_price).label('min_price'),
            db.func.max(Vehicle.display_price).label('max_price'),
            db.func.min(Vehicle.mileage).label('min_mileage'),
            db.func.max(Vehicle.mileage).label('max_mileage'),
            db.func.max(Vehicle.updated_at).label('lastmod'),
        )
        .filter_by(status='available', is_coming_soon=False)
        .group_by(Vehicle.make, Vehicle.model)
        .order_by(Vehicle.make, Vehicle.model)
        .all()
    )
    landings = []
    seen_slugs = set()
    duplicate_slugs = set()
    for row in rows:
        slug = slugify(f'{row.make}-{row.model}')
        if slug in seen_slugs:
            duplicate_slugs.add(slug)
        seen_slugs.add(slug)
        landings.append({
            'slug': slug,
            'make': row.make,
            'model': row.model,
            'count': row.vehicle_count,
            'min_year': row.min_year,
            'max_year': row.max_year,
            'min_price': row.min_price,
            'max_price': row.max_price,
            'min_mileage': row.min_mileage,
            'max_mileage': row.max_mileage,
            'lastmod': row.lastmod,
        })
    return [landing for landing in landings if landing['slug'] not in duplicate_slugs]


_EQUIPMENT_COLUMNS = (
    Vehicle.features, Vehicle.exterior_features, Vehicle.interior_features,
    Vehicle.entertainment_features, Vehicle.mechanical_features, Vehicle.safety_features,
)


def _interpret_search(search):
    """Parse a search box query against what is actually in stock, or None."""
    text = ' '.join((search or '').split())
    if not text:
        return None
    public = Vehicle.query.filter_by(status='available', is_coming_soon=False)
    if public.filter(or_(
        func.lower(Vehicle.stock_number) == text.lower(),
        func.lower(Vehicle.vin) == text.lower(),
    )).first():
        return literal_search(text)
    rows = public.with_entities(
        Vehicle.make, Vehicle.model, Vehicle.body_style, Vehicle.exterior_color,
    ).distinct().all()
    return parse_search(
        text,
        makes=sorted({row[0] for row in rows if row[0]}),
        models=sorted({row[1] for row in rows if row[1]}),
        body_styles=sorted({row[2] for row in rows if row[2]}),
        colors=sorted({row[3] for row in rows if row[3]}),
    )


def _contains_any(columns, fragments):
    return or_(*(
        column.icontains(fragment, autoescape=True)
        for column in columns for fragment in fragments
    ))


def _color_fragments(color):
    return tuple({color, color.replace('grey', 'gray'), color.replace('gray', 'grey')})


def _apply_parsed_search(query, parsed, explicit):
    """Add interpreted filters. ``explicit`` names URL filters, which always win."""
    if parsed.make and 'make' not in explicit:
        query = query.filter(func.lower(Vehicle.make) == parsed.make.lower())
    if parsed.model and 'model' not in explicit:
        query = query.filter(func.lower(Vehicle.model) == parsed.model.lower())
    if parsed.body_style and 'body_style' not in explicit:
        query = query.filter(_contains_any((Vehicle.body_style,), parsed.body_patterns))
    if parsed.title_status and 'title_status' not in explicit:
        query = query.filter(Vehicle.title_status == parsed.title_status)
    if parsed.condition and 'condition' not in explicit:
        query = query.filter(Vehicle.condition == parsed.condition)
    if parsed.min_price is not None and 'min_price' not in explicit:
        query = query.filter(Vehicle.display_price >= parsed.min_price)
    if parsed.max_price is not None and 'max_price' not in explicit:
        query = query.filter(Vehicle.display_price <= parsed.max_price)
    if parsed.min_mileage is not None:
        query = query.filter(Vehicle.mileage >= parsed.min_mileage)
    if parsed.max_mileage is not None and 'max_mileage' not in explicit:
        query = query.filter(Vehicle.mileage <= parsed.max_mileage)
    if parsed.low_mileage:
        # Same rule as the Low Mileage badge (utils.is_low_mileage).
        older_than = dealership_now().year - OLDER_VEHICLE_AGE_YEARS
        query = query.filter(or_(
            Vehicle.mileage < LOW_MILEAGE_THRESHOLD,
            and_(Vehicle.year < older_than, Vehicle.mileage < OLDER_VEHICLE_LOW_MILEAGE_THRESHOLD),
        ))
    if parsed.year:
        query = query.filter(Vehicle.year == parsed.year)
    if parsed.year_min:
        query = query.filter(Vehicle.year >= parsed.year_min)
    if parsed.year_max:
        query = query.filter(Vehicle.year <= parsed.year_max)
    if parsed.drivetrain:
        query = query.filter(_contains_any((Vehicle.drivetrain,), parsed.drivetrain_patterns))
    if parsed.fuel_type:
        query = query.filter(_contains_any((Vehicle.fuel_type,), parsed.fuel_patterns))
        if parsed.fuel_type == 'Gasoline':
            query = query.filter(~Vehicle.fuel_type.icontains('hybrid'))
    if parsed.transmission == 'Manual':
        query = query.filter(
            Vehicle.transmission.icontains('manual'), ~Vehicle.transmission.icontains('auto'),
        )
    elif parsed.transmission == 'Automatic':
        query = query.filter(_contains_any((Vehicle.transmission,), ('automatic', 'cvt', 'dual-clutch')))
    if parsed.color:
        query = query.filter(_contains_any((Vehicle.exterior_color,), _color_fragments(parsed.color)))
    if parsed.interior_color:
        query = query.filter(
            _contains_any((Vehicle.interior_color,), _color_fragments(parsed.interior_color)))
    if parsed.doors:
        query = query.filter(Vehicle.doors == parsed.doors)
    if parsed.seats:
        query = query.filter(Vehicle.passenger_capacity >= parsed.seats)
    for fragments in parsed.feature_patterns:
        query = query.filter(_contains_any(_EQUIPMENT_COLUMNS, fragments))
    for term in parsed.terms:
        query = query.filter(_contains_any((
            Vehicle.make, Vehicle.model, Vehicle.trim, Vehicle.year.cast(db.String),
            Vehicle.stock_number, Vehicle.vin, Vehicle.exterior_color, Vehicle.body_style,
            *_EQUIPMENT_COLUMNS,
        ), (term,)))
    return query


def _build_inventory_query(make=None, model=None, body_style=None, title_status=None,
                           min_price=None, max_price=None, max_mileage=None, search=None,
                           sort='newest', condition=None, parsed=None):
    query = _vehicle_list_query()
    explicit = {
        name for name, value in (
            ('make', make), ('model', model), ('body_style', body_style),
            ('title_status', title_status), ('condition', condition), ('min_price', min_price),
            ('max_price', max_price), ('max_mileage', max_mileage),
        ) if value not in (None, '')
    }
    if make:
        query = query.filter(Vehicle.make == make)
    if model:
        query = query.filter(Vehicle.model == model)
    if body_style:
        query = query.filter(Vehicle.body_style == body_style)
    if title_status:
        query = query.filter(Vehicle.title_status == title_status)
    if condition:
        query = query.filter(Vehicle.condition == condition)
    # hybrid_property display_price is SQL-safe
    if min_price is not None:
        query = query.filter(Vehicle.display_price >= min_price)
    if max_price is not None:
        query = query.filter(Vehicle.display_price <= max_price)
    if max_mileage is not None:
        query = query.filter(Vehicle.mileage <= max_mileage)
    parsed = parsed or _interpret_search(search)
    if parsed:
        query = _apply_parsed_search(query, parsed, explicit)

    sort_map = {
        'newest': Vehicle.created_at.desc(),
        'price_asc': Vehicle.display_price.asc(),
        'price_desc': Vehicle.display_price.desc(),
        'mileage_asc': Vehicle.mileage.asc(),
        'mileage_desc': Vehicle.mileage.desc(),
        'year_desc': Vehicle.year.desc(),
        'year_asc': Vehicle.year.asc(),
    }
    order = sort_map.get(sort or 'newest', Vehicle.created_at.desc())
    return query.order_by(order)


def _closest_matches(parsed, make=None, model=None, body_style=None, min_price=None,
                     max_price=None, max_mileage=None, limit=3):
    """Real in-stock vehicles nearest to a search that matched nothing."""
    make = make or parsed.make
    model = model or parsed.model
    fragments = (body_style.lower(),) if body_style else parsed.body_patterns
    min_price = min_price if min_price is not None else parsed.min_price
    max_price = max_price if max_price is not None else parsed.max_price
    max_mileage = max_mileage if max_mileage is not None else parsed.max_mileage

    def distance(vehicle):
        score = 0.0
        price = float(vehicle.display_price)
        if make and vehicle.make.lower() != make.lower():
            score += 1
        if model and vehicle.model.lower() != model.lower():
            score += 0.5
        if fragments and not any(f in (vehicle.body_style or '').lower() for f in fragments):
            score += 1
        if max_price and price > max_price:
            score += min((price - max_price) / max_price, 3)
        if min_price and price < min_price:
            score += min((min_price - price) / min_price, 3)
        if max_mileage and vehicle.mileage > max_mileage:
            score += min((vehicle.mileage - max_mileage) / max_mileage, 1)
        return score

    vehicles = _vehicle_list_query().order_by(Vehicle.created_at.desc()).all()
    return sorted(vehicles, key=distance)[:limit]


_TITLE_STATUS_LABELS = (
    ('clean', 'Clean title'), ('rebuilt', 'Rebuilt title'), ('salvage', 'Salvage title'),
)


def _inventory_facets():
    """Counts and ranges over the public stock, for filter controls."""
    def counts(column):
        return [
            (value, count) for value, count in
            db.session.query(column, func.count(Vehicle.id))
            .filter(Vehicle.status == 'available', Vehicle.is_coming_soon.is_(False))
            .group_by(column).order_by(column).all()
            if value
        ]

    low, high, mileage, total = (
        db.session.query(
            func.min(Vehicle.display_price), func.max(Vehicle.display_price),
            func.max(Vehicle.mileage), func.count(Vehicle.id),
        )
        .filter(Vehicle.status == 'available', Vehicle.is_coming_soon.is_(False))
        .one()
    )
    by_title = dict(counts(Vehicle.title_status))
    return {
        'makes': counts(Vehicle.make),
        'body_styles': counts(Vehicle.body_style),
        'title_statuses': [
            (value, label, by_title[value])
            for value, label in _TITLE_STATUS_LABELS if by_title.get(value)
        ],
        'price_min': int(low) if low is not None else None,
        'price_max': math.ceil(high) if high is not None else None,
        'mileage_max': mileage,
        'total': total,
    }


def _pagination_url(page_num, endpoint=None, **extra):
    endpoint = endpoint or request.endpoint
    view_args = dict(request.view_args or {})
    args = {k: v for k, v in request.args.items() if k != 'page' and v not in (None, '')}
    args.update(extra)
    args['page'] = page_num
    # Prefer path args from the current landing route
    return url_for(endpoint, **view_args, **args)


def _render_inventory(page, make=None, model=None, body_style=None, title_status=None,
                      min_price=None, max_price=None, max_mileage=None, search=None,
                      sort='newest', landing_h1=None, landing_intro=None,
                      landing_meta_title=None, landing_meta_description=None,
                      landing_breadcrumb=None, landing_canonical=None,
                      landing_faqs=None, condition=None):
    """Shared inventory rendering helper."""
    if landing_canonical:
        landing_canonical = current_app.config['SITE_URL'].rstrip('/') + urlsplit(landing_canonical).path
    parsed = _interpret_search(search)
    query = _build_inventory_query(
        make, model, body_style, title_status,
        min_price, max_price, max_mileage, sort=sort, condition=condition, parsed=parsed,
    )
    if page < 1:
        abort(404)
    pagination = query.paginate(page=page, per_page=12, error_out=False)
    if page > 1 and page > pagination.pages:
        abort(404)

    makes = _available_makes()
    body_styles = _available_body_styles()
    has_filters = any(value is not None and value != '' for value in (
        make, model, body_style, title_status, condition, min_price, max_price, max_mileage, search,
    ))

    home_city = current_app.config['BUSINESS_CITY'].lower().replace(' ', '-')
    home_state = current_app.config['BUSINESS_STATE'].lower()
    link_city = (request.view_args or {}).get('city') or home_city
    link_state = (request.view_args or {}).get('state') or home_state
    area = _service_area_map().get(f'{link_city}-{link_state}'.lower())
    inventory_links = _inventory_landing_links(
        makes, body_styles,
        _vehicle_list_query().filter_by(title_status='rebuilt').first() is not None,
    )
    if request.endpoint == 'main.inventory' and not has_filters:
        min_price_available, max_price_available, certified_count = (
            db.session.query(
                db.func.min(Vehicle.display_price),
                db.func.max(Vehicle.display_price),
                db.func.sum(case((Vehicle.condition == 'certified', 1), else_=0)),
            )
            .filter_by(status='available', is_coming_soon=False)
            .one()
        )
        if min_price_available is not None and min_price_available <= 15000:
            inventory_links.append({
                'label': 'Used Cars Under $15,000',
                'url': url_for('main.inventory_cheap_by_city', max_price=15000,
                               city=home_city, state=home_state),
            })
        if max_price_available is not None and max_price_available >= 30000:
            inventory_links.append({
                'label': 'Used Cars $30,000 and Up',
                'url': url_for('main.inventory_luxury_by_city', min_price=30000,
                               city=home_city, state=home_state),
            })
        if certified_count:
            inventory_links.append({
                'label': 'Certified Pre-Owned Vehicles',
                'url': url_for('main.inventory_certified_by_city', city=home_city, state=home_state),
            })
    model_inventory_links = [
        {
            'label': f"Used {landing['make']} {landing['model']}",
            'url': url_for('main.inventory_by_model', slug=landing['slug']),
        }
        for landing in _available_model_landings()
    ] if request.endpoint == 'main.inventory' and not has_filters else []

    links = {}
    if pagination.has_prev:
        links['prev'] = _pagination_url(pagination.prev_num)
    if pagination.has_next:
        links['next'] = _pagination_url(pagination.next_num)

    city = current_app.config['BUSINESS_CITY']
    state = current_app.config['BUSINESS_STATE']
    biz = current_app.config['BUSINESS_NAME']

    if landing_meta_title:
        meta_title = landing_meta_title
    elif make and title_status == 'rebuilt':
        meta_title = _search_title(f"Rebuilt Title {make} for Sale in {city}, {state}")
    elif make:
        meta_title = _search_title(f"Used {make} for Sale in {city}, {state}")
    elif title_status == 'rebuilt':
        meta_title = _search_title(f"Rebuilt Title Cars for Sale in {city}, {state}")
    elif body_style:
        meta_title = _search_title(f"Used {_plural_style(body_style)} for Sale in {city}, {state}")
    else:
        meta_title = f"Used Cars for Sale in {city}, {state} | {biz}"

    if landing_meta_description:
        meta_description = landing_meta_description
    else:
        listed = (
            f"{pagination.total} used vehicle{'s' if pagination.total != 1 else ''} for sale"
            if pagination.total else "Used cars, trucks, and SUVs"
        )
        meta_description = _snippet(
            f"{listed} at {_brand()} in {city}, {state}. "
            f"Compare photos, mileage, title status, and advertised out-the-door prices."
        )

    if landing_breadcrumb:
        breadcrumbs = landing_breadcrumb
    else:
        breadcrumbs = structured_data_breadcrumb([
            ("Home", current_app.config['SITE_URL']),
            ("Used Cars for Sale", url_for('main.inventory', _external=True))
        ])

    arbitrary_filters = has_filters and request.endpoint == 'main.inventory'
    alternate_sort = sort != 'newest'
    canonical_override = landing_canonical or current_app.config['SITE_URL'].rstrip('/') + url_for('main.inventory')
    if page > 1 and not arbitrary_filters and not alternate_sort:
        canonical_override = f'{canonical_override}?page={page}'

    robots_content = (
        'noindex, follow' if arbitrary_filters or alternate_sort or not pagination.total
        else 'index, follow'
    )

    list_name = landing_h1 or f"Used Vehicles at {biz}"
    list_url = canonical_override
    structured_item_list = structured_data_item_list(
        pagination.items, name=list_name, list_url=list_url,
    ) if pagination.items else None

    structured_faq = structured_data_faq(landing_faqs) if landing_faqs else None

    analytics_inventory = {
        'search': search or '',
        'make': make or '',
        'body_style': body_style or '',
        'title_status': title_status or '',
        'min_price': min_price,
        'max_price': max_price,
        'max_mileage': max_mileage,
        'sort': sort or 'newest',
        'total': pagination.total,
        'page': page,
        'has_filters': bool(has_filters),
    }

    closest_matches = []
    if parsed and not pagination.total:
        closest_matches = _closest_matches(
            parsed, make=make, model=model, body_style=body_style,
            min_price=min_price, max_price=max_price, max_mileage=max_mileage,
        )

    # Alerts store structured filters, so hand over what the search box understood.
    # Anything alerts cannot represent keeps the shopper's own words.
    alert_query = search or ''
    if parsed and not (
        parsed.terms or parsed.features or parsed.color or parsed.interior_color
        or parsed.drivetrain or parsed.fuel_type or parsed.transmission or parsed.low_mileage
        or parsed.year or parsed.year_min or parsed.year_max or parsed.doors or parsed.seats
        or parsed.condition or parsed.min_mileage is not None
    ):
        alert_query = parsed.model or ''
    understood = parsed or parse_search('')
    search_alert_form = InventorySearchAlertForm(
        make=make or understood.make or '',
        body_style=body_style or understood.body_style or '',
        title_status=title_status or understood.title_status or '',
        min_price=min_price if min_price is not None else understood.min_price,
        max_price=max_price if max_price is not None else understood.max_price,
        max_mileage=max_mileage if max_mileage is not None else understood.max_mileage,
        search_query=alert_query,
    ) if not condition else None
    return render_template(
        'inventory.html',
        pagination=pagination,
        makes=makes,
        body_styles=body_styles,
        title_status=title_status or '',
        current_sort=sort or 'newest',
        page_links=links,
        page_url=_pagination_url,
        format_price=format_price,
        format_mileage=format_mileage,
        structured_local=structured_data_local_business(),
        structured_website=structured_data_website(),
        structured_item_list=structured_item_list,
        structured_faq=structured_faq,
        breadcrumbs=breadcrumbs,
        meta_title=meta_title,
        meta_description=meta_description,
        landing_h1=landing_h1,
        landing_intro=landing_intro,
        landing_canonical=landing_canonical,
        canonical_override=canonical_override,
        robots_content=robots_content,
        page_type='inventory',
        analytics_inventory=analytics_inventory,
        landing_faqs=landing_faqs or [],
        inventory_links=inventory_links,
        model_inventory_links=model_inventory_links,
        landing_area=area if landing_h1 else None,
        buyer_guides=published_buyer_guides(),
        search_alert_form=search_alert_form,
        has_filters=bool(has_filters),
        search_chips=parsed.chips if parsed else [],
        closest_matches=closest_matches,
        facets=_inventory_facets(),
        recently_sold=(
            _recently_sold_vehicles()
            if request.endpoint == 'main.inventory' and page == 1 and not has_filters and sort == 'newest'
            else []
        ),
    )


class _EmptySiteSettings:
    """Shim used when SiteSetting/DB is unavailable (e.g. mid-500)."""

    @staticmethod
    def get(key, default=''):
        return default


def inject_globals():
    """Template globals for all pages, including app-level error handlers.

    Registered on the Flask app (not only the blueprint) so 404/500 templates
    that extend base.html still receive site_setting and business_* vars.
    Falls back to config-only values if the DB is unavailable (e.g. during 500).
    """
    def _setting(key, default=''):
        try:
            return SiteSetting.get(key, default)
        except Exception:
            return default

    try:
        gsc_raw = _setting('google_search_console', '') or ''
        gsc = sanitize_gsc_tag(gsc_raw)
        analytics_id = (
            _setting('google_analytics_id', '')
            or current_app.config.get('GOOGLE_ANALYTICS_ID', '')
        )
        google_tag_id = (
            _setting('google_tag_id', '')
            or current_app.config.get('GOOGLE_TAG_ID', '')
        )
        facebook_pixel_id = (
            _setting('facebook_pixel_id', '')
            or current_app.config.get('FACEBOOK_PIXEL_ID', '')
        )
        facebook_app_id = _setting('facebook_app_id', '') or current_app.config.get('FACEBOOK_APP_ID', '')
        twitter_handle = _setting('twitter_handle', '') or current_app.config.get('TWITTER_HANDLE', '')

        social = []
        for key, conf, network in [
            ('facebook_url', 'FACEBOOK_URL', 'facebook'),
            ('instagram_url', 'INSTAGRAM_URL', 'instagram'),
            ('youtube_url', 'YOUTUBE_URL', 'youtube'),
            ('google_business_url', 'GOOGLE_BUSINESS_URL', 'google'),
        ]:
            val = _setting(key, '') or current_app.config.get(conf, '')
            if val:
                social.append((network, val))

        try:
            canonical = _canonical_url() if getattr(request, 'endpoint', None) else current_app.config['SITE_URL']
        except Exception:
            canonical = current_app.config.get('SITE_URL', '')

        db_ok = True
        try:
            SiteSetting.get('site_title', current_app.config.get('BUSINESS_NAME', ''))
        except Exception:
            db_ok = False

        return {
            'business_name': current_app.config.get('BUSINESS_NAME', 'Marshall Auto, LLC'),
            'business_phone': current_app.config.get('BUSINESS_PHONE', ''),
            'business_email': current_app.config.get('BUSINESS_EMAIL', ''),
            'business_address': current_app.config.get('BUSINESS_ADDRESS', ''),
            'business_city': current_app.config.get('BUSINESS_CITY', ''),
            'business_state': current_app.config.get('BUSINESS_STATE', ''),
            'business_zip': current_app.config.get('BUSINESS_ZIP', ''),
            'business_hours': business_hours(),
            'open_status': dealership_open_status(),
            'business_latitude': _setting('business_latitude') or current_app.config.get('BUSINESS_LATITUDE', ''),
            'business_longitude': _setting('business_longitude') or current_app.config.get('BUSINESS_LONGITUDE', ''),
            'site_url': current_app.config.get('SITE_URL', ''),
            'site_title': _setting('site_title', current_app.config.get('BUSINESS_NAME', 'Marshall Auto, LLC')),
            'site_tagline': _setting('site_tagline', ''),
            'site_setting': SiteSetting if db_ok else _EmptySiteSettings,
            'google_tag_id': google_tag_id,
            'google_analytics_id': analytics_id,
            'google_search_console_tag': gsc,
            'facebook_pixel_id': facebook_pixel_id,
            'facebook_app_id': facebook_app_id,
            'twitter_handle': twitter_handle,
            'social_links': social,
            'now': dealership_now(),
            'canonical_url': canonical,
            'page_type': 'other',
            'analytics_vehicle': None,
            'analytics_inventory': None,
        }
    except Exception:
        # Last-resort minimal context so error templates can still render
        name = current_app.config.get('BUSINESS_NAME', 'Marshall Auto, LLC')
        return {
            'business_name': name,
            'business_phone': current_app.config.get('BUSINESS_PHONE', ''),
            'business_email': current_app.config.get('BUSINESS_EMAIL', ''),
            'business_address': current_app.config.get('BUSINESS_ADDRESS', ''),
            'business_city': current_app.config.get('BUSINESS_CITY', ''),
            'business_state': current_app.config.get('BUSINESS_STATE', ''),
            'business_zip': current_app.config.get('BUSINESS_ZIP', ''),
            'business_hours': business_hours(),
            'open_status': dealership_open_status(),
            'business_latitude': current_app.config.get('BUSINESS_LATITUDE', ''),
            'business_longitude': current_app.config.get('BUSINESS_LONGITUDE', ''),
            'site_url': current_app.config.get('SITE_URL', ''),
            'site_title': name,
            'site_tagline': '',
            'site_setting': _EmptySiteSettings,
            'google_tag_id': current_app.config.get('GOOGLE_TAG_ID', ''),
            'google_analytics_id': current_app.config.get('GOOGLE_ANALYTICS_ID', ''),
            'google_search_console_tag': '',
            'facebook_pixel_id': current_app.config.get('FACEBOOK_PIXEL_ID', ''),
            'facebook_app_id': current_app.config.get('FACEBOOK_APP_ID', ''),
            'twitter_handle': current_app.config.get('TWITTER_HANDLE', ''),
            'social_links': [],
            'now': dealership_now(),
            'canonical_url': current_app.config.get('SITE_URL', ''),
            'page_type': 'other',
            'analytics_vehicle': None,
            'analytics_inventory': None,
        }


@main.get('/api/google-reviews')
def google_reviews_live():
    from app.google_reviews import (
        LiveGoogleReviewsError, fetch_live_google_reviews, live_google_reviews_enabled,
    )

    @after_this_request
    def prevent_review_caching(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
        return response

    if not live_google_reviews_enabled():
        return jsonify(error='Live Google reviews are unavailable.'), 503
    if rate_limit_exceeded(f'google-reviews:{client_ip()}', limit=20, window_seconds=60):
        return jsonify(error='Too many review requests. Try again shortly.'), 429
    try:
        return jsonify(fetch_live_google_reviews())
    except LiveGoogleReviewsError as exc:
        current_app.logger.warning('Live Google reviews unavailable. %s', exc)
        return jsonify(error='Live Google reviews could not load.'), 502


@main.route('/')
@cached_public_response(ttl=60)
def index():
    featured = (
        _vehicle_list_query()
        .order_by(Vehicle.created_at.desc())
        .limit(6)
        .all()
    )
    makes = _available_makes()
    models = [
        m[0] for m in db.session.query(Vehicle.model)
        .filter_by(status='available', is_coming_soon=False)
        .distinct()
        .order_by(Vehicle.model)
        .all()
    ]

    structured_local = structured_data_local_business()
    structured_website = structured_data_website()
    breadcrumbs = structured_data_breadcrumb([
        (SiteSetting.get('site_title', current_app.config['BUSINESS_NAME']), current_app.config['SITE_URL'])
    ])
    facets = _inventory_facets()
    budget_count = _vehicle_list_query().filter(Vehicle.display_price <= 15000).count()
    budget_answer = (
        f"Yes. {budget_count} of our current listings "
        f"{'is' if budget_count == 1 else 'are'} advertised at $15,000 or less. "
        "Stock changes as vehicles sell, so check the inventory page or call us for what is here today."
        if budget_count else
        "It depends on what is in stock. Nothing is listed at $15,000 or less right now, "
        "but inventory changes, so check back or call us with your budget."
    )
    home_faqs = [
        ("Do you offer financing for used cars?",
         f"Yes. {current_app.config['BUSINESS_NAME']} accepts secure online applications for vehicles in its inventory through Lendmark Financial Services. The lender determines eligibility, approval, and loan terms; approval is not guaranteed."),
        ("Does every vehicle come with a CarFax report?",
         "CarFax history reports are available on qualifying vehicles. Contact us for details on a specific car."),
        ("Can I trade in my current vehicle?",
         "Yes, we accept trade-ins. Tell us about your vehicle and we can apply its value toward your purchase."),
        ("What are rebuilt title cars?",
         "A rebuilt title means the vehicle was previously branded salvage and was later repaired and retitled. The brand stays on the title. Review the title and repair records, get an independent inspection, and ask your insurer and lender about coverage and eligibility before you buy."),
        (f"Where is {_brand()} located?",
         f"We are located at {current_app.config['BUSINESS_ADDRESS']} in {current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']} {current_app.config['BUSINESS_ZIP']}."),
        ("Do you sell cars under $15,000?", budget_answer),
    ]
    structured_faq = structured_data_faq(home_faqs)

    from app.google_reviews import google_reviews_summary

    google_reviews = google_reviews_summary(limit=6)
    approved_reviews = google_reviews['reviews']
    aggregate = aggregate_rating_data()

    structured_item_list = structured_data_item_list(
        featured,
        name=f"Featured Vehicles at {current_app.config['BUSINESS_NAME']}",
        list_url=current_app.config['SITE_URL'],
    ) if featured else None

    areas = current_app.config.get('SERVICE_AREAS', [])[:9]

    return render_template(
        'index.html',
        buyer_guides=published_buyer_guides(),
        featured=featured,
        makes=makes,
        models=models,
        approved_reviews=approved_reviews,
        aggregate=aggregate,
        google_reviews=google_reviews,
        structured_local=structured_local,
        structured_website=structured_website,
        structured_faq=structured_faq,
        structured_item_list=structured_item_list,
        breadcrumbs=breadcrumbs,
        meta_title=SiteSetting.get('site_title'),
        meta_description=SiteSetting.get('meta_description'),
        page_type='home',
        areas=areas,
        facets=facets,
        home_faqs=home_faqs,
        coming_soon=_coming_soon_query().limit(3).all(),
    )


@main.route('/inventory/models/<slug>')
def inventory_by_model(slug):
    """Inventory-backed search landing for a make/model currently in stock."""
    landing = next(
        (item for item in _available_model_landings() if item['slug'] == slug),
        None,
    )
    if not landing:
        abort(404)

    make = landing['make']
    model = landing['model']
    city = current_app.config['BUSINESS_CITY']
    state = current_app.config['BUSINESS_STATE']
    vehicle_label = f'{make} {model}'
    h1 = f"Used {vehicle_label} for Sale"
    if landing['count'] == 1:
        inventory_summary = (
            f"Our current {vehicle_label} listing is a {landing['min_year']} model "
            f"priced at {format_price(landing['min_price'])} with "
            f"{format_mileage(landing['min_mileage'])}."
        )
    else:
        year_range = (
            str(landing['min_year']) if landing['min_year'] == landing['max_year']
            else f"{landing['min_year']}–{landing['max_year']}"
        )
        price_range = (
            format_price(landing['min_price']) if landing['min_price'] == landing['max_price']
            else f"{format_price(landing['min_price'])}–{format_price(landing['max_price'])}"
        )
        mileage_range = (
            format_mileage(landing['min_mileage'])
            if landing['min_mileage'] == landing['max_mileage']
            else f"{format_mileage(landing['min_mileage'])}–{format_mileage(landing['max_mileage'])}"
        )
        inventory_summary = (
            f"Our current {vehicle_label} inventory includes {landing['count']} vehicles "
            f"from {year_range}, priced {price_range}, with mileage from {mileage_range}."
        )
    intro = (
        f"{inventory_summary} Browse current listings at {current_app.config['BUSINESS_NAME']} "
        f"in {city}, {state}. Inventory changes as vehicles are sold and added; contact us "
        f"to confirm availability or arrange a test drive."
    )
    meta_title = _search_title(f"Used {vehicle_label} for Sale in {city}, {state}")
    meta_description = _snippet(
        f"Browse {landing['count']} used {vehicle_label} "
        f"{'for sale' if landing['count'] == 1 else 'listings'} at "
        f"{current_app.config['BUSINESS_NAME']} in {city}, {state}. "
        f"See current prices, mileage, photos, and vehicle details."
    )
    canonical = url_for('main.inventory_by_model', slug=slug, _external=True)
    breadcrumb = structured_data_breadcrumb([
        ('Home', current_app.config['SITE_URL']),
        ('Inventory', url_for('main.inventory', _external=True)),
        (f'Used {vehicle_label}', canonical),
    ])
    return _render_inventory(
        page=max(request.args.get('page', 1, type=int) or 1, 1),
        make=make,
        model=model,
        sort=request.args.get('sort', 'newest'),
        landing_h1=h1,
        landing_intro=intro,
        landing_meta_title=meta_title,
        landing_meta_description=meta_description,
        landing_breadcrumb=breadcrumb,
        landing_canonical=canonical,
    )


@main.route('/coming-soon')
def coming_soon():
    vehicles = _coming_soon_query().all()
    breadcrumbs = structured_data_breadcrumb([
        ("Home", current_app.config['SITE_URL']),
        ("Coming Soon", url_for('main.coming_soon', _external=True)),
    ])
    return render_template(
        'coming_soon.html',
        vehicles=vehicles,
        breadcrumbs=breadcrumbs,
        meta_title=f"Coming Soon: Used Cars Arriving in {current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']} | {current_app.config['BUSINESS_NAME']}",
        meta_description=(
            f"Get an early look at vehicles coming soon to {current_app.config['BUSINESS_NAME']} "
            f"in {current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']}. "
            "Contact us to be among the first to know when they are ready."
        ),
        page_type='coming_soon',
    )


@main.route('/inventory')
@cached_public_response(ttl=45)
def inventory():
    page = request.args.get('page', 1, type=int)
    make = request.args.get('make', '').strip()
    model = request.args.get('model', '').strip()
    body_style = request.args.get('body_style', '').strip()
    min_price = request.args.get('min_price', type=int)
    max_price = request.args.get('max_price', type=int)
    max_mileage = request.args.get('max_mileage', type=int)
    search = request.args.get('q', '').strip()
    title_status = request.args.get('title_status', '').strip()
    condition = request.args.get('condition', '').strip()
    sort = request.args.get('sort', 'newest').strip() or 'newest'

    return _render_inventory(
        page=page, make=make or None, model=model or None, body_style=body_style or None,
        title_status=title_status or None, min_price=min_price, max_price=max_price,
        max_mileage=max_mileage, search=search or None, sort=sort,
        condition=condition or None,
    )


def _miles_from_dealership(city):
    """Approximate straight-line miles from a service-area city, or None."""
    from app.utils import straight_line_miles
    coordinates = current_app.config.get('SERVICE_AREA_COORDINATES', {}).get(city)
    if not coordinates or city == current_app.config['BUSINESS_CITY']:
        return None
    miles = straight_line_miles(
        coordinates,
        (current_app.config.get('BUSINESS_LATITUDE'), current_app.config.get('BUSINESS_LONGITUDE')),
    )
    return round(miles) if miles is not None else None


def _place_phrase(city_name, state_name):
    """'in' only for the city we are actually in; every other area is 'near'."""
    preposition = 'in' if city_name == current_app.config['BUSINESS_CITY'] else 'near'
    return f'{preposition} {city_name}, {state_name}'


def _lot_sentence(city_name):
    """Where the cars really are, with an approximate distance when known."""
    cfg = current_app.config
    lot = f"{cfg['BUSINESS_ADDRESS']} in {cfg['BUSINESS_CITY']}, {cfg['BUSINESS_STATE']}"
    if city_name == cfg['BUSINESS_CITY']:
        return f"Our lot is at {lot}."
    miles = _miles_from_dealership(city_name)
    if miles is None:
        return f"Our only lot is at {lot}, not in {city_name}."
    return (
        f"Our only lot is at {lot}, roughly {miles} miles from {city_name} in a straight line "
        f"(the drive is longer)."
    )


def _home_landing_url(endpoint, **values):
    """Sanford version of a landing page, the one search engines should index.

    The same few vehicles repeated for every make, style, and city would be
    doorway pages, so other cities stay usable but defer to the home city.
    """
    return url_for(
        endpoint,
        city=current_app.config['BUSINESS_CITY'].lower().replace(' ', '-'),
        state=current_app.config['BUSINESS_STATE'].lower(),
        _external=True, **values,
    )


def _city_landing_faqs(city_name, state_name):
    biz = _brand()
    phone = current_app.config['BUSINESS_PHONE']
    where = _place_phrase(city_name, state_name)
    return [
        (f"Where can I see {biz}'s cars {where}?",
         f"{_lot_sentence(city_name)} Call {phone} to confirm a vehicle is available before you travel."),
        ("Can I apply for financing before I visit?",
         "Yes. You can apply online for an available vehicle through Lendmark Financial Services. "
         "The lender determines eligibility, approval, and terms; approval is not guaranteed."),
        ("Can a vehicle be delivered?",
         f"Pickup is at our {current_app.config['BUSINESS_CITY']} lot. "
         f"Call {phone} to ask whether delivery is possible and what it costs."),
    ]


@main.route('/inventory/used-cars-for-sale-in-<city>-<state>')
def inventory_by_city(city, state):
    """Local SEO landing page: used cars in or near a service-area city."""
    slug = f"{city.lower()}-{state.lower()}"
    area = _service_area_map().get(slug)
    if not area:
        return redirect(url_for('main.inventory'))

    page = request.args.get('page', 1, type=int)
    sort = request.args.get('sort', 'newest')
    city_name, state_name = area
    where = _place_phrase(city_name, state_name)
    canonical = url_for('main.inventory_by_city', city=city.lower(), state=state.lower(), _external=True)
    miles = _miles_from_dealership(city_name)
    distance = f", about {miles} miles away in a straight line" if miles else ''
    intro = (
        f"These are the vehicles on our lot right now. {_lot_sentence(city_name)} "
        f"Every listing shows its photos, mileage, title status, and advertised out-the-door price. "
        f"Financing applications go through Lendmark Financial Services, which decides eligibility and terms."
    )
    meta_description = _snippet(
        f"Used cars for sale {where}. Our lot is in {current_app.config['BUSINESS_CITY']}, "
        f"{current_app.config['BUSINESS_STATE']}{distance}. See photos, mileage, title status, and prices."
        if miles else
        f"Used cars, trucks, and SUVs for sale {where} at {_brand()}. "
        f"See photos, mileage, title status, and out-the-door prices."
    )
    breadcrumb = structured_data_breadcrumb([
        ("Home", current_app.config['SITE_URL']),
        ("Used Cars for Sale", url_for('main.inventory', _external=True)),
        (f"Used Cars {where}", canonical)
    ])
    return _render_inventory(
        page=page, sort=sort,
        landing_h1=f"Used Cars, Trucks & SUVs for Sale {where}", landing_intro=intro,
        landing_meta_title=_search_title(f"Used Cars for Sale {where}"),
        landing_meta_description=meta_description,
        landing_breadcrumb=breadcrumb, landing_canonical=canonical,
        landing_faqs=_city_landing_faqs(city_name, state_name),
    )


BODY_STYLE_SLUG_MAP = {
    'suvs': 'SUV', 'suv': 'SUV',
    'trucks': 'Truck', 'truck': 'Truck',
    'sedans': 'Sedan', 'sedan': 'Sedan',
    'coupes': 'Coupe', 'coupe': 'Coupe',
    'vans': 'Van', 'van': 'Van',
    'hatchbacks': 'Hatchback', 'hatchback': 'Hatchback',
    'wagons': 'Wagon', 'wagon': 'Wagon',
    'convertibles': 'Convertible', 'convertible': 'Convertible',
}

BODY_STYLE_PLURAL_SLUG = {
    'SUV': 'suvs', 'Truck': 'trucks', 'Sedan': 'sedans', 'Coupe': 'coupes',
    'Van': 'vans', 'Hatchback': 'hatchbacks', 'Wagon': 'wagons', 'Convertible': 'convertibles',
}


def _plural_style(style):
    return style if style.endswith('s') else f'{style}s'


def _inventory_landing_links(makes, body_styles, has_rebuilt):
    """Make, style, and title landing pages for the home city only (see _home_landing_url)."""
    categories = [
        (make, make.lower().replace(' ', '-')) for make in makes
        if make.lower().replace(' ', '-') not in BODY_STYLE_SLUG_MAP and make.lower() != 'cars'
    ]
    categories.extend(
        (_plural_style(style), BODY_STYLE_PLURAL_SLUG[style])
        for style in body_styles if style in BODY_STYLE_PLURAL_SLUG
    )
    links = [
        {
            'label': f'Used {label}',
            'url': _home_landing_url('main.inventory_by_make_or_body_city', slug=slug),
        }
        for label, slug in categories
    ]
    if has_rebuilt:
        links.append({
            'label': 'Rebuilt Title Vehicles',
            'url': _home_landing_url('main.inventory_rebuilt_by_city'),
        })
    return links


@main.route('/inventory/used-<slug>-for-sale-in-<city>-<state>')
def inventory_by_make_or_body_city(slug, city, state):
    """Local SEO landing: used [make] OR used [body style] in a city.

    Body-style slugs (suvs, trucks, ...) take precedence over make names so the
    shared URL pattern does not collide.
    """
    if slug.lower() == 'cars':
        return inventory_by_city(city, state)
    area_slug = f"{city.lower()}-{state.lower()}"
    area = _service_area_map().get(area_slug)
    page = request.args.get('page', 1, type=int)
    sort = request.args.get('sort', 'newest')

    # --- Body style branch ---
    body_style = BODY_STYLE_SLUG_MAP.get(slug.lower())
    if body_style:
        if not area:
            return redirect(url_for('main.inventory', body_style=body_style))
        available = _available_body_styles()
        if body_style not in available:
            match = next((b for b in available if b and b.lower() == body_style.lower()), None)
            if not match:
                return redirect(url_for('main.inventory_by_city', city=city, state=state))
            body_style = match
        city_name, state_name = area
        where = _place_phrase(city_name, state_name)
        plural_slug = BODY_STYLE_PLURAL_SLUG.get(body_style, slug.lower())
        display_plural = _plural_style(body_style)
        lower_plural = 'SUVs' if body_style == 'SUV' else display_plural.lower()
        canonical = _home_landing_url('main.inventory_by_make_or_body_city', slug=plural_slug)
        heading = f"Used {display_plural} for Sale {where}"
        intro = (
            f"The used {lower_plural} we have in stock today. {_lot_sentence(city_name)} "
            f"Financing applications go through Lendmark Financial Services, which decides eligibility and terms."
        )
        return _render_inventory(
            page=page, body_style=body_style, sort=sort,
            landing_h1=heading, landing_intro=intro,
            landing_meta_title=_search_title(heading),
            landing_meta_description=_snippet(
                f"Used {lower_plural} for sale {where} at {_brand()}. "
                f"See current photos, mileage, title status, and out-the-door prices."
            ),
            landing_breadcrumb=structured_data_breadcrumb([
                ("Home", current_app.config['SITE_URL']),
                ("Used Cars for Sale", url_for('main.inventory', _external=True)),
                (f"Used {display_plural}", canonical),
            ]),
            landing_canonical=canonical,
            landing_faqs=[
                (f"What used {lower_plural} do you have {where}?",
                 f"The listings above are every one we have for sale right now. Call "
                 f"{current_app.config['BUSINESS_PHONE']} to confirm availability."),
            ],
        )

    # --- Make branch ---
    make_name = next(
        (make for make in _available_makes() if make.lower().replace(' ', '-') == slug.lower()),
        slug.replace('-', ' ').title(),
    )
    if not area:
        return redirect(url_for('main.inventory', make=make_name))

    city_name, state_name = area
    where = _place_phrase(city_name, state_name)
    canonical = _home_landing_url('main.inventory_by_make_or_body_city', slug=slug.lower())
    heading = f"Used {make_name} for Sale {where}"
    return _render_inventory(
        page=page, make=make_name, sort=sort,
        landing_h1=heading,
        landing_intro=(
            f"The used {make_name} vehicles we have in stock today. {_lot_sentence(city_name)} "
            f"Financing applications go through Lendmark Financial Services, which decides eligibility and terms."
        ),
        landing_meta_title=_search_title(heading),
        landing_meta_description=_snippet(
            f"Used {make_name} vehicles for sale {where} at {_brand()}. "
            f"See current photos, mileage, title status, and out-the-door prices."
        ),
        landing_breadcrumb=structured_data_breadcrumb([
            ("Home", current_app.config['SITE_URL']),
            ("Used Cars for Sale", url_for('main.inventory', _external=True)),
            (f"Used {make_name}", canonical),
        ]),
        landing_canonical=canonical,
        landing_faqs=[
            (f"Do you have a used {make_name} in stock?",
             f"Any {make_name} we have for sale is listed above. Call "
             f"{current_app.config['BUSINESS_PHONE']} to confirm availability."),
            (f"Can I finance a used {make_name}?",
             "You can apply online for an available vehicle. Lendmark Financial Services determines vehicle eligibility, approval, and loan terms; approval is not guaranteed."),
        ],
    )


@main.route('/inventory/rebuilt-title-cars-for-sale-in-<city>-<state>')
def inventory_rebuilt_by_city(city, state):
    """Local SEO landing page: rebuilt title cars in a specific city."""
    slug = f"{city.lower()}-{state.lower()}"
    area = _service_area_map().get(slug)
    if not area:
        return redirect(url_for('main.inventory', title_status='rebuilt'))

    page = request.args.get('page', 1, type=int)
    sort = request.args.get('sort', 'newest')
    city_name, state_name = area
    where = _place_phrase(city_name, state_name)
    canonical = _home_landing_url('main.inventory_rebuilt_by_city')
    heading = f"Rebuilt Title Cars for Sale {where}"
    return _render_inventory(
        page=page, title_status='rebuilt', sort=sort,
        landing_h1=heading,
        landing_intro=(
            f"Rebuilt-title vehicles were previously branded salvage, then repaired and retitled. "
            f"Ask us for the title and any repair records on the one you like, and have it inspected "
            f"independently before you buy. {_lot_sentence(city_name)}"
        ),
        landing_meta_title=_search_title(heading),
        landing_meta_description=_snippet(
            f"Rebuilt-title cars for sale {where} at {_brand()}. "
            f"See photos, mileage, and prices, and what to check before buying one."
        ),
        landing_breadcrumb=structured_data_breadcrumb([
            ("Home", current_app.config['SITE_URL']),
            ("Used Cars for Sale", url_for('main.inventory', _external=True)),
            ("Rebuilt Title Cars", canonical),
        ]),
        landing_canonical=canonical,
        landing_faqs=[
            ("Can a rebuilt-title car be driven on the road?",
             "A vehicle that has been retitled can be registered and insured like any other, subject to "
             "state requirements. A rebuilt brand is not a certification of safety or condition, so "
             "arrange an independent inspection."),
            ("What should I ask before buying a rebuilt-title car?",
             "Ask what was damaged, what was repaired, and what records exist. Then ask your insurer and "
             "lender whether they cover or finance rebuilt titles, because not all do."),
        ],
    )


@main.route('/inventory/cheap-used-cars-under-<int:max_price>-in-<city>-<state>')
def inventory_cheap_by_city(max_price, city, state):
    """Budget-friendly vehicle landing page for price-conscious shoppers."""
    area_slug = f"{city.lower()}-{state.lower()}"
    area = _service_area_map().get(area_slug)
    if not area:
        return redirect(url_for('main.inventory', max_price=max_price))
    
    city_name, state_name = area
    page = request.args.get('page', 1, type=int)
    sort = request.args.get('sort', 'newest')
    
    where = _place_phrase(city_name, state_name)
    canonical = _home_landing_url('main.inventory_cheap_by_city', max_price=max_price)
    heading = f"Used Cars Under ${max_price:,} for Sale {where}"
    return _render_inventory(
        page=page, max_price=max_price, sort=sort,
        landing_h1=heading,
        landing_intro=(
            f"Every vehicle we have advertised at ${max_price:,} or less. {_lot_sentence(city_name)} "
            f"Financing applications go through Lendmark Financial Services, which decides eligibility and terms."
        ),
        landing_meta_title=_search_title(f"Used Cars Under ${max_price:,} {where}"),
        landing_meta_description=_snippet(
            f"Used cars under ${max_price:,} for sale {where} at {_brand()}. "
            f"See current photos, mileage, title status, and out-the-door prices."
        ),
        landing_breadcrumb=structured_data_breadcrumb([
            ("Home", current_app.config['SITE_URL']),
            ("Used Cars for Sale", url_for('main.inventory', _external=True)),
            (f"Used Cars Under ${max_price:,}", canonical),
        ]),
        landing_canonical=canonical,
        landing_faqs=[
            ("Can I get financing for a lower-priced car?",
             "You can apply through Lendmark Financial Services for an available vehicle. "
             "Eligibility, approval, and loan terms are determined by the lender."),
            ("What should I look for in a budget car?",
             "Consider mileage, maintenance history, and mechanical condition. Ask about available "
             "vehicle history reports and arrange an independent inspection before buying."),
        ],
    )


@main.route('/inventory/luxury-used-cars-<int:min_price>-plus-in-<city>-<state>')
def inventory_luxury_by_city(min_price, city, state):
    """Premium/luxury vehicle landing page."""
    area_slug = f"{city.lower()}-{state.lower()}"
    area = _service_area_map().get(area_slug)
    if not area:
        return redirect(url_for('main.inventory', min_price=min_price))
    
    city_name, state_name = area
    page = request.args.get('page', 1, type=int)
    sort = request.args.get('sort', 'newest')
    
    where = _place_phrase(city_name, state_name)
    canonical = _home_landing_url('main.inventory_luxury_by_city', min_price=min_price)
    heading = f"Used Cars ${min_price:,} and Up for Sale {where}"
    return _render_inventory(
        page=page, min_price=min_price, sort=sort,
        landing_h1=heading,
        landing_intro=(
            f"Every vehicle we have advertised at ${min_price:,} and above. Check each listing for its "
            f"features, mileage, and available history. {_lot_sentence(city_name)}"
        ),
        landing_meta_title=_search_title(f"Used Cars ${min_price:,} and Up {where}"),
        landing_meta_description=_snippet(
            f"Used vehicles priced ${min_price:,} and up {where} at {_brand()}. "
            f"See current prices, mileage, photos, and details."
        ),
        landing_breadcrumb=structured_data_breadcrumb([
            ("Home", current_app.config['SITE_URL']),
            ("Used Cars for Sale", url_for('main.inventory', _external=True)),
            (f"Used Cars ${min_price:,} and Up", canonical),
        ]),
        landing_canonical=canonical,
        landing_faqs=[
            ("Can I apply for financing?",
             "You can apply for an available vehicle through Lendmark Financial Services. Eligibility, approval, and terms are determined by the lender."),
        ],
    )


@main.route('/inventory/certified-pre-owned-in-<city>-<state>')
def inventory_certified_by_city(city, state):
    """Certified Pre-Owned vehicle landing page."""
    area_slug = f"{city.lower()}-{state.lower()}"
    area = _service_area_map().get(area_slug)
    if not area:
        return redirect(url_for('main.inventory', condition='certified'))
    
    city_name, state_name = area
    page = request.args.get('page', 1, type=int)
    sort = request.args.get('sort', 'newest')
    
    where = _place_phrase(city_name, state_name)
    canonical = _home_landing_url('main.inventory_certified_by_city')
    heading = f"Certified Pre-Owned Vehicles for Sale {where}"
    return _render_inventory(
        page=page, condition='certified', sort=sort,
        landing_h1=heading,
        landing_intro=(
            f"Vehicles we list as certified pre-owned. Ask about the certification, inspection records, "
            f"and any warranty for the specific vehicle. {_lot_sentence(city_name)}"
        ),
        landing_meta_title=_search_title(f"Certified Pre-Owned Cars {where}"),
        landing_meta_description=_snippet(
            f"Certified pre-owned listings {where} at {_brand()}. "
            f"See current prices, mileage, photos, and vehicle details."
        ),
        landing_breadcrumb=structured_data_breadcrumb([
            ("Home", current_app.config['SITE_URL']),
            ("Used Cars for Sale", url_for('main.inventory', _external=True)),
            ("Certified Pre-Owned", canonical),
        ]),
        landing_canonical=canonical,
        landing_faqs=[
            ("What does 'certified pre-owned' mean?",
             "Certification requirements vary by program. Ask who certified the vehicle and request the applicable inspection and warranty details."),
            ("Is CPO financing different?",
             "The lender determines whether a specific vehicle is eligible, along with approval and loan terms."),
        ],
    )


@main.route('/service-area')
def service_area():
    """Service area hub page for local SEO."""
    areas = current_app.config.get('SERVICE_AREAS', [])
    makes = _available_makes()
    body_styles = _available_body_styles()
    has_rebuilt = _vehicle_list_query().filter_by(title_status='rebuilt').first() is not None
    area_inventory_links = {
        current_app.config['BUSINESS_CITY']: _inventory_landing_links(makes, body_styles, has_rebuilt),
    }
    breadcrumbs = structured_data_breadcrumb([
        ("Home", current_app.config['SITE_URL']),
        ("Service Area", url_for('main.service_area', _external=True))
    ])
    faqs = [
        (f"Does {_brand()} deliver vehicles?",
         f"Pickup is at our lot in {current_app.config['BUSINESS_CITY']}. Call {current_app.config['BUSINESS_PHONE']} to ask whether delivery is possible and what it costs."),
        ("Do you offer financing for out-of-town buyers?",
         "You can apply online for an available vehicle through Lendmark Financial Services. The lender determines eligibility, approval, and terms; approval is not guaranteed."),
        ("Can I see a car before I make the drive?",
         f"Every listing has photos, mileage, and title status. Call {current_app.config['BUSINESS_PHONE']} with your questions and to confirm the vehicle is still available."),
    ]
    return render_template(
        'service_area.html',
        areas=areas,
        buyer_guides=published_buyer_guides(),
        area_inventory_links=area_inventory_links,
        area_distances={city: _miles_from_dealership(city) for city, _ in areas},
        service_faqs=faqs,
        breadcrumbs=breadcrumbs,
        structured_local=structured_data_local_business(),
        structured_website=structured_data_website(),
        structured_faq=structured_data_faq(faqs),
        meta_title=f"Used Cars Serving Central NC | {current_app.config['BUSINESS_NAME']}",
        meta_description=_snippet(
            f"{_brand()} is in {current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']}. "
            "See distances and directions from Raleigh, Durham, Cary, Fayetteville, Pinehurst, and nearby towns."
        ),
        page_type='service_area',
    )


@main.route('/vin/<vin>')
def vehicle_vin_record(vin):
    normalized_vin = normalize_vin(vin)
    if not is_valid_vin(normalized_vin):
        abort(404)
    if vin != normalized_vin:
        return redirect(url_for('main.vehicle_vin_record', vin=normalized_vin), code=301)

    vehicle = (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter_by(vin=normalized_vin)
        .first_or_404()
    )
    if vehicle.is_coming_soon and vehicle.status == 'available':
        abort(404)

    related = (
        _vehicle_list_query()
        .filter(
            Vehicle.id != vehicle.id,
            or_(Vehicle.make == vehicle.make, Vehicle.body_style == vehicle.body_style),
        )
        .order_by(Vehicle.created_at.desc())
        .limit(4)
        .all()
    )
    structured_vehicle = structured_data_vehicle(vehicle)
    canonical = _canonical_url()
    listing_status = (
        'currently available' if vehicle.status == 'available'
        else 'sold' if vehicle.status == 'sold'
        else 'no longer available'
    )
    meta_title = f"VIN {normalized_vin} Lookup: {vehicle.title} | {current_app.config['BUSINESS_NAME']}"
    meta_description = _snippet(
        f"VIN {normalized_vin}: {vehicle.title}, {listing_status} at {_brand()}. "
        f"See its specifications and similar {vehicle.make} vehicles."
    )

    return render_template(
        'vin_record.html',
        vehicle=vehicle,
        related=related,
        meta_title=meta_title,
        meta_description=meta_description,
        robots_content='index, follow',
        og_image_absolute=vehicle.primary_image_url(absolute=True),
        structured_vehicle=structured_vehicle,
        breadcrumbs=structured_data_breadcrumb([
            ('Home', current_app.config['SITE_URL']),
            (f'VIN {normalized_vin}', canonical),
        ]),
        structured_page={
            '@context': 'https://schema.org',
            '@type': 'ItemPage',
            '@id': canonical + '#webpage',
            'url': canonical,
            'name': meta_title,
            'datePublished': vehicle.created_at.isoformat() + 'Z',
            'dateModified': (vehicle.updated_at or vehicle.created_at).isoformat() + 'Z',
            'mainEntity': {'@id': structured_vehicle['@id']},
        },
        page_type='vin_record',
    )


def _shopper_submission(form, vehicle, creator):
    if form.honeypot.data:
        return True
    if rate_limit_exceeded(f"shopper:{client_ip()}", 8, 600):
        flash('Too many requests. Please call the dealership or try again shortly.', 'warning')
        return False
    spam = check_lead_spam_for_request(
        current_app.config,
        name=form.name.data,
        email=form.email.data,
        phone=form.phone.data,
        message=request.form.get('notes', ''),
    )
    if spam.is_spam:
        flash('We could not accept that request. Please call the dealership.', 'warning')
        return False
    try:
        creator()
    except Exception as exc:
        from app.shopper import ShopperRequestError
        db.session.rollback()
        if isinstance(exc, ShopperRequestError):
            flash(str(exc), 'warning')
            return False
        current_app.logger.exception('Shopper request failed')
        flash('We could not save that request. Please call the dealership.', 'danger')
        return False
    flash('Request received. It is not confirmed until our team contacts you.', 'success')
    return True


@main.route('/inventory/<slug>/test-drive', methods=['POST'])
def request_test_drive(slug):
    vehicle = Vehicle.query.filter_by(slug=slug, status='available').first_or_404()
    form = TestDriveRequestForm()
    from app.shopper import appointment_slots, create_test_drive_request
    slots = {slot.strftime('%Y-%m-%dT%H:%M'): slot for slot in appointment_slots()}
    form.appointment_at.choices = list(slots)
    if form.validate_on_submit():
        _shopper_submission(
            form, vehicle,
            lambda: create_test_drive_request(
                vehicle, name=form.name.data, email=form.email.data, phone=form.phone.data,
                appointment_at=slots[form.appointment_at.data], notes=form.notes.data or '',
            ),
        )
    else:
        flash('Check the test-drive form and try again.', 'warning')
    return redirect(url_for('main.vehicle_detail', slug=slug) + '#shopper-tools')


@main.route('/inventory/<slug>/hold', methods=['POST'])
def request_hold(slug):
    Vehicle.query.filter_by(slug=slug, status='available').first_or_404()
    flash(
        'A hold cannot be requested online. Come to the dealership in person and pay the deposit '
        'in cash or by cashier\'s check with the original receipt from the issuing bank branch.',
        'warning',
    )
    return redirect(url_for('main.vehicle_detail', slug=slug) + '#shopper-tools')


@main.route('/inventory/<slug>/alert', methods=['POST'])
def request_alert(slug):
    vehicle = Vehicle.query.filter_by(slug=slug).first_or_404()
    form = InventoryAlertForm()
    form.alert_type.choices = [
        ('vehicle', f'Price drop on this {vehicle.title}'),
        ('make', f'New {vehicle.make} arrivals') if vehicle.make else None,
        ('body_style', f'New {vehicle.body_style} arrivals') if vehicle.body_style else None,
    ]
    form.alert_type.choices = [choice for choice in form.alert_type.choices if choice]
    if form.validate_on_submit():
        from app.shopper import create_inventory_alert
        _shopper_submission(
            form, vehicle,
            lambda: create_inventory_alert(
                vehicle, name=form.name.data, email=form.email.data, phone=form.phone.data,
                alert_type=form.alert_type.data, max_price=form.max_price.data,
            ),
        )
    else:
        flash('Check the alert form and try again.', 'warning')
    return redirect(url_for('main.vehicle_detail', slug=slug) + '#shopper-tools')


@main.route('/inventory/alerts/search', methods=['POST'])
def request_search_alert():
    """Save a filter-based inventory alert from the inventory page."""
    form = InventorySearchAlertForm()
    next_url = request.form.get('next') or url_for('main.inventory')
    if form.validate_on_submit():
        from app.shopper import ShopperRequestError, create_inventory_alert
        try:
            create_inventory_alert(
                None,
                name=form.name.data,
                email=form.email.data,
                phone=form.phone.data,
                alert_type='search',
                make=form.make.data,
                body_style=form.body_style.data,
                title_status=form.title_status.data,
                min_price=form.min_price.data,
                max_price=form.max_price.data,
                max_mileage=form.max_mileage.data,
                search_query=form.search_query.data,
            )
            flash(
                'Got it — we will email you when a matching vehicle is listed. '
                'This is an availability notice, not a financing offer.',
                'success',
            )
        except ShopperRequestError as exc:
            flash(str(exc), 'warning')
    else:
        flash('Check the notify-me form and try again.', 'warning')
    # Stay on a safe internal path
    if not next_url.startswith('/') or next_url.startswith('//'):
        next_url = url_for('main.inventory')
    return redirect(next_url + '#inventory-search-alert')


@main.route('/qr/<slug>')
def vehicle_qr_scan(slug):
    """Log a lot QR scan, then send the shopper to the vehicle's public details."""
    vehicle = Vehicle.query.filter_by(slug=slug).first_or_404()

    from app.analytics import hash_ip, parse_user_agent

    if parse_user_agent(request.user_agent.string)['device_type'] != 'bot':
        db.session.add(AnalyticsEvent(
            visitor_id=hash_ip(),
            session_id=uuid4().hex,
            event_name='qr_scan',
            event_category='interest',
            label='Lot QR scan',
            path=f'/qr/{vehicle.slug}',
            page_type='vehicle_detail',
            vehicle_id=vehicle.id,
        ))
        db.session.commit()

    if vehicle.is_coming_soon and vehicle.status == 'available':
        destination = f"{url_for('main.coming_soon')}#vehicle-{vehicle.slug}"
    else:
        destination = url_for('main.vehicle_detail', slug=vehicle.slug)
    return redirect(destination)


@main.route('/inventory/<slug>')
def vehicle_detail(slug):
    vehicle = (
        Vehicle.query
        .options(
            selectinload(Vehicle.images),
            selectinload(Vehicle.service_records),
            selectinload(Vehicle.carfax_reports),
            selectinload(Vehicle.reviews),
        )
        .filter_by(slug=slug)
        .first_or_404()
    )
    if vehicle.is_coming_soon and vehicle.status == 'available':
        abort(404)
    robots = 'index, follow'
    if vehicle.status != 'available':
        flash('This vehicle is no longer available.', 'info')

    from app.shopper import appointment_slots, similar_vehicles, vehicle_interest_message

    related = similar_vehicles(vehicle)
    slots = appointment_slots()
    interest_message = vehicle_interest_message(vehicle)
    from app.google_reviews import google_reviews_summary

    google_reviews = google_reviews_summary(limit=3)
    dealership_reviews = google_reviews['reviews']
    review_aggregate = aggregate_rating_data()

    form = ContactForm(vehicle_id=vehicle.id)
    if not form.message.data:
        form.message.data = interest_message
    test_drive_form = TestDriveRequestForm()
    test_drive_form.appointment_at.choices = [
        (slot.strftime('%Y-%m-%dT%H:%M'), slot.strftime('%A, %B %-d at %-I:%M %p'))
        for slot in slots
    ]
    alert_form = InventoryAlertForm()
    alert_form.alert_type.choices = [('vehicle', f'Price drop on this {vehicle.title}')]
    if vehicle.make:
        alert_form.alert_type.choices.append(('make', f'New {vehicle.make} arrivals'))
    if vehicle.body_style:
        alert_form.alert_type.choices.append(('body_style', f'New {vehicle.body_style} arrivals'))
    structured_vehicle = structured_data_vehicle(vehicle)

    breadcrumbs = structured_data_breadcrumb([
        ("Home", current_app.config['SITE_URL']),
        ("Inventory", url_for('main.inventory', _external=True)),
        (vehicle.title, url_for('main.vehicle_detail', slug=vehicle.slug, _external=True))
    ])

    location_phrase = f" in {current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']}"
    listing_status = 'for Sale' if vehicle.status == 'available' else ('Sold' if vehicle.status == 'sold' else 'Unavailable')
    place = f"{current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']}"
    vin_phrase = f" VIN {vehicle.vin}." if vehicle.vin else ''
    title_phrase = f"{(vehicle.title_status or 'clean').replace('_', ' ')} title"

    # VINs have their own pages, so titles carry the facts shoppers compare instead.
    if vehicle.status == 'available':
        meta_title = (
            _search_title(vehicle.seo_title, limit=70) if vehicle.seo_title
            else _vehicle_title_parts(vehicle)
        )
        meta_description = vehicle.seo_description or _snippet(
            f"{vehicle.title} for sale in {place}: {format_mileage(vehicle.mileage)}, {title_phrase}, "
            f"{format_price(vehicle.display_price)} out the door.{vin_phrase}"
            + (f" {nhtsa_safety_seo_blurb(vehicle) or ''}" if vehicle.nhtsa_overall_stars else '')
        )
    else:
        meta_title = _search_title(f"{vehicle.title} {listing_status}{location_phrase}")
        meta_description = _snippet(
            f"{vehicle.title} in {place}, {'now sold' if vehicle.status == 'sold' else 'not currently available'}."
            f"{vin_phrase} See its details and similar cars for sale."
        )

    meta_keywords = vehicle.meta_keywords or ', '.join(filter(None, [
        str(vehicle.year), vehicle.make, vehicle.model, vehicle.trim, vehicle.body_style,
        vehicle.exterior_color, title_phrase, place, 'used car for sale',
    ]))

    og_image = vehicle.primary_image_url(absolute=True)

    analytics_vehicle = {
        'id': vehicle.id,
        'title': vehicle.title,
        'year': vehicle.year,
        'make': vehicle.make,
        'model': vehicle.model,
        'trim': vehicle.trim or '',
        'price': float(vehicle.display_price) if vehicle.display_price is not None else 0,
        'stock_number': vehicle.stock_number or '',
        'body_style': vehicle.body_style or '',
        'title_status': vehicle.title_status or '',
        'mileage': vehicle.mileage,
        'slug': vehicle.slug,
    }

    vin_decode_groups = group_vin_decode_data(vehicle.vin_decode_data)
    safety_ratings = safety_ratings_from_vehicle(vehicle)
    return render_template(
        'vehicle_detail.html',
        vehicle=vehicle,
        safety_ratings=safety_ratings,
        vin_decode_groups=vin_decode_groups,
        vin_decode_field_count=sum(len(group['fields']) for group in vin_decode_groups),
        buyer_guides=published_buyer_guides(),
        related=related,
        form=form,
        test_drive_form=test_drive_form,
        alert_form=alert_form,
        interest_message=interest_message,
        dealership_reviews=dealership_reviews,
        review_aggregate=review_aggregate,
        google_reviews=google_reviews,
        structured_vehicle=structured_vehicle,
        structured_local=structured_data_local_business(),
        breadcrumbs=breadcrumbs,
        meta_title=meta_title,
        meta_description=meta_description,
        meta_keywords=meta_keywords,
        og_image_absolute=og_image,
        robots_content=robots,
        page_links={},
        format_price=format_price,
        format_mileage=format_mileage,
        page_type='vehicle_detail',
        analytics_vehicle=analytics_vehicle,
        structured_page={
            '@context': 'https://schema.org',
            '@type': 'WebPage',
            '@id': _canonical_url() + '#webpage',
            'url': _canonical_url(),
            'name': meta_title,
            'datePublished': vehicle.created_at.isoformat() + 'Z',
            'dateModified': (vehicle.updated_at or vehicle.created_at).isoformat() + 'Z',
            'mainEntity': {'@id': structured_vehicle['url'] + '#vehicle'},
        },
    )


@main.route('/inventory/<slug>/print')
def vehicle_details_print(slug):
    """Customer-facing sheet with price and the details already shown on the listing."""
    vehicle = (
        Vehicle.query
        .options(
            selectinload(Vehicle.images),
            selectinload(Vehicle.service_records),
            selectinload(Vehicle.carfax_reports),
        )
        .filter_by(slug=slug)
        .first_or_404()
    )
    if vehicle.is_coming_soon and vehicle.status == 'available':
        abort(404)
    return render_template(
        'vehicle_details_print.html',
        **vehicle_details_print_context(
            vehicle,
            back_url=url_for('main.vehicle_detail', slug=vehicle.slug),
        ),
    )


@main.route('/inventory/history')
def vehicle_archive():
    page = max(request.args.get('page', 1, type=int) or 1, 1)
    pagination = (
        Vehicle.query.filter(Vehicle.status != 'available')
        .order_by(Vehicle.updated_at.desc(), Vehicle.id.desc())
        .paginate(page=page, per_page=24, error_out=False)
    )
    return render_template(
        'vehicle_archive.html',
        pagination=pagination,
        meta_title=f"Sold Vehicle & VIN Archive in {current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']} | {current_app.config['BUSINESS_NAME']}",
        meta_description=f"Browse previous vehicle listings and VIN details from our {current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']} dealership. Find similar used cars, trucks, and SUVs in our current inventory.",
        page_type='vehicle_archive',
    )


@main.route('/api/vehicles-summary')
def api_vehicles_summary():
    """JSON vehicle summaries for client-side favorites/compare/recently-viewed (localStorage)."""
    raw_slugs = (request.args.get('slugs') or '').split(',')
    slugs = [s.strip() for s in raw_slugs if s.strip()][:24]
    if not slugs:
        return jsonify({'vehicles': []})
    vehicles = (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter(Vehicle.slug.in_(slugs), Vehicle.is_coming_soon.is_(False))
        .all()
    )
    by_slug = {v.slug: v for v in vehicles}
    ordered = [by_slug[s] for s in slugs if s in by_slug]
    return jsonify({'vehicles': [
        {
            'slug': v.slug,
            'title': v.title,
            'image_alt': v.image_alt(context='related'),
            'url': url_for('main.vehicle_detail', slug=v.slug),
            'image': v.primary_image_url(),
            'price': format_price(v.display_price),
            'price_raw': float(v.display_price) if v.display_price is not None else None,
            'mileage': format_mileage(v.mileage),
            'is_low_mileage': v.is_low_mileage,
            'low_mileage_badge': format_mileage_badge(v.mileage) if v.is_low_mileage else '',
            'year': v.year,
            'make': v.make,
            'model': v.model,
            'trim': v.trim or '',
            'body_style': v.body_style or '',
            'fuel_type': v.fuel_type or '',
            'drivetrain': v.drivetrain or '',
            'transmission': v.transmission or '',
            'engine': v.engine or '',
            'mpg_city': v.mpg_city,
            'mpg_highway': v.mpg_highway,
            'mpg_combined': v.mpg_combined,
            'doors': v.doors,
            'passenger_capacity': v.passenger_capacity,
            'gvwr': v.gvwr or '',
            'features': ', '.join(v.feature_list),
            'exterior_features': v.exterior_features or '',
            'interior_features': v.interior_features or '',
            'entertainment_features': '\n'.join(v.entertainment_feature_list),
            'mechanical_features': v.mechanical_features or '',
            'safety_features': v.safety_features or '',
            'additional_specifications': v.additional_specifications or '',
            'exterior_color': v.exterior_color or '',
            'condition': v.condition,
            'title_status': v.title_status,
            'status': v.status,
        }
        for v in ordered
    ]})


@main.get('/api/search/suggest')
def api_search_suggest():
    """Live search box results: how the words were read, plus matching stock."""
    search = ' '.join((request.args.get('q') or '').split())[:120]
    if rate_limit_exceeded(f'search-suggest:{client_ip()}', limit=120, window_seconds=60):
        response = jsonify(error='Too many searches. Try again shortly.')
        response.status_code = 429
        response.headers['Cache-Control'] = 'no-store'
    else:
        parsed = _interpret_search(search)
        query = _build_inventory_query(parsed=parsed)
        vehicles = query.limit(5).all()
        response = jsonify({
            'chips': parsed.chips if parsed else [],
            'total': query.count(),
            'vehicles': [
                {
                    'title': vehicle.title,
                    'url': url_for('main.vehicle_detail', slug=vehicle.slug),
                    'image': (
                        vehicle.primary_image().variant_url('card') if vehicle.primary_image()
                        else vehicle.primary_image_url()
                    ),
                    'price': format_price(vehicle.display_price),
                    'mileage': format_mileage(vehicle.mileage),
                    'title_status': vehicle.title_status or 'clean',
                }
                for vehicle in vehicles
            ],
            'url': url_for('main.inventory', q=search or None),
        })
        response.headers['Cache-Control'] = 'public, max-age=30'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return response


@main.route('/saved-vehicles')
def saved_vehicles():
    return render_template(
        'saved_vehicles.html',
        meta_title=f"Saved Vehicles | {current_app.config['BUSINESS_NAME']}",
        meta_description='Vehicles you have saved for later.',
        robots_content='noindex, follow',
        page_type='saved_vehicles',
    )


@main.route('/compare')
def compare_vehicles():
    return render_template(
        'compare.html',
        meta_title=f"Compare Vehicles | {current_app.config['BUSINESS_NAME']}",
        meta_description='Compare specs and pricing side-by-side for vehicles you are considering.',
        robots_content='noindex, follow',
        page_type='compare',
    )


def _attribution_from_request():
    """Capture marketing attribution params (no PII)."""
    def clip(key, maxlen=128):
        val = (request.form.get(key) or request.args.get(key) or '').strip()
        return val[:maxlen] if val else None

    referrer = (request.headers.get('Referer') or '')[:512] or None
    landing = (request.form.get('landing_path') or request.path or '')[:512] or None
    return {
        'utm_source': clip('utm_source'),
        'utm_medium': clip('utm_medium'),
        'utm_campaign': clip('utm_campaign'),
        'utm_term': clip('utm_term'),
        'utm_content': clip('utm_content'),
        'gclid': clip('gclid', 255),
        'fbclid': clip('fbclid', 255),
        'landing_path': landing,
        'referrer': referrer,
    }


def _build_lead_from_form(form, source='contact'):
    vehicle_id = parse_optional_int(form.vehicle_id.data)
    if vehicle_id is not None:
        exists = db.session.get(Vehicle, vehicle_id)
        if not exists:
            vehicle_id = None
    attr = _attribution_from_request()
    name = (form.name.data or '').strip()[:128]
    email = (format_email_address(form.email.data) or (form.email.data or '').strip())[:128]
    phone = format_phone_number(form.phone.data)[:32] or None
    message = (form.message.data or '').strip() or None

    spam = check_lead_spam_for_request(
        current_app.config,
        name=name,
        email=email,
        phone=phone or '',
        message=message or '',
        user_ip=client_ip(),
        user_agent=request.headers.get('User-Agent', ''),
        referrer=request.headers.get('Referer', ''),
        permalink=request.url,
        use_reviewed_history=True,
    )

    lead = Lead(
        name=name,
        email=email,
        phone=phone,
        message=message,
        vehicle_id=vehicle_id,
        source=(source or 'contact')[:64],
        is_spam=spam.is_spam,
        spam_score=spam.score,
        spam_reasons=spam.reason_text[:512] or None,
        utm_source=attr['utm_source'],
        utm_medium=attr['utm_medium'],
        utm_campaign=attr['utm_campaign'],
        utm_term=attr['utm_term'],
        utm_content=attr['utm_content'],
        gclid=attr['gclid'],
        fbclid=attr['fbclid'],
        landing_path=attr['landing_path'],
        referrer=attr['referrer'],
    )
    return lead


def _notify_lead(lead):
    if lead.is_spam:
        current_app.logger.info(
            'Lead %s quarantined as spam (score=%s): %s',
            lead.id, lead.spam_score, lead.spam_reasons,
        )
        return
    try:
        from app.outreach import upsert_outreach_contact_from_lead
        upsert_outreach_contact_from_lead(lead, commit=True)
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Outreach contact sync failed for lead %s', lead.id)
    notify_new_lead(lead)
    send_lead_confirmation(lead)
    dispatch_new_lead(lead)


def _create_lead_from_form(form, source='contact'):
    lead = _build_lead_from_form(form, source)
    db.session.add(lead)
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Lead save failed (source=%s)', source)
        return None
    _notify_lead(lead)
    return lead


@main.route('/contact', methods=['GET', 'POST'])
def contact():
    form = ContactForm()
    if request.method == 'GET':
        vehicle_id = request.args.get('vehicle_id', type=int)
        if vehicle_id:
            vehicle = Vehicle.query.filter_by(
                id=vehicle_id, status='available', is_coming_soon=True,
            ).first()
            if vehicle:
                form.vehicle_id.data = str(vehicle.id)
                form.message.data = (
                    f"I'm interested in the upcoming {vehicle.title}. "
                    "Please let me know when it's available."
                )
    if form.validate_on_submit():
        if rate_limit_exceeded(
            f"contact:{client_ip()}",
            current_app.config.get('CONTACT_RATE_LIMIT', 8),
            current_app.config.get('CONTACT_RATE_WINDOW', 600),
        ):
            flash('Too many messages submitted. Please try again later or call us.', 'warning')
            return redirect(url_for('main.contact'))
        if form.honeypot.data:
            # Bot trap — pretend success
            flash('Thank you! We have received your message and will contact you soon.', 'success')
            return redirect(url_for('main.contact'))
        if _create_lead_from_form(form, source='contact') is None:
            flash('Sorry, we could not save your message. Please call us instead.', 'danger')
            return redirect(url_for('main.contact'))
        flash('Thank you! We have received your message and will contact you soon.', 'success')
        return redirect(url_for('main.contact'))

    breadcrumbs = structured_data_breadcrumb([
        ("Home", current_app.config['SITE_URL']),
        ("Contact Us", url_for('main.contact', _external=True))
    ])
    return render_template(
        'contact.html',
        form=form,
        breadcrumbs=breadcrumbs,
        structured_local=structured_data_local_business(),
        structured_website=structured_data_website(),
        meta_title=f"Contact {current_app.config['BUSINESS_NAME']} | Used Car Dealer in {current_app.config['BUSINESS_CITY']}",
        meta_description=(
            f"Call {current_app.config['BUSINESS_PHONE']} or visit {current_app.config['BUSINESS_ADDRESS']}, "
            f"{current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']} "
            f"{current_app.config['BUSINESS_ZIP']}. Ask about a vehicle, schedule a test drive, or get a trade-in appraisal."
        ),
        page_type='contact',
    )


@main.route('/contact-submit', methods=['POST'])
def contact_submit_ajax():
    form = ContactForm()
    if rate_limit_exceeded(
        f"contact:{client_ip()}",
        current_app.config.get('CONTACT_RATE_LIMIT', 8),
        current_app.config.get('CONTACT_RATE_WINDOW', 600),
    ):
        return jsonify({'success': False, 'errors': {'_form': ['Too many requests. Please try again later.']}}), 429

    if form.validate_on_submit():
        if form.honeypot.data:
            return jsonify({'success': True, 'message': 'Thank you! We will be in touch soon.'})
        if request.form.get('chat_mode') == 'live':
            from app.chat import start_conversation
            return start_conversation(form)
        source = (request.form.get('source') or 'ajax')[:64]
        lead = _create_lead_from_form(form, source=source)
        if lead is None:
            return jsonify({
                'success': False,
                'errors': {'_form': ['Sorry, we could not save your message. Please call us instead.']},
            }), 500
        return jsonify({
            'success': True,
            'message': 'Thank you! We will be in touch soon.',
            'lead_id': lead.id,
        })
    return jsonify({'success': False, 'errors': form.errors}), 400


@main.route('/api/analytics/collect', methods=['POST'])
def analytics_collect():
    """First-party pageview / event beacon used by the public site JS."""
    from app.analytics import process_collect_payload

    # This endpoint is CSRF-exempt and public; MAX_CONTENT_LENGTH is sized for
    # bulk photo uploads, so cap the beacon body separately.
    max_beacon = current_app.config.get('ANALYTICS_MAX_BODY_BYTES', 64 * 1024)
    if (request.content_length or 0) > max_beacon:
        return jsonify({'ok': False, 'error': 'payload_too_large'}), 413

    data = request.get_json(silent=True)
    if data is None and request.form:
        # sendBeacon may post as text/plain JSON body; also accept form field
        raw = request.form.get('payload') or request.form.get('data')
        if raw:
            import json as _json
            try:
                data = _json.loads(raw)
            except (TypeError, ValueError):
                data = None
    if data is None and request.data:
        import json as _json
        try:
            data = _json.loads(request.data.decode('utf-8', errors='ignore') or '{}')
        except (TypeError, ValueError):
            data = None

    body, status = process_collect_payload(data or {})
    return jsonify(body), status


@main.route('/alerts/unsubscribe/<token>', methods=['GET', 'POST'])
def outreach_unsubscribe(token):
    """One-click / confirmed stop for monthly new-car texts and emails."""
    from app.outreach import find_contact_by_token, opt_out_all, opt_out_email, opt_out_sms

    contact = find_contact_by_token(token)
    if contact is None:
        abort(404)

    done = False
    if request.method == 'POST':
        action = (request.form.get('action') or 'all').strip().lower()
        if action == 'sms':
            opt_out_sms(contact, reason='web_unsubscribe_sms')
        elif action == 'email':
            opt_out_email(contact, reason='web_unsubscribe_email')
        else:
            opt_out_all(contact, reason='web_unsubscribe_all')
        db.session.commit()
        done = True
        flash('You are unsubscribed. We will not send further monthly inventory messages on the channels you stopped.', 'success')

    return render_template(
        'outreach_unsubscribe.html',
        contact=contact,
        done=done,
        meta_title=f"Stop inventory alerts | {current_app.config['BUSINESS_NAME']}",
        meta_description='Stop monthly new-car texts or emails from Marshall Auto anytime.',
        robots='noindex, nofollow',
        page_type='other',
    )


@main.route('/alerts/stop-texts', methods=['GET', 'POST'])
def outreach_stop_texts():
    """Stop monthly texts by phone number — no account required."""
    from app.forms import OutreachStopTextsForm
    from app.outreach import find_contact_by_phone, opt_out_sms
    from app.utils import format_phone_number

    form = OutreachStopTextsForm()
    stopped = False
    not_found = False
    if form.validate_on_submit():
        if rate_limit_exceeded(
            f"outreach-stop:{client_ip()}",
            current_app.config.get('CONTACT_RATE_LIMIT', 8),
            current_app.config.get('CONTACT_RATE_WINDOW', 600),
        ):
            flash('Too many attempts. Please try again later or call us.', 'warning')
            return redirect(url_for('main.outreach_stop_texts'))
        contact = find_contact_by_phone(form.phone.data)
        if contact is None:
            not_found = True
            flash(
                'We could not find that mobile number on our text list. '
                'If you still receive a message, use the stop link in the text or call us.',
                'warning',
            )
        else:
            opt_out_sms(contact, reason='web_stop_texts')
            db.session.commit()
            stopped = True
            flash(
                f"You're all set. We will no longer send monthly inventory texts to "
                f"{format_phone_number(form.phone.data) or 'that number'}.",
                'success',
            )
    return render_template(
        'outreach_stop_texts.html',
        form=form,
        stopped=stopped,
        not_found=not_found,
        meta_title=f"Stop inventory texts | {current_app.config['BUSINESS_NAME']}",
        meta_description='Stop monthly new-car text messages from Marshall Auto.',
        robots='noindex, nofollow',
        page_type='other',
    )


@main.route('/about')
def about():
    breadcrumbs = structured_data_breadcrumb([
        ("Home", current_app.config['SITE_URL']),
        ("About Us", url_for('main.about', _external=True))
    ])
    return render_template(
        'about.html',
        buyer_guides=published_buyer_guides(),
        breadcrumbs=breadcrumbs,
        structured_local=structured_data_local_business(),
        structured_website=structured_data_website(),
        meta_title=f"About {current_app.config['BUSINESS_NAME']} | Used Car Dealer in {current_app.config['BUSINESS_CITY']}",
        meta_description=(
            f"Learn about {current_app.config['BUSINESS_NAME']}, a used car dealership in "
            f"{current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']} offering quality "
            f"pre-owned vehicles, financing through Lendmark Financial Services, and transparent pricing."
        ),
        page_type='about',
    )


@main.route('/financing')
def financing():
    breadcrumbs = structured_data_breadcrumb([
        ("Home", current_app.config['SITE_URL']),
        ("Auto Financing", url_for('main.financing', _external=True))
    ])
    faqs = [
        (f"Can I get financing at {current_app.config['BUSINESS_NAME']} with bad credit?",
         "Yes. Marshall Auto works with Lendmark Financial Services and Westlake Financial, and buyers with bad, limited, or no credit can apply. Use the secure online form to get started; Lendmark applications follow our existing online process, while our team prepares and submits Westlake applications manually. Contact us if you want to pursue Westlake, and we will obtain any separate authorization required before submitting your information. Each lender makes its own decision, so approval and terms are not guaranteed."),
        ("What do I need to bring to apply for financing?",
         "Select an available vehicle and complete the secure application on this page to get started. You will need your Social Security number, contact and residence history, employment and income details, and driver's-license information. Review the Lendmark authorization before submitting. Contact Marshall Auto if you also want us to prepare a Westlake Financial application manually; separate authorization may be required."),
        ("Can I start a financing application before choosing a vehicle?",
         "Choose an available vehicle from our inventory as part of the secure online form. It starts our existing Lendmark process and can also provide the information our team needs to prepare a Westlake Financial application manually. Contact Marshall Auto to pursue Westlake; separate authorization may be required. An application is not a final approval or commitment to lend.")
    ]
    steps = [
        {"name": "Choose a Vehicle", "text": "Select an available vehicle from our inventory and enter the requested borrower, residence, employment, and income details in the secure online form."},
        {"name": "Review and Submit Securely", "text": "Review the lender's application and credit-report authorization before submitting. Your completed application is encrypted for authorized dealership staff to download and send to the lender."},
        {"name": "Review the Vehicle and Written Terms", "text": "Confirm that the lender will consider the specific vehicle and review the APR, amount financed, finance charge, payment schedule, fees, and total of payments in the written disclosures."},
        {"name": "Proceed Only If the Terms Work for You", "text": "Approval and final terms are subject to lender underwriting and the signed agreement. Arrange required insurance and review all purchase and credit documents before signing."}
    ]
    vehicles = _vehicle_list_query().order_by(
        Vehicle.year.desc(), Vehicle.make, Vehicle.model,
    ).all()
    return render_template(
        'financing.html',
        buyer_guides=published_buyer_guides(),
        financing_vehicles=vehicles,
        selected_vehicle_id=request.args.get('vehicle_id', type=int),
        form_values={},
        form_errors={},
        application_available=online_application_available(),
        breadcrumbs=breadcrumbs,
        structured_local=structured_data_local_business(),
        structured_website=structured_data_website(),
        faqs=faqs,
        structured_faq=structured_data_faq(faqs),
        structured_how_to=structured_data_how_to(
            f"How to Finance a Used Car at {current_app.config['BUSINESS_NAME']}",
            steps,
            description=(
                f"An overview of applying online through Lendmark Financial Services at "
                f"{current_app.config['BUSINESS_NAME']} in {current_app.config['BUSINESS_CITY']}, "
                f"{current_app.config['BUSINESS_STATE']}, for an available vehicle."
            ),
        ),
        meta_title=f"Used Car Financing in {current_app.config['BUSINESS_CITY']} | {current_app.config['BUSINESS_NAME']}",
        meta_description=(
            f"{current_app.config['BUSINESS_NAME']} in {current_app.config['BUSINESS_CITY']} works with Lendmark and Westlake Financial. "
            f"Bad, limited, or no credit? Explore financing options; approval is not guaranteed."
        ),
        page_type='financing',
    )


@main.route('/api/zip/<zip_code>')
def zip_lookup(zip_code):
    """Suggest US city/state for a ZIP so financing applicants complete the full address."""
    from app.financing import lookup_us_zip
    if rate_limit_exceeded(f"zip-lookup:{client_ip()}", limit=30, window_seconds=60):
        return jsonify({'error': 'Too many lookups. Try again shortly.'}), 429
    result = lookup_us_zip(zip_code)
    if not result:
        return jsonify({'error': 'ZIP not found'}), 404
    response = jsonify(result)
    response.headers['Cache-Control'] = 'private, max-age=86400'
    response.headers['X-Robots-Tag'] = 'noindex'
    return response


@main.post('/financing/apply')
def financing_apply():
    if not online_application_available():
        abort(503)
    if rate_limit_exceeded(
        f'financing-application:{client_ip()}',
        current_app.config['FINANCING_RATE_LIMIT'],
        current_app.config['FINANCING_RATE_WINDOW'],
    ):
        return _render_financing_application(
            status=429,
            form_errors={'form': 'Too many attempts. Please wait before trying again.'},
        )

    vehicle_id = request.form.get('vehicle_id', type=int)
    vehicle = None
    if vehicle_id:
        vehicle = Vehicle.query.filter_by(
            id=vehicle_id, status='available', is_coming_soon=False,
        ).first()
    if not vehicle:
        return _render_financing_application(
            status=400,
            form_errors={'vehicle_id': 'Choose a vehicle that is currently available.'},
        )

    if request.form.get('website', '').strip():
        current_app.logger.warning(
            'Financing submission rejected by anti-bot honeypot.',
        )
        return _render_financing_application(
            status=400,
            form_errors={
                'form': 'We could not verify this submission. Please review the form or call us for help.',
            },
        )

    application, errors, safe_values = validate_application(request.form, vehicle)
    if errors:
        return _render_financing_application(
            status=400, form_errors=errors, form_values=safe_values,
            selected_vehicle_id=vehicle.id,
        )

    if financing_spam_detected(application):
        current_app.logger.warning(
            'Financing submission rejected by local spam screening.',
        )
        return _render_financing_application(
            status=400,
            form_errors={
                'form': 'We could not verify this submission. Please review your contact details or call us for help.',
            },
            selected_vehicle_id=vehicle.id,
        )

    application['vehicle']['id'] = vehicle.id
    try:
        record = save_application(application)
    except FinancingEncryptionUnavailable:
        current_app.logger.error('Financing application encryption is unavailable.')
        abort(503)

    application_id = record.id
    current_app.logger.info(
        'Encrypted financing application %s saved for vehicle %s.',
        application_id, vehicle.id,
    )
    try:
        notify_salespeople_by_textbelt(vehicle, application_id=application_id)
    except Exception:
        current_app.logger.exception(
            'Financing application %s was saved, but salesperson notification dispatch failed.',
            application_id,
        )
    dispatch_new_application(application_id)
    return redirect(url_for('main.financing_received'))


@main.get('/financing/received')
def financing_received():
    if not online_application_available():
        abort(503)
    return render_template(
        'financing_received.html',
        meta_title=f"Application Received | {current_app.config['BUSINESS_NAME']}",
        meta_description='Your secure vehicle financing application has been received.',
        page_type='financing',
    )


def _render_financing_application(
    status=200, form_errors=None, form_values=None, selected_vehicle_id=None,
):
    return render_template(
        'financing.html',
        financing_vehicles=_vehicle_list_query().order_by(
            Vehicle.year.desc(), Vehicle.make, Vehicle.model,
        ).all(),
        selected_vehicle_id=selected_vehicle_id or request.form.get('vehicle_id', type=int),
        form_values=form_values or {},
        form_errors=form_errors or {},
        application_available=online_application_available(),
        breadcrumbs=None,
        structured_local=None,
        structured_website=None,
        structured_faq=None,
        structured_how_to=None,
        meta_title=f"Vehicle Financing | {current_app.config['BUSINESS_NAME']}",
        meta_description='Apply securely online for a vehicle in the Marshall Auto inventory.',
        page_type='financing',
    ), status


@main.route('/sell-your-car')
def sell_your_car():
    breadcrumbs = structured_data_breadcrumb([
        ("Home", current_app.config['SITE_URL']),
        ("Sell Your Car", url_for('main.sell_your_car', _external=True))
    ])
    faqs = [
        ("How do I get an offer for my car?",
         "Fill out our online appraisal form or visit our dealership. We will look over your vehicle and follow up about an offer."),
        ("Do you buy cars that are not running?",
         "Yes, we purchase vehicles in any condition, including non-running cars, trucks, and SUVs."),
        ("What paperwork do I need to sell my car?",
         "You will need the vehicle title, a valid ID, and any lien payoff information if applicable. We handle the rest.")
    ]
    return render_template(
        'sell_your_car.html',
        buyer_guides=published_buyer_guides(),
        breadcrumbs=breadcrumbs,
        structured_local=structured_data_local_business(),
        structured_website=structured_data_website(),
        faqs=faqs,
        structured_faq=structured_data_faq(faqs),
        meta_title=f"Sell or Trade In Your Car in {current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']} | {current_app.config['BUSINESS_NAME']}",
        meta_description=(
            f"Sell your car to {current_app.config['BUSINESS_NAME']} in {current_app.config['BUSINESS_CITY']}, "
            f"{current_app.config['BUSINESS_STATE']}. Tell us about your vehicle and we will follow up about an offer. Trade-ins welcome."
        ),
        page_type='sell_your_car',
    )


@main.route('/blog')
def blog_list():
    page = request.args.get('page', 1, type=int)
    pagination = (
        BlogPost.query
        .filter_by(is_published=True)
        .order_by(BlogPost.published_at.desc().nullslast(), BlogPost.created_at.desc())
        .paginate(page=page, per_page=9, error_out=False)
    )
    breadcrumbs = structured_data_breadcrumb([
        ("Home", current_app.config['SITE_URL']),
        ("Blog", url_for('main.blog_list', _external=True))
    ])
    return render_template(
        'blog.html',
        pagination=pagination,
        breadcrumbs=breadcrumbs,
        structured_local=structured_data_local_business(),
        structured_website=structured_data_website(),
        meta_title=f"Used Car Buying Guides for NC Shoppers | {current_app.config['BUSINESS_NAME']}",
        meta_description=(
            f"Plain-English guides from {current_app.config['BUSINESS_NAME']} in "
            f"{current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']}: rebuilt vs. salvage titles, "
            f"financing questions, and a used car inspection checklist."
        ),
        page_type='blog',
    )


@main.route('/blog/<slug>')
def blog_post_detail(slug):
    post = BlogPost.query.filter_by(slug=slug, is_published=True).first_or_404()
    post_description = _blog_post_description(post)
    breadcrumbs = structured_data_breadcrumb([
        ("Home", current_app.config['SITE_URL']),
        ("Blog", url_for('main.blog_list', _external=True)),
        (post.title, url_for('main.blog_post_detail', slug=post.slug, _external=True))
    ])
    site = current_app.config['SITE_URL'].rstrip('/')
    page_url = f"{site}/blog/{post.slug}"
    publisher_logo = f"{site}/static/images/logo-icon.png"
    author_name = post.author_name or current_app.config['BUSINESS_NAME']
    content = post.content or ''
    price, deal_ends = license_price()
    if deal_ends and 'href="/software"' in content:  # our post about the clutch names the usual price
        content = content.replace(
            f"${current_app.config['SOFTWARE_PRICE_CENTS'] // 100}, once", f'${price // 100}, once')
    plain_body = BeautifulSoup(content, 'html.parser').get_text(' ', strip=True)
    word_count = len(plain_body.split()) if plain_body else None
    cover = (post.cover_image_url or '').strip()
    if cover and cover.startswith('/'):
        cover = f"{site}{cover}"
    elif cover and not cover.startswith(('http://', 'https://')):
        cover = f"{site}/{cover.lstrip('/')}"
    structured_article = {
        "@context": "https://schema.org",
        "@type": "Article",
        "@id": f"{page_url}#article",
        "headline": post.title,
        "description": post_description,
        "inLanguage": "en-US",
        "isAccessibleForFree": True,
        "author": {
            "@type": "Person" if post.author_name else "Organization",
            "name": author_name,
        },
        "publisher": {
            "@type": "Organization",
            "@id": f"{site}/#dealership",
            "name": current_app.config['BUSINESS_NAME'],
            "logo": {
                "@type": "ImageObject",
                "url": publisher_logo,
                "width": 512,
                "height": 512,
            },
        },
        "datePublished": (post.published_at or post.created_at).isoformat() + 'Z',
        "dateModified": (post.updated_at or post.created_at).isoformat() + 'Z',
        "mainEntityOfPage": {
            "@type": "WebPage",
            "@id": page_url,
            "url": page_url,
        },
        "isPartOf": {
            "@type": "WebSite",
            "@id": f"{site}/#website",
            "name": current_app.config['BUSINESS_NAME'],
            "url": site,
        },
        "articleSection": "Car Buying Guides",
        "about": [
            {"@type": "Thing", "name": "Used cars"},
            {"@type": "Thing", "name": f"Car buying in {current_app.config['BUSINESS_CITY']}, {current_app.config['BUSINESS_STATE']}"},
        ],
    }
    if cover:
        structured_article['image'] = [cover]
    if word_count:
        structured_article['wordCount'] = word_count
    structured_article = {k: v for k, v in structured_article.items() if v not in (None, '', [])}

    return render_template(
        'blog_post.html',
        post=post,
        content=content,
        inventory_picks=_vehicle_list_query().order_by(Vehicle.created_at.desc()).limit(3).all(),
        related_posts=(
            BlogPost.query.filter(BlogPost.is_published.is_(True), BlogPost.id != post.id)
            .order_by(BlogPost.published_at.desc(), BlogPost.id.desc()).limit(3).all()
        ),
        breadcrumbs=breadcrumbs,
        structured_local=structured_data_local_business(),
        structured_website=structured_data_website(),
        structured_article=structured_article,
        meta_title=post.seo_title or f"{post.title} | {current_app.config['BUSINESS_NAME']}",
        meta_description=post_description,
        og_image=post.cover_image_url,
        page_type='blog',
    )


@main.route('/carfax/<int:report_id>/download')
def carfax_download(report_id):
    """
    Serve CarFax PDFs only for available vehicles (or authenticated admins).
    Avoids world-readable static PDF URLs.
    """
    from flask_login import current_user
    report = db.session.get(CarfaxReport, report_id)
    if not report or not report.filename:
        abort(404)
    vehicle = db.session.get(Vehicle, report.vehicle_id)
    if not vehicle:
        abort(404)
    if (
        (vehicle.status != 'available' or vehicle.is_coming_soon)
        and not getattr(current_user, 'is_authenticated', False)
    ):
        abort(404)
    # Basic path traversal guard
    filename = os.path.basename(report.filename)
    directory = os.path.join(current_app.config['UPLOAD_FOLDER'], 'carfax')
    response = send_from_directory(
        directory, filename, as_attachment=False, mimetype='application/pdf',
    )
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@main.route('/feeds/vehicles.xml')
def vehicle_feed():
    """Vehicle inventory feed (RSS 2.0 + Google 'g:' namespace fields)."""
    vehicles = (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .filter_by(status='available', is_coming_soon=False)
        .order_by(Vehicle.created_at.desc())
        .all()
    )
    response = make_response(render_template('vehicle_feed.xml', vehicles=vehicles))
    response.headers['Content-Type'] = 'application/rss+xml'
    response.headers['Cache-Control'] = 'public, max-age=3600'
    return response


@main.route('/sitemap.xml')
def sitemap():
    vehicles = (
        Vehicle.query
        .options(selectinload(Vehicle.images))
        .order_by(Vehicle.updated_at.desc())
        .all()
    )
    latest_vehicle_mod = None
    if vehicles:
        latest_vehicle_mod = max(
            (v.updated_at for v in vehicles if v.updated_at),
            default=None,
        )
    inventory_lastmod = latest_vehicle_mod.isoformat() + 'Z' if latest_vehicle_mod else None
    coming_soon_vehicles = [
        vehicle for vehicle in vehicles
        if vehicle.status == 'available' and vehicle.is_coming_soon
    ]
    available_vehicles = [
        vehicle for vehicle in vehicles
        if vehicle.status == 'available' and not vehicle.is_coming_soon
    ]
    archived_vehicles = [
        vehicle for vehicle in vehicles
        if vehicle.status != 'available' and not vehicle.is_coming_soon
    ]
    pages = [
        {'loc': url_for('main.index', _external=True)},
        {'loc': url_for('main.about', _external=True)},
        {'loc': url_for('main.financing', _external=True)},
        {'loc': url_for('main.sell_your_car', _external=True)},
        {'loc': url_for('main.contact', _external=True)},
        {'loc': url_for('main.service_area', _external=True)},
        {'loc': url_for('main.blog_list', _external=True)},
        {'loc': url_for('software.index', _external=True)},
    ]
    if available_vehicles:
        pages.append({'loc': url_for('main.inventory', _external=True), 'lastmod': inventory_lastmod})
    if coming_soon_vehicles:
        pages.append({'loc': url_for('main.coming_soon', _external=True), 'lastmod': inventory_lastmod})
    if archived_vehicles:
        pages.append({'loc': url_for('main.vehicle_archive', _external=True), 'lastmod': inventory_lastmod})

    for post in BlogPost.query.filter_by(is_published=True).all():
        pages.append({
            'loc': url_for('main.blog_post_detail', slug=post.slug, _external=True),
            'lastmod': (post.updated_at or post.created_at).isoformat() + 'Z',
        })

    for landing in _available_model_landings():
        pages.append({
            'loc': url_for('main.inventory_by_model', slug=landing['slug'], _external=True),
            'lastmod': landing['lastmod'].isoformat() + 'Z' if landing['lastmod'] else None,
        })

    top_makes = _available_makes()
    body_styles = _available_body_styles()
    has_rebuilt = any(vehicle.title_status == 'rebuilt' for vehicle in available_vehicles)
    has_budget = any(vehicle.display_price <= 15000 for vehicle in available_vehicles)
    has_premium = any(vehicle.display_price >= 30000 for vehicle in available_vehicles)
    has_certified = any(vehicle.condition == 'certified' for vehicle in available_vehicles)

    # One "near" page per service city, but make, style, price, and title pages
    # only for the city the dealership is in.
    if available_vehicles:
        landing_urls = [
            url_for('main.inventory_by_city', city=city.lower().replace(' ', '-'),
                    state=state.lower(), _external=True)
            for city, state in current_app.config.get('SERVICE_AREAS', [])
        ]
        landing_urls += [
            link['url'] for link in _inventory_landing_links(top_makes, body_styles, has_rebuilt)
        ]
        if has_budget:
            landing_urls.append(_home_landing_url('main.inventory_cheap_by_city', max_price=15000))
        if has_premium:
            landing_urls.append(_home_landing_url('main.inventory_luxury_by_city', min_price=30000))
        if has_certified:
            landing_urls.append(_home_landing_url('main.inventory_certified_by_city'))
        pages.extend({'loc': url, 'lastmod': inventory_lastmod} for url in landing_urls)

    for vehicle in vehicles:
        if vehicle.is_coming_soon and vehicle.status == 'available':
            continue
        images = vehicle.ordered_images()[:5]
        pages.append({
            'loc': url_for('main.vehicle_detail', slug=vehicle.slug, _external=True),
            'lastmod': (vehicle.updated_at or vehicle.created_at).isoformat() + 'Z',
            'images': [{'loc': img.absolute_url, 'caption': vehicle.title} for img in images]
        })
        normalized_vin = normalize_vin(vehicle.vin)
        if is_valid_vin(normalized_vin):
            pages.append({
                'loc': url_for('main.vehicle_vin_record', vin=normalized_vin, _external=True),
                'lastmod': (vehicle.updated_at or vehicle.created_at).isoformat() + 'Z',
            })
    for page in pages:
        parsed = urlsplit(page['loc'])
        page['loc'] = current_app.config['SITE_URL'].rstrip('/') + parsed.path
    response = make_response(render_template('sitemap.xml', pages=pages))
    response.headers['Content-Type'] = 'application/xml'
    response.headers['Cache-Control'] = 'public, max-age=3600'
    return response


@main.route('/robots.txt')
def robots():
    sitemap_url = current_app.config['SITE_URL'].rstrip('/') + url_for('main.sitemap')
    # /api/google-reviews fills in reviews while a page renders, so crawlers need it.
    # It answers with X-Robots-Tag: noindex, so it cannot become a result itself.
    content = f"""User-agent: *
Allow: /api/google-reviews
Disallow: /api/
Disallow: /admin/
Disallow: /static/uploads/carfax/
Disallow: /carfax/
Disallow: /healthz
Disallow: /saved-vehicles
Disallow: /compare
Disallow: /software/

Sitemap: {sitemap_url}
"""
    response = make_response(content)
    response.headers['Content-Type'] = 'text/plain'
    response.headers['Cache-Control'] = 'public, max-age=86400'
    return response


def _indexnow_key_response(key: str):
    """Serve the IndexNow ownership key body, or 404 when it does not match."""
    expected = (current_app.config.get('INDEXNOW_KEY') or '').strip()
    if not expected or key != expected:
        abort(404)
    response = make_response(expected)
    response.headers['Content-Type'] = 'text/plain; charset=utf-8'
    response.headers['Cache-Control'] = 'public, max-age=86400'
    response.headers['X-Robots-Tag'] = 'noindex'
    return response


@main.route('/<key>.txt')
def indexnow_key_file_root(key):
    """Root IndexNow key file (covers all site URLs per IndexNow ownership rules)."""
    return _indexnow_key_response(key)


@main.route('/indexnow/<key>.txt')
def indexnow_key_file(key):
    """Legacy key path kept for older docs/bookmarks; submissions use the root file."""
    return _indexnow_key_response(key)


def page_not_found(e):
    response = make_response(render_template(
        'errors/404.html',
        meta_title='Page Not Found | Marshall Auto LLC',
        meta_description='The page you are looking for could not be found.',
        error_page=True,
    ), 404)
    response.headers['X-Robots-Tag'] = 'noindex, follow'
    return response


def internal_server_error(e):
    try:
        db.session.rollback()  # a failed save would otherwise break this page too
    except Exception:
        pass
    response = make_response(render_template(
        'errors/500.html',
        meta_title='Server Error | Marshall Auto LLC',
        meta_description='Something went wrong. Please try again later.',
        error_page=True,
    ), 500)
    response.headers['X-Robots-Tag'] = 'noindex, follow'
    return response
