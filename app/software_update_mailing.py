"""One email to everyone who has bought LamboDiag: version 0.8.0 is out, and what is new in it.

It goes out from an admin page beside the offer email (software_mailing.py) and in the same way, a batch at a time and
once to each buyer. It waits until the site has that version for every system, because the email says so. The words are
in here once, for the plain text and for the HTML.
"""
import re
import smtplib
import time
from itertools import count, repeat

import requests
from flask import current_app, render_template
from markupsafe import Markup, escape
from sqlalchemy import and_

from app.software import PLATFORMS, release_path, site_link, unsubscribe_link
from app.software_mailing import (
    BATCH, PAUSE, MailingError, mark_sent, new_mail, outreach_opt_outs, postal_address, sent_ids,
)
from app.software_models import SoftwareCustomer, SoftwareOrder, SoftwareRelease
from app.utils import deliver_email, mail_ready

VERSION = '0.8.0'
SENT_KEY = 'software_mail_update_0_8_0'
SUBJECT = 'LamboDiag 0.8.0 is here: ECU tuning for the 2004–2008 Gallardo'

# What it says, from top to bottom: (kind, words). In a list a pair is what stands out in front, and the rest.
# [words](page) is a link on our site: in the HTML the words lead there, in the plain text the address stands behind
# them if it says "address".
WORDS = (
    ('text', 'Hello,'),
    ('text', 'LamboDiag 0.8.0 is out, and it is our biggest update so far: you can now [tune the engine of a 2004–2008 '
             'Gallardo](pictures) from your own computer. The update is included in your license.'),
    ('heading', 'Live Tuning'),
    ('text', 'Change the maps of both engine units while the engine runs, on a dyno or a closed road, and the engine '
             'has them a moment later.'),
    ('list', (
        ('Maps.', 'Ignition, fuel, lambda, cams, throttle, idle and limits, one cell or a whole region at a time. A '
                  'dot shows where the engine is working, and every step can be undone.'),
        ('Dash.', 'Speed, lambda, spark, knock and temperatures in large numbers that turn yellow and red at your '
                  'limits.'),
        ('Dyno.', 'Power and torque of every pull, from your dyno or a flat, closed road, with the usual weather '
                  'corrections. Lay runs over each other and print a report.'),
        ('Auto-Tune.', 'Works out the fuel map from the measured mixture, and on 2006 to 2008 cars the spark from '
                       'knock.'),
        ('Self-Tune.', 'An option that corrects the fuel by itself while you drive. It never advances the spark.'),
        ('Trims and tests.', 'Spark and fuel for a bank or a single cylinder, and step-by-step tests that find the '
                             'best torque.'),
        ('Limits.', 'The engine units themselves watch for a lean mixture, high temperatures, low oil pressure and, on '
                    '2006 to 2008 cars, knock. One key brings the original maps back. When you switch the ignition '
                    'off, your changes are gone from the car, unless you put your tune in for good.'),
    )),
    ('heading', 'Engine ECU Programming now writes'),
    ('list', (
        ('', 'Both engine units, and the G.F.A. of 2006 to 2008 cars: flash files, tuned files and your own backups. '
             'The app saves a backup first and compares every byte afterwards. If a write is interrupted, you can '
             'finish it.'),
        ('', 'Our own engine programs come with the app. They do the work of Lamborghini’s program with mistakes of it '
             'put right, and your car keeps its own maps. Live Tuning needs them in both engine units.'),
    )),
    ('text', 'You need a vLinker FS USB, a lead to connector 279 with a switch in its service line, and a battery '
             'charger. The app shows how it is wired.'),
    ('warning', 'Please read this before you start'),
    ('warnings', (
        ('', 'We have written both engine units of our own 2007 Spyder and driven it with Live Tuning for one evening. '
             'The newest correction in that program, the other model years, the dyno part and writing a G.F.A. have '
             'been tested on simulated units only, and in no car yet.'),
        ('', 'If writing a G.F.A. goes wrong, the car does not start until the write is finished.'),
        ('', 'A wrong map can destroy an engine within seconds. Keep the limits on, make small steps, and have '
             'somebody beside you who has tuned before.'),
        ('', 'Save a backup of every unit first, and keep it.'),
    )),
    ('heading', 'How to get it'),
    ('steps', (
        ('', 'Open LamboDiag with the computer online. It offers you the update. You can also download it from [your '
             'account page](account address).'),
        ('', 'On Windows, run LamboDiag as administrator, or the update cannot install itself.'),
        ('', 'Open License and press Check again once. That brings the keys for the new programs.'),
    )),
    ('text', 'You own another Lamborghini? The update is for you too, but Live Tuning and writing the engine units are '
             'for the 2004–2008 Gallardo.'),
    ('text', 'Questions? Just reply to this email.'),
)


LINK = re.compile(r'\[([^]]+)\]\((\w+)( address)?\)')


# ------------------------------ WHO GETS IT ------------------------------

def _holders():
    """Accounts with a confirmed address and a license that counts today: not withdrawn, not refunded, not over."""
    customers = SoftwareCustomer.query.filter(
        SoftwareCustomer.email_verified_at.is_not(None), SoftwareCustomer.license.has()
    ).order_by(SoftwareCustomer.id).all()
    return [customer for customer in customers if customer.license.is_valid]


