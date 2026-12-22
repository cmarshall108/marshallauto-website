"""Public pages, customer accounts and the app's API for the diagnostic software."""
import hmac
from datetime import timedelta
from functools import wraps

from email_validator import EmailNotValidError, validate_email
from flask import (
    Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for,
)
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from app import csrf, db
from app import software, software_billing
from app.models import utcnow
from app.software import PLATFORMS, SoftwareError
from app.software_models import SoftwareCustomer, SoftwareDevice, SoftwareOrder, SoftwareRelease
from app.utils import (
    is_safe_redirect, rate_limit_exceeded, structured_data_breadcrumb, structured_data_faq, structured_data_software,
)

software_bp = Blueprint('software', __name__)
API = '/api/software/v1'
SESSION_KEY = 'software_customer'
DISCOUNT_KEY = 'software_discount'
RESET_SECONDS = 60 * 60
VERIFY_SECONDS = 7 * 24 * 60 * 60

# What the app looks like, in the order someone would use it. (file, heading, text)
SCREENSHOTS = (
    ('main-menu', 'Built around one car',
     'Choose coupe or Spyder and follow the menu. The layout follows the factory tester.'),
    ('connect', 'Connects in three steps',
     'Pick the adapter, pick its type, and see which pins of the diagnostic socket are used.'),
    ('analysis-mode', 'Every control unit in the car',
     'Pick any of the units in the list and see its part number, software, coding and what the coding means.'),
    ('fault-codes', 'Fault codes from every unit that answers',
     'Each unit\u2019s stored codes and what they mean, with the unit\u2019s own readings at the moment it stored '
     'the fault where it keeps them.'),
    ('e-gear', 'E-gear clutch wear in millimeters',
     'Clutch wear and how much clutch is left, the clutch slip start point against Lamborghini\u2019s table, '
     'hydraulic pressure and battery voltage on one page.'),
    ('drive-efficiency', 'How well you drive the e-gear',
     'How much of the engine\u2019s work got through the clutch on a drive, and whether the rest was lost pulling '
     'away, creeping or on the move. Each drive goes into a log, so you can see yourself improve.'),
    ('clutch-report', 'A clutch report for the buyer',
     'One page to print or send: the wear on a scale, the readings behind it and who prepared it.'),
    ('e-gear-counters', 'The gearbox\u2019s own history',
     'Pump starts and running time, learned gear positions, and how often each gear was engaged.'),
    ('e-gear-service', 'E-Gear Service',
     'Bleeding, gear engagement, self-learning and the settings after a new clutch, each with what it does, what '
     'can go wrong and what it needs first.'),
    ('car-settings', 'Car Settings, picked by name',
     'Pick a setting by its name. The app shows what the car held before, tries the new value, saves it and '
     'reads it back.'),
    ('engine-live', 'Engine live values',
     'Speed, load, temperatures, timing and fuel trims, with a trace of the last minute. Record and save them.'),
    ('engine-graphs', 'The same values as graphs',
     'Fuel trims, bank against bank, oxygen sensors, air and load, and warm-up, each on its own graph with a reading at '
     'any moment.'),
    ('readiness', 'Ready for inspection?',
     'Which emission monitors are complete and which one holds the car back, by California\u2019s Smog Check rule. '
     'Print the sheet or save it.'),
    ('oxygen-sensors', 'Air, throttle and oxygen sensors',
     'Filter by group. The fewer values are watched, the faster they refresh.'),
    ('unit-values', 'Measured values inside each unit',
     'Odometer, temperatures, fuel level, wheel speeds, switches and pressures from the body units, next to the bytes '
     'they came from.'),
    ('identification', 'Part numbers and codings',
     'Every unit\u2019s part number, software and coding, saved as a spreadsheet.'),
    ('service-functions', 'One unit, everything it can do',
     'Each unit\u2019s functions under the factory tester\u2019s numbers. Here the KOMBI\u2019s needles and warning '
     'lamps test, with every output it worked.'),
    ('code-lookup', 'Fault code lookup',
     'More than 800 documented meanings, searchable by code or by word, without the car.'),
)

# The cars it covers, the one it was made for first. (name, years and versions, what it does there, what plugs in)
KKL = 'KKL VAG-COM 409.1 cable and a break out box'
ELM = 'ELM-type USB adapter with CAN, such as the Vgate vLinker FS'
MODELS = (
    ('Gallardo', '2003\u20132008, coupe and Spyder',
     'Everything on this page.', KKL),
    ('Gallardo LP', '2009\u20132014: LP 560-4, LP 550-2, LP 570-4 and their Spyders',
     'Fault codes and live values, e-gear clutch wear and pump check, fuel pressure, tire pressure sensors and '
     'engine records. The engine\u2019s and the e-gear\u2019s own routines, and settings of the instruments.', ELM),
    ('Murci\u00e9lago', '2002\u20132010: 6.2, LP 640, LP 650-4, LP 670-4 SuperVeloce and Revent\u00f3n',
     'Fault codes of the engine, e-gear, ABS, airbag and tire pressure unit, clutch wear and every gearbox value, '
     'clutch bleeding, self-learning and gear engagement, and what to check for 295 fault codes.',
     f'2002\u20132008: {KKL}. 2009\u20132010: {ELM}, and a break out box'),
    ('Aventador', '2011\u20132022, with the Veneno and Centenario',
     'Reading only: engine fault codes and live values, the part numbers and faults of the units that answer, and '
     'what Lamborghini\u2019s bulletins and recalls say about your model year.', ELM),
    ('Hurac\u00e1n', '2014\u20132024: LP 610-4 to Sterrato',
     'Reading only: engine fault codes and live values, the part numbers and faults of the units that answer, and '
     'what Lamborghini\u2019s bulletins and recalls say about your model year.', ELM),
    ('Diablo', '1990\u20132001, first series to VT 6.0',
     'Guided checks without a cable: warning lamps, blink codes, engine values, sensors and valves with a meter, and '
     'the damper test. Engine fault codes through the OBD2 port on US cars from 1996. No other unit is read.',
     'None for the checks. KKL VAG-COM 409.1 cable for the engine'),
)