def _paid():
    """The accounts that have paid for a license and not had their money back."""
    return {customer_id for (customer_id,) in SoftwareOrder.query.with_entities(SoftwareOrder.customer_id).filter(
        and_(SoftwareOrder.kind == SoftwareOrder.LICENSE, SoftwareOrder.status == SoftwareOrder.PAID))}


def recipients():
    """Buyers that have not had this email and did not ask for no more email, here or on the dealership's list."""
    paid, opted_out, done = _paid(), outreach_opt_outs(), sent_ids(SENT_KEY)
    return [customer for customer in _holders()
            if customer.id in paid and customer.id not in done and customer.email_opted_out_at is None
            and customer.email.strip().lower() not in opted_out]


def left_out():
    """How many accounts have a license that nobody paid for, and how many buyers want no email."""
    paid, opted_out, holders = _paid(), outreach_opt_outs(), _holders()
    return (sum(customer.id not in paid for customer in holders),
            sum(customer.id in paid and (customer.email_opted_out_at is not None
                                         or customer.email.strip().lower() in opted_out) for customer in holders))


# ------------------------------ WHEN IT MAY GO ------------------------------

def missing_systems():
    """The systems that a customer cannot get this version for from the site."""
    there = {release.platform for release in SoftwareRelease.query.filter_by(version=VERSION, withdrawn=False)
             if release_path(release).is_file()}
    return [name for platform, name in PLATFORMS.items() if platform not in there]


def can_send():
    """None when the email may go to the buyers now, else why not."""
    if not mail_ready():
        return 'Email is not set up on this site, so nothing can be sent.'
    if missing := missing_systems():
        return (f'The email says that version {VERSION} is out, and the site does not have it yet for '
                f"{', '.join(missing)}. It can go once it is there for every system.")
    return None


# ------------------------------ THE EMAIL ------------------------------

def _address_of(page):
    return {'account': site_link('software.account'),
            'pictures': f"{site_link('software.index')}#pictures-live-tuning"}[page]


def _plain(words):
    return LINK.sub(lambda found: f'{found[1]} ({_address_of(found[2])})' if found[3] else found[1], words)


def _html(words):
    out, at = Markup(), 0
    for found in LINK.finditer(words):
        out += escape(words[at:found.start()]) + Markup('<a href="{}" style="color:#142238;">{}</a>').format(
            _address_of(found[2]), found[1])
        at = found.end()
    return out + escape(words[at:])


def text_body(stop_link):
    config, parts = current_app.config, []
    for kind, words in WORDS:
        if kind == 'text':
            parts.append(_plain(words))
        elif kind in ('heading', 'warning'):
            parts.append(f"{words}\n{'-' * len(words)}")
        else:
            marks = (f'{number}. ' for number in count(1)) if kind == 'steps' else repeat('- ')
            parts.append('\n'.join(
                mark + ' '.join(filter(None, (first, _plain(rest)))) for mark, (first, rest) in zip(marks, words)))
    parts += [f"{config['BUSINESS_NAME']}\n{postal_address()}\n{config['SITE_URL']}",
              f"Don't want emails like this from us? Unsubscribe here: {stop_link}"]
    return '\n\n'.join(parts) + '\n'


def html_body(stop_link):
    return render_template('software/update_email.html', subject=SUBJECT, words=WORDS, linked=_html,
                           address=postal_address(), stop_link=stop_link).lstrip()


def message(to, stop_link):
    mail = new_mail(to, SUBJECT, stop_link)
    mail.set_content(text_body(stop_link))
    mail.add_alternative(html_body(stop_link), subtype='html')
    return mail


# ------------------------------ SENDING ------------------------------

def send_to_us():
    """The email as the buyers get it, to our own address. Its link to unsubscribe belongs to nobody."""
    if not mail_ready():
        raise MailingError('Email is not set up on this site, so nothing can be sent.')
    us = current_app.config['BUSINESS_EMAIL']
    try:
        deliver_email(message(us, site_link('software.unsubscribe', token='example')))
    except (OSError, smtplib.SMTPException) as exc:
        current_app.logger.error('Software update email to ourselves failed: %s', exc)
        raise MailingError(f'The email to {us} was not accepted: {exc}') from exc
    return us


def send_batch():
    """Send the next batch. Returns how many went, the addresses that were refused, those without an answer, and how
    many are still to go.

    Each account is marked before its email goes and unmarked only if it was refused. So whatever breaks off a run,
    the next press goes on behind it, and nobody gets the email twice.
    """
    why_not = can_send()
    if why_not:
        raise MailingError(why_not)
    sent, failed, unsure = 0, [], []
    for customer in recipients()[:BATCH]:
        if customer.id in sent_ids(SENT_KEY):  # somebody else has pressed the button too
            continue
        mark_sent(customer.id, SENT_KEY)
        try:
            deliver_email(message(customer.email, unsubscribe_link(customer)))
        except (OSError, smtplib.SMTPException) as exc:
            current_app.logger.error('Software update email to account %s failed: %s', customer.id, exc)
            if isinstance(exc, (requests.ReadTimeout, TimeoutError)):  # it was handed over, and no answer came
                unsure.append(customer.email)
                continue
            mark_sent(customer.id, SENT_KEY, sent=False)
            failed.append(customer.email)
            continue
        sent += 1
        time.sleep(PAUSE)
    return sent, failed, unsure, len(recipients())