# Everything the app does on the 2003-08 Gallardo, in the order of its menus. (heading, items)
FEATURES = (
    ('Reading every unit', (
        'Identification of every unit that answers: part number, software, coding and workshop number, '
        'what the coding means, and the E-Gear\u2019s software version. Saved as a spreadsheet.',
        'Fault codes from every unit, with their status and what they mean: more than 800 documented '
        'meanings for 661 codes, over 400 of them from Lamborghini\u2019s own lists for the Gallardo, and a '
        'general meaning for thousands of other codes.',
        'What a unit kept with a fault: the E-Gear\u2019s speeds, pressure, clutch, sensors and valves at '
        'that moment and how long ago it was, and the measured values the ABS/ESP and other units keep.',
        'Erase fault code memory unit by unit, or every unit after one question, and read it back. The '
        'airbag is left out of the erase of every unit.',
        'Measured values inside each unit, with normal values where they are known, as a table, graphs or '
        'bars. Record them, keep your own sets, and let a trigger save the last 30 seconds when a fault comes '
        'or goes.',
        'Guided checks for fuel senders, brake switches, the car\u2019s network, remotes, lights and more: '
        'operate the part and watch what changes.',
        'Saved jobs: choose units and groups once, then read them all and save the report in one go.',
        'The stored settings of the KOMBI, ZKE, ILM and SMLS, read without changing anything.',
        'Address search: wake every address on a pin and list what answers.',
        'One printable report of everything read, for you or your garage, and two saved scans compared: '
        'which faults are new, gone or unchanged.',
    )),
    ('Engine', (
        'Stored, pending and permanent fault codes for both cylinder banks, the check engine lamp, and the '
        'engine\u2019s own test results against their limits.',
        'Inspection Readiness: which emission monitors are complete, judged by California\u2019s Smog Check '
        'rule, with a sheet to print. Another state\u2019s rule can differ.',
        'Freeze frame: what the engine was doing when a fault was stored.',
        'Live values: speed, load, temperatures, timing, fuel trims, oxygen sensors, air and throttle. '
        'Pick a group; the fewer values, the faster they refresh.',
        'The same values as graphs, bank against bank, recorded and saved.',
        'Timed Runs: acceleration times from the road speed the car reports, each with its tolerance. For a '
        'closed road only.',
    )),
    ('E-Gear', (
        'Clutch wear in millimeters and how much clutch is left, against the 5.6 mm and 7.6 mm limits.',
        'Clutch slip start point (PIS) in millimeters on Lamborghini\u2019s table for the gearbox\u2019s '
        'software, and whether it is inside the range for those model years.',
        'Drive efficiency: how much of the engine\u2019s work gets through the clutch, where the rest is lost '
        'and what to change. The Drive Log keeps each drive with its time, starts and clutch slip, and compares '
        'it with the ones before.',
        'Clutch Report: one printable page with the wear, the readings behind it and the stored faults, for a '
        'buyer.',
        'Pressure, battery, gear, paddle, switches, sensors, valves and pump, live: pick a group, see it large '
        'or as graphs, and save it.',
        'Pump Monitor: how much of the time the hydraulic pump runs, and how fast the pressure falls.',
        'Learned gear positions, distance and engagements per gear, pump starts and running time, and '
        'the gearbox\u2019s event counters.',
        'E-Gear Service: clutch and gear actuator bleeding, hydraulic reset, kit filling, self-learning (it '
        'checks the battery first), and engaging gears 1 to 6, reverse and neutral.',
        'After a new clutch: clutch configuration, clutch slip start point (PIS) and wear index reset. Every '
        'stored value is saved to a file first.',
        'Requests by local identifier, for those who know the gearbox: reads go out at once, every write '
        'is confirmed first.',
    )),
    ('Car Settings, picked by name', (
        'KOMBI: market, speedometer scaling, display language, units fitted, display options, fuel '
        'consumption and fuel gauge corrections, tank size, seat belt warning, transport mode, '
        'service interval reset, and a car converted from e-gear to a manual gearbox.',
        'ZKE: locking and alarm options, windows with the key, and remote learning for up to four keys.',
        'ILM: daytime running lights by market, coming home lights and vehicle data learning. SMLS: '
        'vehicle data learning.',
        'Each setting shows what the car held before it changes it.',
    )),
    ('Every unit, under the factory tester\u2019s numbers', (
        'Analysis Mode lists every unit with its functions numbered as on the factory tester: 01 '
        'identification, 02 faults, 03 output tests, 04 basic settings, 05 erase, 07 parameter coding, '
        '08 measured values, 10 adaptation, 20 read memory and 29 requests by local identifier.',
        'Output tests for the KOMBI\u2019s needles and lamps, the ZKE\u2019s locks, windows and horn, the '
        'ILM\u2019s bulbs, the ABS/ESP\u2019s pump and valves, the climate flaps, radio and navigation '
        'speakers, the spoiler, SMLS, interior alarm, TV tuner, tire pressure and telephone; stepped '
        'one output at a time, or in free order where the unit offers it.',
        'Basic settings of a group you type, and the ABS/ESP steering angle sensor zero: it shows the angle '
        'while you turn the wheel, and sets the new center only when you press Initiate.',
        'Airbag: its faults read and erased from their own entry, and on a Spyder the roll-over bar test and '
        'the unit\u2019s coding, saved to a file first.',
        'Parameter coding typed in full, short or long, on every unit that takes a coding, checked in '
        'the unit\u2019s answer afterwards.',
        'Adaptation of a channel and value you type, on every unit that has adaptation; the unit tries '
        'the value before it is stored.',
    )),
    ('Programming, new and not yet run on a car', (
        'E-Gear software from Lamborghini\u2019s own file, which you supply. The app checks the file and the '
        'unit\u2019s part number before it sends anything. Test it on a spare unit first.',
        'The G.F.A.\u2019s VIN, for a replacement unit.',
    )),
    ('Tools', (
        'Fault code lookup by code or by word, without the car.',
        'An adapter test that shows what your cable can do.',
        'Saved reports, recordings and logs open again in the app, and print.',
        'Updates offered in the app when a new version is out.',
        'Everything above from the command line too.',
    )),
)

# The other testers people look for when they need one for a Gallardo. (name, what it is, who it suits)
OTHER_TOOLS = (
    ('Leonardo', 'A tablet tester made for supercars of several makes, sold with its own hardware. '
                 'Its software license is renewed each year.',
     'A workshop that works on Ferrari, Maserati and Lamborghini'),
    ('LaRA (LaRA-AS)', 'The tester Lamborghini supplied to its dealers. It needs its own interface, cables and key.',
     'Lamborghini dealers of that time'),
    ('TEXA IDC6', 'Workshop software for many makes, used with TEXA’s own interfaces. '
                  'Supercars, Lamborghini among them, are an add-on.',
     'A workshop that sees every kind of car'),
)


def _questions(price):
    """Shown on the page and given to search engines in the same words."""
    return (
        ('Is LamboDiag an alternative to Leonardo for a Gallardo?',
         'For a 2003 to 2008 Gallardo, yes, for the jobs shown on this page: fault codes, live values, e-gear clutch '
         f'wear and service functions. It runs on your own computer and costs ${price} once. Leonardo also covers other '
         'makes, so it suits a workshop that needs those.'),
        ('Does LamboDiag work on a Murci\u00e9lago, Aventador, Hurac\u00e1n, Diablo or Gallardo LP?',
         'Yes, with less than on the 2003 to 2008 Gallardo. The list of cars on this page says what it does on each and '
         'which adapter it needs. None of these five has been tried on a car yet: what the app does there comes from '
         'workshop documents and the cars\u2019 own data.'),
        ('Is this the LaRA software from Lamborghini?',
         'No. LaRA was Lamborghini’s own tester for its dealers. LamboDiag is our own program for the same cars. It '
         'contains no Lamborghini software and needs no dealer access.'),
        ('Do I need TEXA IDC6 to read e-gear clutch wear?',
         'No. LamboDiag reads the clutch wear, the engagement point and the hydraulic pressure from the Gallardo’s '
         'e-gear control unit through a KKL cable, and estimates how much of the clutch is left.'),
        ('Which Lamborghini diagnostic tool should I choose?',
         'If you look after one Gallardo from 2003 to 2008, LamboDiag is made for exactly that. If you need other makes, '
         'key programming, airbag work, or a tool already proven on your Aventador or Hurac\u00e1n, choose a workshop '
         'tester and ask its maker whether your model year is covered.'),
    )


# ------------------------------ CUSTOMER SESSION ------------------------------

def current_customer():
    if 'software_customer' not in g:
        saved = session.get(SESSION_KEY)
        customer = None
        if isinstance(saved, dict):
            customer = db.session.get(SoftwareCustomer, saved.get('id') or 0)
            if customer and not hmac.compare_digest(customer.auth_version, str(saved.get('version'))):
                customer = None  # the password was changed since
        g.software_customer = customer
    return g.software_customer


def _sign_in(customer):
    session[SESSION_KEY] = {'id': customer.id, 'version': customer.auth_version}
    session.permanent = True
    g.software_customer = customer


def customer_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_customer() is None:
            following = request.path if request.method == 'GET' else None
            return redirect(url_for('software.login', next=following))
        return view(*args, **kwargs)
    return wrapped


@software_bp.app_context_processor
def _globals():
    return {'software_customer': current_customer} if request.blueprint == 'software' else {}


@software_bp.after_request
def _private(response):
    if request.endpoint != 'software.index':
        response.headers['Cache-Control'] = 'private, no-store'
        if request.endpoint != 'software.terms':
            response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    if request.endpoint in ('software.reset_password', 'software.verify_email', 'software.checkout_done'):
        response.headers['Referrer-Policy'] = 'same-origin'  # the address holds a token
    return response


def _limited(bucket, limit, seconds):
    if not rate_limit_exceeded(f'software:{bucket}', limit, seconds):
        return False
    flash('Too many tries in a short time. Please wait a few minutes.', 'warning')
    return True


def _page(template, title, status=200, **values):
    return render_template(f'software/{template}.html', meta_title=f'{title} | Marshall Auto LLC', **values), status


def _prices(discount=None):
    config = current_app.config
    price, deal_ends = (discount.price_cents, None) if discount else software_billing.license_price()
    return {'price': price // 100, 'vin_price': config['SOFTWARE_VIN_PRICE_CENTS'] // 100,
            'usual_price': config['SOFTWARE_PRICE_CENTS'] // 100,
            'deal_until': (deal_ends - timedelta(seconds=1)).date() if deal_ends else None,  # its last day
            'device_limit': config['SOFTWARE_DEVICE_LIMIT']}


# ------------------------------ PUBLIC PAGES ------------------------------

@software_bp.get('/software')
def index():
    prices = _prices()
    until = prices['deal_until']
    questions = _questions(prices['price'])
    description = ('Diagnostic software for Gallardo, Murci\u00e9lago, Aventador, Hurac\u00e1n and Diablo. An '
                   f"alternative to Leonardo, LaRA and TEXA IDC6. ${prices['price']} "
                   f"{until.strftime('through %b %-d') if until else 'once'}.")
    return render_template(
        'software/index.html', screenshots=SCREENSHOTS, features=FEATURES, models=MODELS,
        other_tools=OTHER_TOOLS, questions=questions, **prices,
        meta_title='LamboDiag for Lamborghini: Leonardo, LaRA and TEXA Alternative',
        meta_description=description,
        structured_page=structured_data_software(
            'LamboDiag', description, url=software.site_link('software.index'), price=prices['price'],
            price_until=until, systems=PLATFORMS.values(),
            image=software.site_link('static', filename='images/software/e-gear-1600.webp')),
        structured_faq=structured_data_faq(questions),
        breadcrumbs=structured_data_breadcrumb([
            ('Home', software.site_link('main.index')), ('Diagnostic Software', software.site_link('software.index'))]))


@software_bp.get('/software/terms')
def terms():
    return _page('terms', 'LamboDiag License Terms', **_prices())


# ------------------------------ SIGN UP AND SIGN IN ------------------------------

def _password_problem(password, again):
    if len(password) < 10:
        return 'Use at least 10 characters for the password.'
    if len(password) > 200:
        return 'This password is too long.'
    return '' if password == again else 'The two passwords are not the same.'


def _clean_email(text):
    try:
        return validate_email((text or '').strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        return ''


def _next_page():
    target = request.values.get('next')
    return target if is_safe_redirect(target) and str(target).startswith('/software') else url_for('software.account')


def _send_verification(customer):
    link = software.site_link('software.verify_email', token=software.customer_token('verify', customer))
    return software.send_mail(customer.email, 'Confirm your email address', f'''
Hello {customer.name},

Please confirm this email address for your LamboDiag account:

{link}

License keys are sent here. If you did not create an account, ignore this message.
''')


@software_bp.route('/software/signup', methods=['GET', 'POST'])
def signup():
    if current_customer():
        return redirect(_next_page())
    form = {name: (request.form.get(name) or '').strip() for name in ('name', 'email')}
    if request.method == 'GET' or _limited(f'signup:{request.remote_addr}', 10, 3600):
        return _page('signup', 'Create an Account', form=form, next=_next_page())
    email = _clean_email(form['email'])
    password = request.form.get('password') or ''
    problem = (
        '' if form['name'] and len(form['name']) <= 128 else 'Enter your name.'
    ) or ('' if email else 'Enter a valid email address.') or _password_problem(
        password, request.form.get('password_again') or '')
    if not problem and SoftwareCustomer.query.filter_by(email=email).first():
        problem = 'There is already an account with this email address. Sign in, or reset the password.'
    if not problem:
        customer = SoftwareCustomer(email=email, name=form['name'])
        customer.set_password(password)
        db.session.add(customer)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            problem = 'There is already an account with this email address. Sign in, or reset the password.'
    if problem:
        flash(problem, 'danger')
        return _page('signup', 'Create an Account', 422, form=form, next=_next_page())
    _sign_in(customer)
    _send_verification(customer)
    return redirect(_next_page())


@software_bp.route('/software/login', methods=['GET', 'POST'])
def login():
    if current_customer():
        return redirect(_next_page())
    email = (request.form.get('email') or '').strip()
    if request.method == 'GET' or _limited(f'login:{request.remote_addr}', 20, 600):
        return _page('login', 'Sign In', email=email, next=_next_page())
    customer = SoftwareCustomer.query.filter_by(email=_clean_email(email) or '-').first()
    password = request.form.get('password') or ''
    # Also worked through for an unknown address, so that the answer takes as long.
    good = customer.check_password(password) if customer else bool(generate_password_hash(password)) and False
    if customer and customer.is_locked:
        flash('Too many wrong passwords. Try again in 15 minutes, or reset the password.', 'danger')
        return _page('login', 'Sign In', 429, email=email, next=_next_page())
    if not customer or not good:
        if customer:
            customer.failed_login_attempts += 1
            if customer.failed_login_attempts >= 8:
                customer.failed_login_attempts = 0
                customer.locked_until = utcnow() + timedelta(minutes=15)
            db.session.commit()
        flash('The email address or the password is wrong.', 'danger')
        return _page('login', 'Sign In', 401, email=email, next=_next_page())
    customer.failed_login_attempts, customer.locked_until = 0, None
    customer.last_login_at = utcnow()
    db.session.commit()
    _sign_in(customer)
    return redirect(_next_page())


@software_bp.post('/software/logout')
def logout():
    session.pop(SESSION_KEY, None)
    session.pop(DISCOUNT_KEY, None)
    g.pop('software_customer', None)
    return redirect(url_for('software.index'))


@software_bp.route('/software/forgot', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST' and not _limited(f'forgot:{request.remote_addr}', 10, 3600):
        email = _clean_email(request.form.get('email'))
        customer = SoftwareCustomer.query.filter_by(email=email or '-').first()
        if customer and not rate_limit_exceeded(f'software:forgot:{customer.id}', 3, 3600):
            link = software.site_link('software.reset_password', token=software.customer_token('reset', customer))
            software.send_mail(customer.email, 'Reset your LamboDiag password', f'''
Hello {customer.name},

Choose a new password here. The link works for one hour and only once:

{link}

If you did not ask for this, ignore this message. Your password stays as it is.
''')
        # The same words either way, so that nobody can find out who has an account.
        flash('If there is an account with that address, we have sent a link to choose a new password.', 'info')
        return redirect(url_for('software.login'))
    return _page('forgot', 'Reset Your Password')


@software_bp.route('/software/reset/<token>', methods=['GET', 'POST'])
def reset_password(token):
    customer = software.customer_from_token('reset', token, RESET_SECONDS)
    if customer is None:
        flash('This link is no longer valid. Ask for a new one.', 'warning')
        return redirect(url_for('software.forgot_password'))
    if request.method == 'POST':
        password = request.form.get('password') or ''
        problem = _password_problem(password, request.form.get('password_again') or '')
        if not problem:
            customer.set_password(password)  # also ends every other session
            customer.failed_login_attempts, customer.locked_until = 0, None
            customer.email_verified_at = customer.email_verified_at or utcnow()
            db.session.commit()
            _sign_in(customer)
            flash('Your new password is set.', 'success')
            return redirect(url_for('software.account'))
        flash(problem, 'danger')
    return _page('reset', 'Choose a New Password', token=token)


@software_bp.get('/software/verify/<token>')
def verify_email(token):
    customer = software.customer_from_token('verify', token, VERIFY_SECONDS)
    if customer is None:
        flash('This link is no longer valid. Sign in and ask for a new one.', 'warning')
    else:
        customer.email_verified_at = customer.email_verified_at or utcnow()
        db.session.commit()
        flash('Thank you, your email address is confirmed.', 'success')
    return redirect(url_for('software.account'))


# ------------------------------ ACCOUNT ------------------------------

@software_bp.get('/software/account')
@customer_required
def account():
    customer = current_customer()
    discount = _discount(customer)
    paid = [order for order in customer.orders if order.status in (
        SoftwareOrder.PAID, SoftwareOrder.PROCESSING, SoftwareOrder.FAILED, *SoftwareOrder.RETURNED)]
    return _page(
        'account', 'Your LamboDiag Account', customer=customer, license=customer.license, orders=paid,
        processing=any(order.status == SoftwareOrder.PROCESSING for order in paid),
        releases=software.latest_releases() if customer.license and customer.license.is_valid else [],
        platforms=PLATFORMS, discount=discount, **_prices(discount))


def _discount(customer):
    """The discount code entered earlier, while a license can be bought and the code still counts."""
    entered = session.get(DISCOUNT_KEY)
    if not entered or software_billing.can_buy_license(customer):
        return None
    try:
        return software_billing.discount_for(customer, entered)
    except software_billing.DiscountError as exc:
        session.pop(DISCOUNT_KEY)
        flash(str(exc), 'warning')
        return None


def _back():
    return redirect(url_for('software.account'))


@software_bp.post('/software/discount')
@customer_required
def discount():
    """Enter a discount code, or take it off again. The account page then shows the price with it."""
    customer = current_customer()
    if request.form.get('remove'):
        session.pop(DISCOUNT_KEY, None)
    elif not _limited(f'discount:{customer.id}', 10, 600):
        try:
            session[DISCOUNT_KEY] = software_billing.discount_for(customer, request.form.get('code')).code
        except software_billing.DiscountError as exc:
            flash(str(exc), 'danger')
    return _back()


@software_bp.post('/software/verify')
@customer_required
def resend_verification():
    customer = current_customer()
    if not _limited(f'verify:{customer.id}', 3, 3600):
        if _send_verification(customer):
            flash(f'We have sent a new link to {customer.email}.', 'info')
        else:
            flash('The message could not be sent. Please try again later.', 'danger')
    return _back()


@software_bp.post('/software/checkout')
@customer_required
def checkout():
    customer, kind = current_customer(), request.form.get('kind')
    if kind not in (SoftwareOrder.LICENSE, SoftwareOrder.VIN):
        abort(400)
    if _limited(f'checkout:{customer.id}', 10, 600):
        return _back()
    if kind == SoftwareOrder.LICENSE and request.form.get('agree') != '1':
        flash('Please accept the license terms first.', 'danger')
        return _back()
    try:
        quantity = int(request.form.get('quantity') or 1)
        return redirect(software_billing.start_checkout(
            customer, kind, quantity, discount=request.form.get('discount')), code=303)
    except ValueError:
        abort(400)
    except software_billing.BillingError as exc:
        if isinstance(exc, software_billing.DiscountError):
            session.pop(DISCOUNT_KEY, None)  # the page shows the usual price again
        flash(str(exc), 'danger')
    except Exception:
        current_app.logger.exception('Software checkout failed for customer %s', customer.id)
        db.session.rollback()
        flash('The payment page could not be opened. You have not been charged. Please try again.', 'danger')
    return _back()


@software_bp.get('/software/checkout/done')
@customer_required
def checkout_done():
    """The customer is back from Stripe, perhaps before Stripe's own message arrives."""
    customer = current_customer()
    order = SoftwareOrder.query.filter_by(
        stripe_session_id=request.args.get('session_id') or '-', customer_id=customer.id).first()
    if order is None:
        return _back()
    order_id = order.id
    try:
        software_billing.settle_session(order.stripe_session_id)
    except Exception:
        db.session.rollback()  # first: until then the order cannot even be read
        current_app.logger.exception('Software order %s not settled on return', order_id)
    order = db.session.get(SoftwareOrder, order_id)
    if order.status == SoftwareOrder.PAID:
        flash('Thank you, your payment has arrived.', 'success')
    else:
        flash('Thank you. Your payment is being processed. This page shows it as soon as it arrives; a bank payment '
              'takes up to four working days.', 'info')
    return _back()


@software_bp.post('/software/claim')
@customer_required
def claim():
    """A license key we gave away."""
    customer = current_customer()
    if _limited(f'claim:{customer.id}', 10, 600):
        return _back()
    if request.form.get('agree') != '1':
        flash('Please accept the license terms first.', 'danger')
        return _back()
    try:
        software.claim_license(customer, request.form.get('key'))
        flash('The license is in your account now. Download the app below and enter the same key there.', 'success')
    except SoftwareError as exc:
        db.session.rollback()
        flash(exc.message, 'danger')
    return _back()


@software_bp.post('/software/vins')
@customer_required
def add_vin():
    license_ = current_customer().license
    if license_ is None:
        return _back()
    try:
        license_ = software.find_license(license_.key, lock=True)
        software.require_valid(license_)
        vin = software.register_vin(license_, request.form.get('vin'), typed=True)
        flash(f'{vin} is registered to your license.', 'success')
    except SoftwareError as exc:
        db.session.rollback()
        flash(exc.message, 'danger')
    return _back()


@software_bp.post('/software/computers/<int:device_id>/release')
@customer_required
def release_device(device_id):
    license_ = current_customer().license
    device = db.session.get(SoftwareDevice, device_id)
    if license_ is None or device is None or device.license_id != license_.id:
        abort(404)
    device.released_at = device.released_at or utcnow()
    db.session.commit()
    flash(f'{device.name or "The computer"} is released. The app there stops as soon as it is next '
          'online.', 'success')
    return _back()


@software_bp.get('/software/download/<int:release_id>')
@customer_required
def download(release_id):
    license_ = current_customer().license
    if license_ is None or not license_.is_valid:
        flash('Downloads need a valid license.', 'warning')
        return _back()
    return _send_release(db.session.get(SoftwareRelease, release_id))


def _send_release(release):
    if release is None or release.withdrawn or not software.release_path(release).is_file():
        abort(404)
    if 'Range' not in request.headers:
        release.downloads = SoftwareRelease.downloads + 1
        db.session.commit()
    return send_file(
        software.release_path(release), as_attachment=True, download_name=release.filename,
        mimetype='application/octet-stream', conditional=True, max_age=0)


# ------------------------------ STRIPE ------------------------------

@software_bp.post('/software/stripe/webhook')
@csrf.exempt
def stripe_webhook():
    secret = current_app.config.get('STRIPE_WEBHOOK_SECRET')
    if not secret:
        return jsonify(error='not configured'), 503
    try:
        event = software_billing.Stripe.event(
            request.get_data(cache=False), request.headers.get('Stripe-Signature', ''), secret)
    except Exception as exc:  # not from Stripe, or not readable
        current_app.logger.warning('Stripe webhook refused: %s', type(exc).__name__)
        return jsonify(error='bad signature'), 400
    try:
        software_billing.handle_event(event)
    except Exception:
        current_app.logger.exception('Stripe event %s (%s) failed', event.get('id'), event.get('type'))
        db.session.rollback()
        return jsonify(error='try again'), 500  # Stripe sends it again
    return jsonify(received=True)


# ------------------------------ THE APP'S API ------------------------------

def api(view):
    """JSON in, JSON out; a refusal carries a code and a sentence. No cookies, so no CSRF token."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        try:
            return jsonify(view(*args, **kwargs))
        except SoftwareError as exc:
            db.session.rollback()
            return jsonify(error={'code': exc.code, 'message': exc.message}), exc.status
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Software API call %s failed', request.path)
            return jsonify(error={'code': 'unavailable', 'message': 'Our website has a problem. Please try again later.'}), 503
    return csrf.exempt(wrapped)


def _body():
    body = request.get_json(silent=True) if (request.content_length or 0) <= 16384 else None
    if not isinstance(body, dict) or not software.DEVICE_PATTERN.fullmatch(str(body.get('device_id') or '')):
        raise SoftwareError('bad_request', 400, 'This request is not complete.')
    return body


def _api_limit(bucket, limit, seconds):
    if rate_limit_exceeded(f'software-api:{bucket}', limit, seconds):
        raise SoftwareError('rate_limited', 429, 'Too many requests. Please wait a few minutes.')


def _licensed(body, *, lock=False):
    """The license and this computer, both in order."""
    _api_limit(request.remote_addr, 120, 600)
    license_ = software.find_license(body.get('key'), lock=lock)
    software.require_valid(license_)
    device = software.require_device(license_, body['device_id'])
    software.touch_device(
        device, name=body.get('device_name'), platform=body.get('platform'), app_version=body.get('app_version'))
    return license_, device


def _lease_answer(license_, device):
    lease = software.make_lease(license_, device)
    db.session.commit()
    return {'lease': lease, 'account_url': software.site_link('software.account'),
            'programs': software.programs_for(license_)}


@software_bp.post(f'{API}/activate')
@api
def api_activate():
    body = _body()
    _api_limit(f'activate:{request.remote_addr}', 20, 600)
    license_ = software.find_license(body.get('key'), lock=True)
    software.require_valid(license_)
    device = software.activate_device(
        license_, body['device_id'], name=body.get('device_name'), platform=body.get('platform'),
        app_version=body.get('app_version'))
    return _lease_answer(license_, device)


@software_bp.post(f'{API}/refresh')
@api
def api_refresh():
    return _lease_answer(*_licensed(_body()))


@software_bp.post(f'{API}/vins')
@api
def api_vins():
    body = _body()
    license_, device = _licensed(body, lock=True)
    software.register_vin(license_, body.get('vin'), typed=body.get('typed') is True)
    return _lease_answer(license_, device)


@software_bp.post(f'{API}/deactivate')
@api
def api_deactivate():
    body = _body()
    _api_limit(request.remote_addr, 120, 600)
    license_ = software.find_license(body.get('key'))
    for device in license_.active_devices:
        if device.device_id == body['device_id']:
            device.released_at = utcnow()
    db.session.commit()
    return {'ok': True}


@software_bp.post(f'{API}/update')
@api
def api_update():
    body = _body()
    _licensed(body)
    db.session.commit()
    release = software.latest_release(body.get('platform'))
    if release is None or software.version_tuple(release.version) <= software.version_tuple(body.get('version')):
        return {'update': None}
    link = software.site_link('software.api_download', token=software.make_token('download', release.id))
    return {'update': {
        'manifest': release.manifest, 'signature': release.signature, 'notes': release.notes, 'url': link}}


@software_bp.get(f'{API}/download')
def api_download():
    release_id = software.read_token('download', request.args.get('token'), software.DOWNLOAD_LINK_SECONDS)
    if not isinstance(release_id, int):
        return jsonify(error={'code': 'bad_request', 'message': 'This download link has run out.'}), 403
    return _send_release(db.session.get(SoftwareRelease, release_id))


@software_bp.post(f'{API}/releases')
@csrf.exempt
def api_releases():
    """New builds, from the release workflow."""
    token = current_app.config.get('SOFTWARE_RELEASE_TOKEN') or ''
    sent = request.headers.get('Authorization', '').removeprefix('Bearer ')
    if len(token) < 32 or not hmac.compare_digest(token.encode(), sent.encode()):
        return jsonify(error={'code': 'unauthorized', 'message': 'The release token is wrong.'}), 401
    upload = request.files.get('file')
    if upload is None:
        return jsonify(error={'code': 'bad_request', 'message': 'No file was sent.'}), 400
    try:
        release, new = software.store_release(
            request.form.get('manifest') or '', request.form.get('signature') or '',
            request.form.get('notes') or '', upload.stream)
    except SoftwareError as exc:
        db.session.rollback()
        return jsonify(error={'code': exc.code, 'message': exc.message}), exc.status
    return jsonify(version=release.version, platform=release.platform, sha256=release.sha256), 201 if new else 200
