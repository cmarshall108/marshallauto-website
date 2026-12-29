# Marshall Auto LLC Website

A complete, SEO-optimized used car dealership website built with Python and Flask. Includes a public-facing inventory system, vehicle detail pages, financing and contact forms, and a secure admin panel for managing vehicles, service records, and CarFax reports.

## Features

- **Public Website**
  - Responsive Bootstrap 5 storefront in the logo's navy and orange, built around the out-the-door price
  - Home page with featured inventory and search
  - Inventory listing with filters (make, body style, price, mileage, search)
  - Plain-English search ("sedan under 10k") with live suggestions, parsed locally by `app/smart_search.py`, and inventory filters that update without a page reload
  - Coming Soon showcase for teaser vehicles, with contact links for availability updates
  - Vehicle detail pages with image gallery, specs, features, service history, and CarFax
  - Carvana-style photo highlight bubbles (features + condition notes) powered by a local OpenCV worker
  - Financing, sell-your-car, about, and contact pages
  - Online Lendmark financing application for an inventory vehicle, with current inventory mileage on the supplemental PDF, SSN format validation, application-level encryption at rest, and staff-only admin downloads
  - SEO: meta tags, Open Graph, JSON-LD (AutoDealer, Car, Article, FAQ, HowTo, ItemList, Breadcrumb), sitemap.xml, robots.txt
  - IndexNow pings on vehicle and blog publish/update/delete (set `INDEXNOW_KEY`; key file at `/<key>.txt`, with `/indexnow/<key>.txt` kept as a legacy alias)
  - Descriptive vehicle image `alt` text with year/make/model/color and local dealership context
  - LCP-oriented hero assets (WebP + JPEG preload) and compressed showroom images
  - Search-only VIN record pages for valid VINs in current and archived inventory, discoverable through sitemap.xml but omitted from site navigation
  - Local SEO landings for cities, makes, body styles, and rebuilt-title inventory
  - Stock-backed price and certified-pre-owned landing pages appear in the sitemap only when matching public inventory exists; inventory links to the available Sanford categories
  - Site analytics: GTM (preferred), GA4 fallback, Facebook Pixel, custom event layer

- **Admin Panel** (`/admin`)
  - Secure login with Flask-Login
  - Optional site-wide authenticator-app two-factor authentication, with single-use recovery codes
  - Add/edit/delete vehicles with image uploads
  - Print per-vehicle window sheets with QR codes linking to the public listing, without printing the price so sheets stay valid when the price changes
  - Per-vehicle rebuild cost tracker for acquisition, parts, labor, services, and other expenses, with private receipt-photo uploads (including phone camera capture) and projected/actual profit and margin calculations
  - Staff financials page with monthly profit, revenue, tax, acquisition, prep costs, cash expenses by category, margins, salesperson and make breakdowns, and unsold inventory capital
  - Mark available vehicles as Coming Soon to feature them without publishing sale pricing; clear the flag when ready to list
  - Private sold-vehicle records: actual amount received, payment method, sale notes, and buyer ID photos
  - Printable customer sale receipts. Sales tax is 3% of the entered OTD sale price, and the agreed vehicle price is that OTD amount minus the tax. Doc, warranty, and tags fees, down payment, trade allowance, calculated cash due, salesman, and as-is/title terms are included
  - Filled NC MVR-180 odometer and MVR-181 damage disclosure PDFs from an inventory vehicle. Staff review an overlay of the official blank, can change readings and checked boxes for that copy, then see the filled PDF. The odometer starts from the mileage saved on the vehicle. Blank DMV templates stay unchanged. Salvage titles are marked reconstructed unless staff specifically select otherwise. Signatures and unknown damage answers are left blank
  - Craigslist and public Facebook Marketplace import with local photos and scheduled source refreshes
  - VIN decode (NHTSA vPIC + EPA) to prefill vehicle specifications, MPG, and default safety features; NHTSA NCAP 5-star Safety Ratings (overall/front/side/rollover) matched by year/make/model and drivetrain; up to three independent EPA model-option requests run concurrently per lookup; optional conservative Grok estimates for missing data and free reuse of completed Grok photo annotations; resumable bulk backfill for existing inventory
  - Cascading typeahead suggestions for make/model/trim, colors, and features
  - “LOW MILES!” badge on inventory cards under 75,000 miles
  - Manage service records per vehicle
  - Upload and link CarFax PDF reports
  - View and manage customer leads (with UTM / click-ID attribution)
  - Monthly buyer activity report comparing recorded shopping signals, leads, and dated sales by month and across years
  - Sales Priorities board for oldest unread non-spam leads, available public listings added at least 60 days ago, and a paginated listing-quality checklist
  - First-party Live Chat inbox with automatic signed-in staff availability, cross-page toast alerts, and offline fallback
  - Edit site settings, SEO defaults, and analytics IDs
  - Facebook Page auto-post for new/updated vehicles + Marketplace paste draft (see below)

### Sales Priorities

The staff-only Sales Priorities page shows the 10 oldest unread, non-spam leads
and the 10 oldest public available listings added at least 60 days ago. Listing
age starts when the inventory record was created, not necessarily when it was
published. The checklist paginates public listings missing photos, a
description, body style, engine, or transmission. These are prompts for human
review, not proof of a missed follow-up or a recommendation to invent details.
The page does not send messages or add customer tracking.

### Hours and closures

**Admin → Hours and closures** (administrators only) sets weekly hours and dated
closures or special hours. Until someone saves, the site uses `BUSINESS_HOURS`
in `config.py`, including the later daylight saving closing time. Saved hours
feed the open status, the hours lists, the dealership structured data
(`openingHoursSpecification` and `specialOpeningHoursSpecification`), and the
weekday test-drive times, which are only offered while the lot is open.

Federal holidays, Christmas Eve, and New Year's Eve are suggestions only; staff
choose closed, special hours, or open as usual. The page warns about federal
holidays in the next 30 days that nobody has decided on. Migration
`v6d7e8f9a0b1` adds the two closures the owner confirmed, December 25, 2026 and
January 1, 2027, unless staff already saved something for those dates.

### Lead follow-up

Open a lead to call, text, or email the customer, see where the lead came from
and their other leads, and keep notes. Each lead has a stage (new, contacted,
appointment, won, lost), an optional follow-up time, and an assigned staff
member. Changes are recorded in the notes with the author. The leads list can be
searched and filtered, and shows overdue follow-ups first. All staff who can use
the leads list can do this. Leads from before this feature start as new, because
a read lead was not necessarily contacted. Nothing here sends messages.

### Shopper demand

**Admin → Shopper demand** groups website searches and filters from the last 30
or 90 days and compares them with current stock. It counts visits, not repeated
searches, and leaves out known bots. Words the search parser does not recognize
could be names or phone numbers, so they appear only after three separate visits
used them, and contact details are never shown. With fewer than 20 visits the
page says the data is too thin to act on.

### Search health

**Admin → Search health** lists fixable gaps in public listings (photos,
description, VIN, basic details, search title and description length, duplicates)
and a few site settings. It is a checklist, not a score or a ranking report.

### Monthly buyer activity

Admin → Analytics → Monthly buyer activity shows all-time monthly counts and
seasonal averages for website views, lot QR scans, contact clicks, other tracked
events, non-spam leads, and dated sales. These signals overlap and do not count
unique buyers. Months before each signal's first observation are unknown; seasonal
averages exclude that first month and the current partial month. Counts can miss
offline activity, blocked tracking, undated sales, and scans of older QR sheets.

### Local network scanner

The admin browser discovers and scans Bonjour/eSCL devices through a small
helper on the same computer. A browser cannot browse Bonjour, and the website
server is not on the shop network, so the helper starts at login instead of
being launched from a terminal. Install it once on each computer that uses
scanner features:

```bash
python3 scripts/install_local_printer_agent.py
```

Refresh the admin page after installing. The helper listens only on 127.0.0.1
and uses the first available port from 8765 through 8775. Make sure
Bonjour/mDNS traffic is allowed on the local network. It creates a private
per-install token in `~/.marshallauto/local-printer-agent.token` and only
accepts browser requests from the exact origin in `SITE_URL` (default:
`https://marshallautosanford.com`). For a different site origin or local
development, set `MARSHALL_AUTO_SCANNER_ALLOWED_ORIGINS` to a comma-separated
list of exact HTTP(S) origins, such as `http://localhost:5000`; do not use
wildcards.

### Local IAAI Buy Now finder

The optional `tools/iaai_buy_now_finder.py` utility opens a persistent local
Chrome/Chromium profile and uses the visible IAAI Vehicles → Search page. Sign
in and complete any MFA/CAPTCHA directly in the browser; if sign-in is needed,
the terminal waits while Chrome remains open, and continues after you return to
Vehicles → Search and press Enter. The utility does not read or store
credentials. It applies Auction Type → Buy Now, Seller Type →
Insurance, North Carolina/South Carolina/Virginia, odometer up to 79,999 miles,
and Buy Now price up to $1,999. It walks the result pages, sorts verified
listings by highest ACV first, and opens `iaai_buy_now_results.html` locally.
The browser profile is stored under `~/.iaai-buy-now-finder/`.

Install the optional browser automation dependency and its bundled browser:

```bash
python3 -m pip install -r tools/requirements-iaai.txt
python3 -m playwright install chromium
python3 tools/iaai_buy_now_finder.py
```

Use `--output /path/to/report.html` to choose a different report location.
Listings whose displayed Buy Now price or odometer cannot be verified are
excluded and counted in the report. Confirm current price, fees, title status,
and condition on IAAI before bidding.

CarFax PDFs linked from the admin list and edit pages use `/carfax/<report_id>/download`.
Authenticated admins can view reports for available or sold vehicles; public visitors
can only download reports for available vehicles.

### Coming Soon stock photos

Run `flask --app run.py generate-coming-soon-stock-photos` with `XAI_API_KEY`
configured to generate a Grok Imagine image for each distinct Coming Soon
configuration that has no uploaded photo. The prompt includes the vehicle's
year, make, model, trim, body style, exterior and interior colors, doors,
drivetrain, fuel type, engine, transmission, and listed equipment. Each
generated WebP is saved under `app/static/images/coming-soon-stock/` and reused
only when those details match. A change to color, trim, or other listed
details gets a new image. Existing generated images are never regenerated
unless `--force` is provided. No image-generation API is called while shoppers
browse the site. Saving a new vehicle or marking one Coming Soon generates its
image automatically after any uploaded vehicle photos are processed; CSV
imports do the same. Run the command above to generate missing images for
vehicles that were already marked Coming Soon. The deployment script also runs
this backfill after each successful deploy.

These are clearly labeled AI-generated reference images matching the listed
details, not photos of the specific vehicles. They are used only on Coming
Soon cards, never on inventory listings, vehicle details, or feeds.
Uploaded actual vehicle photos always take precedence. If an image has not yet
been generated, the existing placeholder and disclaimer are shown.

### Storefront visual theme

The customer-facing theme lives in `app/static/css/public.css`, loaded after the
shared `main.css` and scoped to `.public-site`. `vehicle.css` (vehicle page) and
`pages.css` (secondary pages) build on its tokens. Staff pages use the same
palette in `app/static/css/admin.css`, scoped to `.admin-theme`. Printable
agreements keep their own print layouts.

The palette comes from the logo: navy (`#142238`) and orange (`#ff6b00`), with
`#b14700` for orange text on white. Orange is for the next step: call, search,
ask, apply. The price is the loudest element on a page, and title brands always
have their own badge color. Type is Archivo, using its width axis for headings
and prices. The homepage hero keeps the yellow Gallardo photo.

Every vehicle grid renders `_vehicle_card.html`; `vehicleCardHtml` in
`vehicle-tools.js` mirrors it for saved and recently viewed cars. Storefront
behavior (search, filters, payment estimator) is in `storefront.js`, and every
form still works without it. The estimator never assumes an interest rate.

### Live customer chat

Customers use the existing floating **Chat with us** button. When at least one
staff member is available, the form starts a live conversation. Otherwise it
sends a regular message through the existing contact/lead pipeline. If the last
agent goes offline while the customer is starting a chat, the widget falls back
to a regular message without discarding the form.

Staff automatically become available when a signed-in page opens, without
having to open **Admin → Live Chat**. Availability follows staff across admin
and storefront pages, including printable agreements, and renews every 20 seconds.
Each open page has its own presence: closing one tab does not disconnect another.
Closing the last signed-in page sends a close beacon with a 10-second grace
period so navigation/reloads do not briefly take the team offline. If the browser
cannot send that beacon (for example, a crash), availability expires within
90 seconds of the last heartbeat. Logout clears the user's presence immediately.
Disabled accounts and changed passwords invalidate stored presence.

- The shared inbox shows open/ended conversations and unread customer messages.
  Any authenticated active staff member (with the existing 2FA checks) can reply.
  Replies are labeled **Marshall Auto team**, not as a chatbot.
- Chat pages poll for new messages approximately every five seconds. This is
  database-backed HTTP polling, not WebSockets: it works with the existing
  Gunicorn setup and multiple workers without Redis or an external chat provider.
  Background-tab/browser throttling can delay delivery and expire availability.
- A quiet two-tone incoming-message chime is available on customer pages and
  throughout the authenticated admin panel, not just the inbox. Use the **speaker
  icon** to enable or mute sounds; its icon, accessible label, and tooltip reflect
  the current state. On customer pages it sits to the right of the initial
  Send Message button and moves beside Send during a live chat. Its tooltip
  explains how to enable or mute incoming-message sounds.
  A muted speaker means sounds are off. Browsers require a
  click or keypress before audio playback; suspended
  audio or background throttling can prevent/delay a sound. The mute preference
  is stored locally, separately for staff and customers. Initial transcript
  loads and staff's own replies do not chime. Multiple admin tabs may each chime.
  Visible unread indicators remain available without audio.
- Bottom-right dismissible toasts announce unread customer messages on every
  signed-in page, even outside the inbox, and link to **Live Chat**. They also
  report chat connection/availability failures. Toasts disappear after 12 seconds;
  the unread indicator remains. A per-tab message cursor survives navigation to
  avoid repeating old notifications. Existing unread chats are announced on the
  first page load. Toasts and staff controls are excluded from printed agreements.
- Conversations and transcripts persist in the database. The customer's signed
  browser session keeps their conversation across page navigation/reloads.
  Clearing cookies or switching browsers does not recover that conversation.
- Each live conversation creates a lead with its contact details and existing
  spam/attribution checks. **View in Leads** opens the linked lead. Messages sent
  in an existing chat while staff are away remain in the transcript/unread inbox;
  they do not create duplicate leads or send an email for every chat reply.
  Normal offline submissions retain the existing optional email notifications.
- Either side can end a chat. Ended transcripts remain readable and customers
  can start a new conversation. Messages are plain text, limited to 5,000
  characters and 1,000 messages per chat; customer replies are rate-limited.
  Message retries use IDs to avoid duplicate replies.
- Initial questions retain the existing lead spam checks. Every subsequent
  customer reply is locally scored with the same configured spam thresholds:
  obvious spam is rejected with an explicit error without creating a message;
  suspicious messages are delivered with a staff-only score/reason warning.
  Repeat messages with new IDs within 60 seconds are rejected; legitimate retry
  IDs still return the original message. Existing 30/minute per-process rate
  limits remain in force. Reply screening adds no external service calls.
- Staff can **Block as spam** after reviewing a conversation. This ends the
  chat, moves its linked lead to Spam, and prevents the same signed browser
  session from starting another live chat. Use **Ended chats → Unblock chat**
  to reverse a mistake and restore the linked lead; the ended transcript stays
  closed. Clearing cookies or using another browser can bypass this block;
  it is not an IP ban. Offline messages still use existing lead spam quarantine.
  Screening cannot prove buying intent or guarantee zero spam; review flags
  before blocking, since legitimate buyer messages can be misclassified.
- Chat reads are private/no-store; writes require CSRF tokens. Customer access is
  bound to their signed session, while the staff endpoints require login.
  Transcripts contain customer information: restrict admin access and include
  them in your backup/retention practices. There is no automatic transcript
  deletion or external notification service.

Apply the additive migration on an existing deployment and restart the app:

```bash
venv/bin/python -m flask --app run:app db upgrade
```

No additional package, worker, third-party account, or chat credentials are
required. Test by opening the public chat in a separate browser/private window
while a staff member has the inbox open and marked available.

### Sold-vehicle sale details

Save a vehicle with **Status: Sold** to open its **Sale Details** page. You can
also reopen it from **Vehicles → Sold → Sale Details** or the vehicle edit page.
Record the actual amount received (separate from the public asking/discount price),
payment method, and freeform notes. Attach multiple buyer ID photos when needed,
for example for a cashier's check; each save accepts up to 10 photos, 15 MiB each,
within the configured total request limit. JPEG, PNG, and WebP are recommended.
Upload only documents you are authorized to retain and delete them when no longer needed.

Sale details are admin-only and are not included in public listings, public photo
galleries, or Facebook posts. ID photos use the existing `PRIVATE_UPLOAD_FOLDER`
license storage, outside the public static directory, and require an active admin
session to view. Sale pages and photos are marked `private, no-store`.
New ID files are created with owner-only read/write permissions. Image processing
rejects images over 20 megapixels before decoding, bounds saved photos to
1600 pixels on both axes, and strips EXIF metadata (including GPS coordinates).
Existing file permissions are not changed automatically; restrict access to the
private upload directory and its backups on the server. Use production mode,
HTTPS, strong unique admin credentials, and an unprivileged application service
account. Private files are not encrypted by the application; protect disks and
backups and maintain an appropriate document-retention policy.

Individual photos can be deleted; deleting a vehicle also removes its sale photos. Relisting
a vehicle retains its private sale records for later use, without changing the
public price. Run `flask db upgrade` before deploying this feature.

## Buyer guides and local SEO

Six starter articles cover North Carolina salvage/rebuilt titles, rebuilt-title
financing, used-car inspections, winter shopping, mileage, and comparing cars.
They link to relevant government sources, including NC General Statutes, the
CFPB, FTC, NHTSA, and EPA; they do not promise safety certification, financing
approval, or insurance coverage.

After upgrading the database, publish them with:

```bash
venv/bin/python -m flask --app run publish-buyer-guides
```

On its first run, the command inserts only missing article slugs and sets actual
publication dates. A database setting records completion, so later runs also
respect deleted articles. It never overwrites existing articles, edits, or unpublished drafts. Manage them
through **Admin -> Blog** afterward. The pull-based auto-deployer runs this command
after migrations; other deployment methods must run it explicitly. Published
guides appear in the blog, sitemap, inventory, vehicle detail, and service-area
pages. Related articles exclude drafts and the current article.

Local inventory pages use the configured business address/hours and map directions
from the selected service area. They do not invent travel times, branch locations,
or customer stories. Keep business configuration accurate.

Vehicle hero images reuse the existing responsive variants, with matching
responsive preloads and gallery navigation. Blog covers reserve a 16:9 display
area without cropping the article image. Measure mobile performance and organic
inquiries in production; these changes do not guarantee rankings.

## Salesman accounts and dealer tags

Administrators can create **salesman** logins under **Admin → Salesmen**:

1. Add a username and temporary password (optionally pre-fill name, email, phone, and dealer tag).
2. The salesman signs in at `/admin/login`.
3. **Two-factor authentication is always required for salesmen** (even when site-wide admin 2FA is off). On first login they enroll an authenticator and save recovery codes.
4. They then complete **profile setup**: full name, email, phone, dealer tag, and a new password replacing the temporary one.
5. After onboarding, the panel prefills their **dealer tag / salesperson name** on test drives, vehicle sale details, and the bill of sale. Saved **dealer tags** appear as quick-select chips on those forms.

Only administrators can open Settings or manage salesman accounts and dealer tags. Financials is available to all signed-in staff. Deactivating a salesman blocks further logins and invalidates their sessions. Resetting a temporary password from the edit screen also clears 2FA so they re-enroll on the next login.

The read-only `GET /admin/dashboard/data` endpoint provides the dashboard's statistics,
recent leads, search and vehicle activity, and financial summary as JSON. It uses
the same authenticated staff session, two-factor policy, and onboarding requirements
as the dashboard; it returns 401 when authentication is required and 403 when profile
setup is incomplete. Responses are private and not cached. This endpoint is a
foundation for a native client, not an app or a separate authentication API.

The initial iPhone client is maintained in the `iphone-app` submodule. Its
native login uses the existing staff session and CSRF protection via
`/admin/mobile/session`, `/admin/mobile/login`, `/admin/mobile/verify`, and
`/admin/mobile/logout`. Authenticator enrollment and staff profile setup remain
on the website. Clone the website with `git clone --recurse-submodules`, or run
`git submodule update --init --recursive` after cloning. See the app README for
its build instructions and current distribution limitations.

The native client also uses authenticated `/admin/mobile/vehicles` and
`/admin/mobile/leads` JSON lists. Its lead actions use the same read, spam/restore,
and delete operations and CSRF protection as the website; vehicle editing and
other administrative workflows remain website-only.

## Admin two-factor authentication

Two-factor authentication is **required for administrator accounts** by the financing-application security policy. **Salesman accounts always require 2FA** (see above). The Settings → **Require two-factor authentication for every admin** switch adds a site-wide admin requirement. The financing requirement applies to every admin sign-in and must remain enabled while encrypted applications exist. Enabling the site-wide switch requires a fresh sign-in. Existing
password-only admin sessions no longer grant access; each admin enters their password
and verifies their authenticator or enrolls before the panel is accessible.
Scan the locally generated QR code with Google Authenticator, Microsoft
Authenticator, 1Password, or another standard TOTP app (or enter the manual key).
Confirm with a six-digit code, then save the ten recovery codes shown **only once**
in a password manager or another secure location. New accounts follow the same flow.

While enabled, subsequent logins require the password plus a current authenticator code or an
unused recovery code. Verification expires five minutes after the password step.
Phone/server clocks must be accurate; the server accepts at most one adjacent
30-second interval of clock drift. Codes cannot be reused, including concurrently.
Failed password/code attempts count toward the persisted account lockout.
Admin sessions require a new full login after 12 hours; persistent "remember me"
access is intentionally disabled so it cannot bypass two-factor verification.

**Settings → Replace Recovery Codes** requires the current password and a fresh
authenticator/recovery code. It invalidates old recovery codes and other sessions.
Password changes also invalidate other sessions while two-factor authentication
is required. Unchecking the site-wide setting does not disable the financing requirement.
Disabling does not delete authenticator secrets or recovery codes; re-enabling
reuses existing enrollments. Admins without an enrollment are prompted to set up one.

Authenticator secrets are encrypted in the database with a domain-separated key
derived from `SECRET_KEY`; recovery codes are stored only as hashes. No secrets or
recovery codes are stored in the signed browser session, logged, or sent to an
external QR service. Admin responses are marked `private, no-store`.
Keep `SECRET_KEY` stable, strong, and private, separate from database backups.
Changing it invalidates sessions and makes existing authenticator secrets
unreadable; login fails closed until the account is reset and enrolled again.

If an admin loses both their authenticator and all recovery codes, a trusted
server owner can reset that account from the server after verifying their identity:

```bash
flask --app run reset-admin-2fa ADMIN_USERNAME
```

## Online financing applications

Before deploying the application form, create a dedicated Fernet encryption key and
set it as `FINANCING_ENCRYPTION_KEY` in the deployment's secret environment:

```bash
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Keep this key outside the repository and database, back it up separately, and do not
rotate or lose it while encrypted applications remain; without it, saved PDFs cannot
be decrypted. The form refuses submissions without a valid key or over a non-HTTPS
connection. It does not load analytics, advertising, or third-party browser scripts
on the application page. The completed lender PDF is encrypted before it is saved
outside the public static directory. SSN, ID numbers, and other application answers
are not written to the database. The main applicant's name, email, phone, city,
state, and ZIP are, encrypted with the same key, so staff can send them to
[DealerCenter](#dealercenter); they are deleted with the application. Signed-in staff with authenticator
two-factor verification can list and download application records. Salesmen
always use two-factor verification. Only administrators can delete records.
Downloads are plaintext PDFs, so use a trusted device and the lender-approved
delivery channel, then delete the application when it is no longer needed.

Inventory vehicles can receive multiple applications. Saved applications appear on
the admin dashboard and the Financing Applications page. When an application arrives,
staff with an active admin-panel session receive an in-panel alert and each active
salesperson with a usable profile phone receives a text through Textbelt. Set
`TEXTBELT_API_KEY` and keep salesperson profile numbers current. The text includes the
vehicle only, with no applicant or credit data.

Admins can confirm public test-drive requests under **Test Drives**. Confirmation
requires `TEXTBELT_API_KEY` and a valid customer phone number; it sends the customer
an appointment text and adds the appointment to the admin calendar. If texting
fails, the appointment stays confirmed and the list shows a retry button. Check
with the customer before retrying because a network failure can leave delivery
uncertain. A "text processing" status also requires staff to verify delivery.
Confirmed appointments use Eastern Time. Staff see persistent in-panel reminders
30 minutes before and at the appointment time; each staff member dismisses their
own reminders. Reminders refresh while the panel is open and remain until dismissed
or the appointment is cancelled. Apply `flask db upgrade` before deploying.
Business-facing date and time displays use Sanford's `America/New_York` timezone,
including daylight-saving transitions. Stored event timestamps remain UTC; analytics
date filters and chart buckets are translated to local Eastern time.

Submissions must pass server-side required-field and format checks, a hidden
anti-bot field, and the site's local spam scoring before an encrypted PDF is saved.
Financing spam checks do not call Akismet or send applicant data to an external
screening service. These checks reduce obvious automated or spam submissions but
cannot establish identity, verify that an SSN was issued or belongs to the applicant,
or confirm the accuracy of income and residence details; lender review remains
necessary. Rejected applicants are asked to review their contact details or call.

Confirm with Lendmark that this online collection, typed electronic signature, credit
report authorization, and application delivery channel are accepted before taking
live applications. Configure the encryption and Textbelt keys before launch; without
the encryption key the form remains disabled and collects no applicant data.

The command asks for confirmation, invalidates sessions/recovery codes, and
requires a password plus fresh enrollment at the next login. There is no public
reset endpoint. Reset does not change the account password; change it separately
if compromised.

Deploy the updated Python requirements and run `flask db upgrade` before restarting
web processes. Set `TEXTBELT_API_KEY` to enable salesperson text alerts. Use
HTTPS and production mode. The test configuration disables required enrollment for unrelated feature
fixtures; dedicated two-factor tests explicitly enable the production requirement.

## DealerCenter

Sends website customers to the dealer's DealerCenter account. DealerCenter accepts
leads at a lead email address unique to each dealer, and this site emails them there
in the standard ADF 1.0 XML format. No public DealerCenter or Westlake API was found,
so nothing comes back: staff record lender decisions by hand.

### Setup

1. Run `flask db upgrade` (migration `w7e8f9a0b1c2`).
2. Set `RESEND_API_KEY`, or `MAIL_SERVER` and the other `MAIL_*` settings. `SEND_LEAD_EMAIL` is not needed.
3. In DealerCenter, find the lead email address under Settings, Lead Generation.
4. In **Admin → DealerCenter** (administrators only), save the address and turn it on.
5. Send a test lead, confirm it appears in DealerCenter, and delete it there.
6. Optionally turn on automatic sending for website leads, financing applicants, or both.

Everything is off by default. With DealerCenter off, the send buttons do nothing either.
`DEALERCENTER_DRY_RUN=true` prepares messages without sending them, and the admin says so.

### What is sent

- **Leads:** name, email, phone, vehicle, message, and form. Numbers that look like an
  SSN are removed from the message. Staff notes and ad tracking are not sent.
- **Financing applicants:** name, email, phone, city, state, ZIP, vehicle, and
  "Applied for financing on our website."
- **Never:** SSN, date of birth, driver's license, income, employer, housing cost,
  street address, references, co-applicant details, or the PDF.

`app/dealercenter.py` copies an allowlist of fields by name, and tests submit a full
application and check every outgoing byte and log line. ADF requires a street element
in an address, so it is sent empty. Email is not encrypted end to end.

### When sending fails

The customer's lead or application is saved first and sent from a background thread, so
a slow or broken mail server does not affect them. The lead or application shows the
failure and a **Try again** button. There are no automatic retries. Each record is sent
once; a sent record cannot be sent again. If the server stopped mid-send, the page says
to check DealerCenter before retrying. "Sent" means the mail server accepted the
message. Rejections that come later go to the `MAIL_DEFAULT_SENDER` mailbox. Spam is
never sent, and a lead restored from spam is only sent when staff press the button.

### Financing applications

Each application has a page with its vehicle, status, lender, short note, and history.
Notes that look like they contain an SSN are refused. Applications from before this
feature have no saved contact details, so staff type them for a one-time send; they are
not stored.

The website's credit authorization names only Lendmark and the seller. Before submitting
to Westlake or any other lender, have the customer complete DealerCenter's own credit
application or sign a separate authorization for that lender.

## Software licenses

`/software` sells LamboDiag, our diagnostic software for Lamborghini, made around the 2003-2008 Gallardo. It registers the
VINs of the models the app reads (`VIN_PATTERN` in `app/software.py`, the same rules as the app's). Customers sign up there, pay
through Stripe, and get a license key, downloads and a page to manage their cars and computers. The app
checks its license against `/api/software/v1`. Staff manage it under **Admin → Software Licenses** (admins only).

Customer accounts are separate from staff accounts: another table (`software_customers`), another sign-in page and
another session entry. A customer is never a signed-in `User`.

| Rule | Setting |
|---|---|
| $299 once, with one VIN | `SOFTWARE_PRICE_CENTS` |
| $99 once for each extra VIN | `SOFTWARE_VIN_PRICE_CENTS` |
| 3 computers for each license | `SOFTWARE_DEVICE_LIMIT` |
| The app works offline for 14 days | `SOFTWARE_LEASE_DAYS` |

On December 15 and 16, 2026 (Eastern time) a new license costs $99; extra VINs stay at $99. `license_price()` in
`app/software_billing.py` decides it for the pages, the search engine data and the checkout, and the usual price comes
back by itself. A checkout opened in those two days closes when they end at the latest. Only one opened in the last
half hour stays open for 31 minutes, because Stripe does not take less than 30.

A license has no end; `paid_until` is then `FOREVER` in `app/software_models.py`. A full refund or a dispute in Stripe
ends what it paid for, and a new purchase brings back the same key with its VINs. Staff can set an earlier day on the
admin page, for example for a trial. `app/alert_worker.py` finds payments of the last three days that are missing here,
for example after a deploy was rolled back; `flask software-licenses` does the same once.

**Free keys.** The admin page makes up to 50 license keys at once to give away, with a note on who they are for. They
are ordinary licenses without an order, so they never count as income, and `free_batch` marks them. Such a key belongs
to no account at first, and the app takes it right away. To get the download, the person creates an account and enters
the key on the account page. The admin page lists every free key and whether it has been used; open one to withdraw it.

**Discount codes.** The admin page makes codes that lower the price of the license to a whole dollar amount, for anyone or
for the account with one email address, with a number of uses and, if wanted, the date and time it ends (Eastern). The customer
enters the code on the account page, which then shows that price, and the checkout charges it. A code that stops
counting in between stops the checkout; nobody is charged another price than the one shown. A payment page opened with a code
closes after an hour, or when the code ends, and keeps one use until then. Only one opened in the last half hour stays
open for 31 minutes, because Stripe does not take less than 30.
A bank payment that fails gives its use back; a refund does not. Codes never change the price of extra VINs.

**Offer by email.** The button at the top of the admin page opens a page that emails a $199 code to every account with a
confirmed address and no license, except people on the outreach list who asked for no more email. It shows the email and
who gets it before anything goes. Each account gets the email once, with a code of its own that works once, until 11:59 PM
Eastern three days later. One press sends up to 25. `app/software_mailing.py` holds the price, the days and the words.
Every email has a link to stop offers. It has no end, and the page behind it asks for one press of a button, since mail
scanners open links by themselves. That sets `email_opted_out_at` on the account and opts the same address out of email
on the outreach list. License keys and password resets still go. Replies come to `BUSINESS_EMAIL`.

**Email to the buyers.** The button **Update email** opens a page with one email about version 0.8.0 for every account with
a confirmed address whose license was bought and is neither refunded nor withdrawn. Holders of free keys and people who
want no more email do not get it, and the page says how many they are. It sends the email to `BUSINESS_EMAIL` first, as
often as you like, and then to the buyers, up to 25 with each press and once to each. That button stays off until the site
has the version for every system in `PLATFORMS`. `app/software_update_mailing.py` holds the version and the words.

Until December 14, 2026 the license cost $299 a year. Migration `y9a0b1c2d3e4` gives every license that was valid then no
end, and the worker cancels its subscription in Stripe, so that nobody is charged again.

### Setup

1. **Keys.** In the app's repository run `python scripts/make_keys.py`, and copy the lines of `keys/website.env` into
   this site's `.env`. Keep a copy of the `keys` folder in a password manager.
2. **Stripe.** Create an account, then put its secret key into `STRIPE_SECRET_KEY`. Under Payment methods switch on
   cards and ACH Direct Debit. Under Developers → Webhooks add the endpoint
   `https://marshallautosanford.com/software/stripe/webhook` for `checkout.session.completed`,
   `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed`, `charge.refunded`,
   `charge.dispute.created` and `charge.dispute.closed`, and put its signing secret into `STRIPE_WEBHOOK_SECRET`. Try it all with Stripe's test
   keys first.
3. **Email.** At [resend.com](https://resend.com) add and verify the domain `marshallautosanford.com`, then put an API
   key with sending access into `RESEND_API_KEY`. Messages come from `MAIL_DEFAULT_SENDER`, or `BUSINESS_EMAIL` if that
   is empty. Without the key there are no password resets and no emailed license keys. The
   rest of the site's email goes the same way; `MAIL_SERVER` is only used when there is no Resend key.
   `flask software-mail-test you@example.com` sends a test message.
4. **Sales tax.** Ask an accountant whether the license is taxable where it is sold. `STRIPE_AUTOMATIC_TAX=true` lets
   Stripe Tax work it out, once it is set up in Stripe.
5. **Our own copy.** Sign up on the website, then give that account a license on the admin page.

The admin page lists whatever is still missing.

### Our own E-Gear program

The app comes with our program MSHAN101 encrypted. The key is not in the app: `/api/software/v1` sends it with the lease,
as `programs`, to an active computer on a valid license that has a 2003-08 Gallardo among its cars. The app keeps it, so
that it works without internet afterwards; withdrawing a license does not reach a computer that stays offline.

`SOFTWARE_PROGRAM_KEYS` holds the keys. Copy that line from `keys/program-keys.env` in the app's repository into this
site's `.env` and restart the site. Never change the key of a program that is out: every installed copy still needs it.
Without the line licenses work as before, and only this program cannot be flashed.

### Versions

The app's release workflow sends each build to `/api/software/v1/releases` with `SOFTWARE_RELEASE_TOKEN`. The site
checks the signature and the SHA-256 and offers it to customers with a valid license. Files go to
`software_releases/` (`SOFTWARE_RELEASES_DIR`), outside `instance/`, so that deploy snapshots and backups stay small.
The three newest versions are kept. A bad version can be withdrawn on the admin page. Cloudflare's usual plans refuse
uploads over 100 MB.

## Quick Start

1. Create a virtual environment with Python 3.10 or newer and install dependencies
   (macOS's built-in `python3` is older and cannot install Pillow 12):

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

2. Create a `.env` file from the example:

```bash
cp .env.example .env
```

Edit `.env` and set at least `SECRET_KEY`, `ADMIN_PASSWORD`, and a securely generated
`FINANCING_ENCRYPTION_KEY`. Keep both keys out of source control.

3. Run the application:

```bash
python run.py
```

The website will be available at `http://127.0.0.1:8080` and the admin panel at `http://127.0.0.1:8080/admin`.

> **Note for macOS users:** Port 5000 is used by macOS AirPlay Receiver, so the development server defaults to port 8080.

The default admin credentials are set by `ADMIN_USERNAME` and `ADMIN_PASSWORD` in your `.env` file (defaults to `admin`/`admin`).

4. (Optional) Seed sample data:

```bash
flask seed
```

## Encrypted data backups (private GitHub repo)

Application data (SQLite/Postgres dump, `instance/private_uploads`, vehicle/CarFax
media, and Coming Soon stock images) can be backed up every 24 hours to a
**separate private GitHub repository**. Only **AES-256-GCM ciphertext** (`.mbak`)
and a small public JSON sidecar (hashes, counts, timestamp) are committed. The
encryption key never leaves the application server / secret store. If an artifact
would exceed GitHub's 100 MB file limit, it is stored as `.mbak.partNNN` pieces
plus a `.mbak.parts.json` manifest. Restore accepts a single `.mbak` or that manifest.

### One-time setup

1. Create an empty **private** GitHub repository used only for backups (not this app repo).
2. Generate and store a dedicated key (password manager + server env only):

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

3. Set on the server (`.env` or systemd environment):

```bash
BACKUP_ENCRYPTION_KEY=...          # from step 2
BACKUP_GIT_URL=git@github.com:your-org/marshallauto-data-backups.git
# or HTTPS:
# BACKUP_GIT_URL=https://github.com/your-org/marshallauto-data-backups.git
# BACKUP_GITHUB_TOKEN=github_pat_...   # contents:write on the backup repo only
BACKUP_LOCAL_DIR=/var/backups/marshallauto/encrypted
```

4. Grant the server push access with a read/write **deploy key** (SSH) or the PAT above.
5. Install/update units so the daily timer is enabled:

```bash
sudo deploy/install.sh
# optional immediate run:
sudo systemctl start marshallauto-backup.service
journalctl -u marshallauto-backup.service -n 50 --no-pager
```

`marshallauto-backup.timer` runs once per day (default 03:15 local time, with a
short random delay). Logs: `/var/log/marshallauto-backup.log`.

### Manual backup / restore

```bash
# Create + encrypt + push ciphertext
flask backup-data

# Encrypt only (no git push)
flask backup-data --no-push --output-dir /tmp/ma-backup

# Verify decrypt of a local artifact (no writes)
flask restore-backup --file /path/to/marshallauto-....mbak

# Fetch latest from the private backup repo and verify
flask restore-backup

# Apply restore to live paths (stop the site first in production)
sudo systemctl stop marshallauto
flask restore-backup --file /path/to/marshallauto-....mbak --apply
sudo systemctl start marshallauto
```

Restore copies previous database/files aside with a `.pre-restore-<timestamp>`
suffix before replacing them. Keep `BACKUP_ENCRYPTION_KEY`, `SECRET_KEY`, and
`FINANCING_ENCRYPTION_KEY` in a separate secrets backup; losing the backup
encryption key makes `.mbak` files unrecoverable.

## Production Deployment

For production, set strong credentials and use a production WSGI server such as Gunicorn:

```bash
gunicorn -w 4 -b 0.0.0.0:8000 "run:create_app()"
```

Set `DATABASE_URL` to a production PostgreSQL database for better performance and reliability.

### Bulk vehicle photos and videos

With JavaScript enabled, Save Vehicle saves the details first, then uploads each photo
in order in a separate request and finally uploads the video. The form shows progress
and stops on errors; already-saved media is kept. If a request is interrupted, use the
link to the saved vehicle and check its media before retrying to avoid duplicates.
Without JavaScript, the ordinary multipart form still works, subject to the total
request size limit.

HEIC/HEIF photos are decoded one at a time in a short-lived subprocess, with one
decoder thread, a 45-second timeout, and a 512 MiB virtual-memory ceiling on Linux.
Full-size photo buffers are resized before EXIF/color transformations and released
after saving. Decoder failures are logged and return an explicit upload error
instead of crashing the web process. If a photo exceeds the conversion budget,
export it as JPEG and retry. This mitigates HEIC decoder/resource failures; a 520
still requires origin logs to identify its actual cause. Upload errors show the
filename, HTTP status, and a Cloudflare Ray ID when present.

Video compression runs as a durable database job in the existing
`python -m app.highlight_worker` process, not inside the web request. The Ubuntu launcher
starts this worker by default (`START_HIGHLIGHT_WORKER=1`); other deployments must run
it separately, even if photo highlights are disabled. The same launcher starts the
inventory alert worker (`START_ALERT_WORKER=1`, every `ALERT_WORKER_INTERVAL_SECONDS`,
default 300). `deploy/install.sh` also enables `marshallauto-alerts.timer` as a
five-minute backup and `marshallauto-outreach.timer` for monthly new-car texts/emails
to formatted lead contacts (1st of each month). Non-spam leads are normalized into the
`outreach_contacts` table automatically; backfill with `flask sync-outreach-contacts`
and send early with `flask send-monthly-outreach` or `python -m app.outreach_worker`.
Customers stop texts at `/alerts/stop-texts` or via the personal link in each message
(`/alerts/unsubscribe/<token>`). Staff manage the list under **Admin → Outreach**.
Redis, Sentry, and the image CDN remain optional: startup writes
safe cache and fee defaults into `.env` only when those keys are missing, and leaves
`REDIS_URL`, `SENTRY_DSN`, and `IMAGE_CDN_BASE_URL` blank. Install ffmpeg and run
`flask db upgrade` before deployment. The automatic deploy script already runs that
migration. Queued/running/failed video status appears on the
vehicle edit page; refresh to check it. The previous video stays available until the
replacement succeeds. Removing/replacing a video, selling, or deleting the vehicle
prevents older jobs from publishing.

The Ubuntu one-time installer and automatic deploy script both check/install
system `ffmpeg`. The Python requirements also include `imageio-ffmpeg`, which bundles
an executable on supported platforms. Web and worker processes prefer system FFmpeg
and fall back to the bundled executable when it is absent; no manual SSH installation
is needed on supported deployments. This is still native FFmpeg, not a pure-Python codec.

If apt installation fails, automatic deployment logs a warning and installs the Python
requirements instead. It verifies the resolved compressor with `-version` before
restarting; if neither option works, deployment rolls back and logs the failure.
See `/var/log/marshallauto-deploy.log` for the selected executable and any errors.
For an unsupported platform, or to repair an existing system installation manually:

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends ffmpeg
ffmpeg -version
sudo systemctl restart marshallauto
```

Then reopen the saved vehicle and upload the video again. A 422 reporting missing
ffmpeg means that video was rejected before staging; existing vehicle details/media
are unaffected. On non-Ubuntu hosts, install ffmpeg with the host's package manager
and ensure both web and worker processes can find it on their PATH.

The per-media-request limit defaults to 90 MiB, below the 100 MB ceiling on common
Cloudflare plans. The form reserves 64 KiB for multipart overhead. Larger individual
videos need compression before upload or a YouTube/Vimeo URL; splitting photo requests
does not bypass a proxy's single-file limit. Keep any reverse-proxy body limit at least
as large as this setting, and only increase it if the hosting/proxy plan supports it.

A Cloudflare 520 alone does not identify the cause. Check the origin log
(`/var/log/marshallauto.log` on the Ubuntu deployment) and system journal at the failure
time for worker exits, out-of-memory kills, disk exhaustion, and connection resets.

## Environment Variables

| Variable | Description |
|----------|-------------|
| `SECRET_KEY` | Flask secret key (change in production) |
| `FINANCING_ENCRYPTION_KEY` | Dedicated Fernet key; required to accept or decrypt financing applications |
| `BACKUP_ENCRYPTION_KEY` | Dedicated secret for AES-256-GCM data backups; **never** store in the backup repo |
| `BACKUP_GIT_URL` | Clone URL of a **separate private** GitHub repo that receives ciphertext only |
| `BACKUP_GITHUB_TOKEN` | Optional HTTPS PAT (`contents:write` on the backup repo only); prefer a deploy key for SSH URLs |
| `BACKUP_GIT_BRANCH` | Backup repo branch (default `main`) |
| `BACKUP_ENABLED` | Enable scheduled/CLI backups (`true`/`false`, default true) |
| `BACKUP_RETENTION_COUNT` | How many encrypted artifacts to keep in the backup repo (default `30`) |
| `BACKUP_INCLUDE_PUBLIC_UPLOADS` | Include vehicle photos and CarFax PDFs (default true) |
| `BACKUP_INCLUDE_COMING_SOON_STOCK` | Include generated Coming Soon stock images (default true) |
| `BACKUP_LOCAL_DIR` | Optional on-server directory for extra copies of `.mbak` files |
| `FINANCING_MAX_CONTENT_LENGTH` | Maximum online financing form size in bytes (default 96 KiB) |
| `FINANCING_RATE_LIMIT` | Financing submissions per client IP per window (default 5) |
| `FINANCING_RATE_WINDOW` | Financing submission rate-limit window in seconds (default 3600) |
| `DEALERCENTER_DRY_RUN` | `true` prepares DealerCenter messages without sending them (default false) |
| `TEXTBELT_API_KEY` | Textbelt API key for test-drive confirmation texts, financing alerts, and monthly new-car outreach texts |
| `OUTREACH_ENABLED` | Monthly new-car outreach to lead contacts (`true`/`false`, default true) |
| `OUTREACH_SEND_SMS` | Send monthly outreach by SMS when Textbelt is configured (default true) |
| `RESEND_API_KEY` | Sends all outgoing email through resend.com. The free plan stops at 100 a day |
| `SEND_LEAD_EMAIL` | Send lead notices, inventory alerts and the monthly outreach by email (default false) |
| `OUTREACH_SEND_EMAIL` | Send monthly outreach by email when email is configured (default true) |
| `OUTREACH_MIN_DAYS` | Minimum days between outreach to the same contact (default `28`) |
| `OUTREACH_VEHICLE_LIMIT` | How many newest vehicles to mention (default `5`) |
| `OUTREACH_DRY_RUN` | Log-only monthly outreach without sending texts or emails (default false) |
| `DATABASE_URL` | Database connection string (defaults to SQLite) |
| `ADMIN_USERNAME` | Admin login username |
| `ADMIN_PASSWORD` | Admin login password |
| `MAX_CONTENT_LENGTH` | Total multipart request limit in bytes (default 256 MiB) |
| `MEDIA_UPLOAD_MAX_CONTENT_LENGTH` | Individual media request limit in bytes (default 90 MiB; capped by `MAX_CONTENT_LENGTH`) |
| `HEIC_CONVERSION_TIMEOUT` | HEIC subprocess timeout in seconds (default 45) |
| `HEIC_CONVERSION_MEMORY_MB` | Linux HEIC subprocess virtual-memory ceiling in MiB (default 512; tune for available RAM) |
| `SITE_URL` | Public site URL used for sitemaps and structured data |
| `INDEXNOW_KEY` | Shared secret for IndexNow URL pings (optional; generate with `python -c "import secrets; print(secrets.token_hex(16))"`). Key file is served at `/<key>.txt` (root) so inventory and blog URLs are covered; `/indexnow/<key>.txt` remains as a legacy alias |
| `INDEXNOW_ENABLED` | Enable IndexNow submissions when a key is set (`true`/`false`, default true) |
| `INDEXNOW_TIMEOUT` | IndexNow HTTP timeout in seconds (default `3`) |
| `BUSINESS_NAME` | Business name |
| `BUSINESS_PHONE` | Business phone number |
| `TYLER_PHONE` | Tyler's phone number shown on the Contact page and site footer |
| `BUSINESS_EMAIL` | Business email |
| `BUSINESS_ADDRESS` | Business street address |
| `GOOGLE_TAG_ID` | Google Tag Manager container ID (optional; preferred over bare GA4) |
| `GOOGLE_ANALYTICS_ID` | GA4 measurement ID used only when GTM is not set (optional) |
| `GOOGLE_BUSINESS_URL` | Public Google Business / share link for reviews (default Marshall Auto share URL; also in Admin → Settings) |
| `GOOGLE_PLACE_ID` | Google Place ID for the dealership (optional; also in Admin → Settings) |
| `GOOGLE_PLACES_LIVE_API_KEY` | Server-side key for Places API (New) used by live website reviews (optional) |
| `GOOGLE_PLACES_API_KEY` | Legacy Places API key used by `flask sync-google-reviews` and Admin → Reviews → Sync (optional) |
| `FACEBOOK_PAGE_ID` | Facebook Page ID for Graph API vehicle posts (optional; also in Admin → Settings) |
| `FACEBOOK_PAGE_ACCESS_TOKEN` | Long-lived **Page** access token (optional env fallback; preferred in Admin → Settings) |
| `FACEBOOK_AUTO_POST_VEHICLES` | Env fallback to enable Page posting (`true`/`false`) |
| `PHOTO_HIGHLIGHTS_ENABLED` | Enable photo highlight system (`true`/`false`, default true) |
| `PHOTO_HIGHLIGHTS_AUTO_ENQUEUE` | Auto-queue analysis on image upload (`true`/`false`, default true) |
| `PHOTO_HIGHLIGHTS_MAX` | Max bubbles per photo (default `5`) |
| `PHOTO_HIGHLIGHTS_ENGINE` | `grok` (default), `auto`, or `opencv` (local heuristics only) |
| `PHOTO_HIGHLIGHTS_GROK_MODEL` | xAI vision model (default `grok-4.5`). Avoid `grok-4.7` and the reasoning models: they usually exceed the request timeout on full photos |
| `PHOTO_HIGHLIGHTS_GROK_FALLBACK_MODEL` | Model tried when the primary fails or times out (default `grok-4.5`); a failed model is skipped for 15 minutes |
| `PHOTO_HIGHLIGHTS_GROK_TIMEOUT` | Per-request timeout in seconds (default `90`) |
| `XAI_API_KEY` | xAI API key for Grok vision highlights and optional VIN-spec estimates |
| `VIN_GROK_MODEL` | Text model for conservative missing-spec estimates (default `grok-4.20-0309-non-reasoning`) |
| `LICENSE_GROK_MODEL` | xAI vision model for license extraction and visual screening (default `grok-4.5`) |
| `LICENSE_GROK_TIMEOUT` | License-analysis request timeout in seconds (default `45`) |
| `PHOTO_HIGHLIGHTS_OPENCV_FALLBACK` | If `true`, publish crude OpenCV guesses when Grok fails or the key is missing. Default `false`: the job retries (5 attempts with backoff) and no bubbles are shown rather than wrong ones |
| `HIGHLIGHT_WORKER_POLL` | Worker idle poll seconds (default `2`) |
| `HIGHLIGHT_WORKER_LEASE` | Job lease seconds (default `300`) |
| `START_HIGHLIGHT_WORKER` | Ubuntu launcher starts the highlight worker (`1`/`0`, default `1`) |
| `START_ALERT_WORKER` | Ubuntu launcher starts the inventory alert worker (`1`/`0`, default `1`) |
| `ALERT_WORKER_INTERVAL_SECONDS` | Seconds between alert checks (default `300`) |
| `REDIS_URL` | Optional Redis URL for shared rate limits and cache |
| `PUBLIC_CACHE_ENABLED` | Cache public home/inventory HTML (`true`/`false`; Ubuntu startup defaults to `true`). Pages rendered with a session, including any with a form token, are never shared |
| `PUBLIC_CACHE_SECONDS` | Public HTML cache lifetime (default `60`) |
| `IMAGE_CDN_BASE_URL` | Optional CDN origin for uploaded images |
| `SENTRY_DSN` | Optional Sentry error-tracking DSN |
| `ESTIMATE_TITLE_FEE` | Title fee backed out of the bill-of-sale price (default `66.75`) |
| `ESTIMATE_LICENSE_PLATE_FEE` | Plate fee backed out of the bill-of-sale price (default `46.25`; with the title fee this is the $113 in the out-the-door formula) |
| `ESTIMATE_NOTARY_FEE` | Unused by public pages. Legacy notary-fee default `15.00` |
| `ESTIMATE_DOC_FEE` | Unused by public pages. Legacy documentation-fee default `0` |
| `ESTIMATE_PROPERTY_TAX` | Unused by public pages. Legacy property-tax default `0` |

Analytics and Facebook posting credentials can also be set in **Admin → Settings** (`google_tag_id`, `google_analytics_id`, `facebook_pixel_id`, Page ID, Page access token), which override env defaults when present.

## Facebook Page posts & Marketplace drafts

**Important:** Meta does **not** provide a public API for ordinary third-party apps to automatically create **Facebook Marketplace** vehicle listings. Marketplace listing creation is limited to Meta partnership programs. Outbound Page posting and Marketplace drafts are separate from the optional public-listing importer below.

What *is* supported:

1. **Facebook Page posts** via Graph API when you add/edit an available vehicle (photo + caption + link to your inventory page).
2. **Marketplace-ready draft** on the vehicle edit screen — copy title/price/description and paste into [Marketplace → Create vehicle](https://www.facebook.com/marketplace/create/vehicle). Upload photos there manually.

### Setup

1. Create a Meta developer app and add the **Facebook Login** / Pages product as needed.
2. Generate a **Page access token** for your business Page with at least:
   - `pages_manage_posts`
   - `pages_read_engagement`
   - `pages_show_list`
3. Prefer a **long-lived Page token**.
4. In **Admin → Settings → Facebook / Meta account details**, enter:
   - Facebook App ID (optional, for Open Graph)
   - Facebook Page ID
   - Facebook Page Access Token
   - Enable posting / auto-post toggles
5. Optionally set the same values in `.env` (`FACEBOOK_PAGE_ID`, `FACEBOOK_PAGE_ACCESS_TOKEN`) as a fallback. Admin Settings takes priority for the token when saved there. Never commit tokens to git.
6. On **Add/Edit Vehicle**, use **Post to Facebook Page on save**, or **Post to Facebook Page now**, and **Copy Marketplace draft** when you want a Marketplace listing.

Post status (`facebook_post_id`, last error/time) is stored on each vehicle
Analytics IDs can also be set in **Admin → Settings** (`google_tag_id`, `google_analytics_id`, `facebook_pixel_id`), which override env defaults.


## Import From Craigslist or Facebook Marketplace

On **Add Vehicle**, paste a Craigslist vehicle URL or a full `https://www.facebook.com/marketplace/item/123456789/` URL, confirm permission, and select **Import listing**. Review the populated details and photo previews, fill missing fields, and save. The initial import downloads the listing photos into the existing local image storage, including responsive variants. No account passwords, cookies, paid providers, or Page tokens are used.

**Craigslist:** Both current `https://www.craigslist.org/view/d/.../<id>` links and regional vehicle URLs such as `https://raleigh.craigslist.org/cto/d/.../7974467394.html` are supported. Only HTTPS Craigslist listing redirects are followed; account, management, search, and external redirects are rejected. The importer reads the listing's JSON-LD, description, vehicle attributes, and ordered gallery. It imports exposed year/make/model, USD price, mileage, title status, transmission, fuel, body style, paint color, drive, VIN, and cylinder information. Other attributes are preserved in the source snapshot and features. Missing information is never inferred from photos or advertising claims. Descriptions retain their line breaks and title-history disclosures. Photos must come from `images.craigslist.org`, and mismatched gallery data aborts the import without removing saved photos.

The supplied [2018 Buick Regal Sportback listing](https://www.craigslist.org/view/d/sanford-2018-buick-regal-sportback/nE3yePJrnEKxic4P388Xg7) was live-tested on October 3, 2026: $7,999, 67,000 miles, rebuilt title, and all 16 photos downloaded successfully. A subsequent real-source refresh reused unchanged photos and rescheduled the task. Listing contents and availability may change after this test.

This is **best-effort public-page parsing**, not an official listing API. Only details actually exposed by the source can be imported. Login walls, removed listings, changed page formats, missing photo collections, non-USD prices, and more than 40 photos are rejected. Facebook share links are not followed. Do not assume missing information (especially mileage, trim, or title history) is known; review all vehicle fields before publishing. Full details and photos cannot be guaranteed for every listing. The tested Facebook listing required login and could not be imported.

Import only content you have rights to reuse and for which automated access is authorized. Meta's [Automated Data Collection Terms](https://www.facebook.com/legal/automated_data_collection_terms) require permission; ownership of the photos alone does not grant that permission. This importer does not bypass Facebook access controls.

Craigslist's [Terms of Use](https://www.craigslist.org/about/terms.of.use) also restrict automated collection without a separate license. Public accessibility is not itself permission. The importer does not bypass logins, challenges, or blocks, and does not retrieve seller contact details or account-management links.

**Refresh behavior:** Saving an imported vehicle creates a persistent task, enabled by default and due every six hours. The worker applies source fields that changed since its last successful snapshot, reconciles imported photos, and retains staff-uploaded photos. Missing source fields do not clear local values. A changed source value takes precedence over a staff edit to that same field; unchanged source values leave staff edits intact. Photo IDs identify unchanged images, so renewed CDN signatures do not cause duplicate downloads. A Facebook sold/pending state updates local status; unavailable listings never imply sold or trigger deletion. Failures retain saved data and retry after six hours. Pause/resume syncing on **Edit Vehicle**, where the last successful import, next due time, and errors are shown. Refreshes do not automatically repost to the Facebook Page.

Apply the schema migration and arrange for the worker to run:

```bash
venv/bin/python -m flask --app run:app db upgrade
venv/bin/python -m flask --app run:app listing-sync
```

The command checks up to 10 due vehicles per run (`--limit` accepts 1-100), with database claims preventing duplicate processing by concurrent workers. `marketplace-sync` remains a compatible alias. Both providers use the existing `MarketplaceSync` table, so Craigslist support adds no extra schema migration. For Ubuntu, the existing `deploy/install.sh` installer installs and enables `marshallauto-marketplace-sync.timer`, which now handles both Craigslist and Facebook records. On an existing deployment, rerun that installer as the server administrator after updating and migrating. The timer invokes the command every 15 minutes; each vehicle retains its six-hour schedule. Inspect failures with `journalctl -u marshallauto-marketplace-sync.service`. This macOS workspace does not install or start systemd services.

For another host, schedule the same command every 15 minutes using cron or the host's scheduler, with the project working directory, virtual environment, and production environment. Merely starting the web server does **not** execute refresh tasks. Initial photo import can take up to about two minutes; configure WSGI/reverse-proxy request timeouts of at least 180 seconds for this admin operation.

## Backfill Existing Vehicle VIN Data

After applying database migrations, fill missing VIN-derived specifications and
the complete NHTSA/EPA decode for existing vehicles:

```bash
venv/bin/python -m flask --app run:app backfill-vin-data
venv/bin/python -m flask --app run:app backfill-nhtsa-safety
```

`backfill-nhtsa-safety` fills NHTSA 5-star ratings for every inventory vehicle
with year/make/model (VIN optional). Ratings appear on inventory cards and the
vehicle Safety tab. Use `--force` to refresh existing ratings. The Ubuntu
auto-deployer runs this resumable backfill after each successful deploy (same
pattern as `backfill-vin-data`); failed or incomplete runs are logged and
retried on the next deploy.

The VIN command processes vehicles with a VIN that lack saved decode data or
supplemental data. If `XAI_API_KEY` is set, it makes one short text-model request
only when eligible specifications are missing; each response is capped at 128
generated tokens. A failed or empty estimate is recorded to prevent repeat
charges; use `--force` to explicitly retry. Existing completed Grok photo
annotations are reused at no extra model cost to add high-confidence, scene-
matched exterior, interior, and entertainment details. OpenCV results,
low-confidence annotations, and inferred safety equipment are excluded.
Visual details are marked for verification; NHTSA/EPA values
remain first and authoritative. Existing vehicle fields and staff-entered
features are preserved. Use `--limit N` to cap one run or `--delay SECONDS` to
adjust request spacing. The Ubuntu auto-deployer runs this resumable backfill
after a successful deploy; other deployment methods should run it once after
`flask db upgrade`.

## Photo Highlights (Carvana-style bubbles)

Listing photos can show clickable hotspot bubbles for features (CarPlay, leather seats, new tires, sunroof, etc.) and condition notes (scratches, dings). Analysis runs in a **background worker** — uploads never wait on the model.

**Primary engine:** [Grok vision](https://docs.x.ai/) via the xAI API (`XAI_API_KEY`).  
**Fallback:** none by default. If the key is missing or the API call fails, the job retries with backoff and the photo shows no bubbles until it succeeds — the OpenCV heuristics mislabel interiors and bodywork, so they are used only when `PHOTO_HIGHLIGHTS_ENGINE=opencv` or `PHOTO_HIGHLIGHTS_OPENCV_FALLBACK=true`.

When `ANALYSIS_VERSION` is bumped, bubbles from older analyses are hidden and the worker re-queues those photos on startup.

**Annotation quality rules** (prompt in `_build_grok_prompt`, enforced again in `_normalize_grok_highlights`):
- Markers must carry information: visible condition (tires, wheels, seats, wear, damage) or what a feature does for the driver. The prompt includes the trim, engine, mileage, title status, and every listing feature field.
- Parts every car has (mirrors, antenna, fuel door, plain paint/glass/bumpers) are dropped unless damaged.
- A feature already marked on another photo of the same vehicle is not repeated.
- Descriptions may not claim accident-free, rust-free, "well kept", or resale value; photos cannot prove those. Damage needs confidence ≥ 0.75; water drops, glare, and reflections are not damage.

Coordinates are stored as percent of the **full source image**. The gallery JS maps them through `object-fit: cover` so bubbles sit on the painted car, not the cropped stage edges.

### How it works

1. Admin uploads vehicle photos (or saves a vehicle with feature text).
2. The web app **only enqueues** a DB-backed `PhotoHighlightJob`.
3. A **separate worker process** claims jobs, calls Grok (or OpenCV), and writes `VehicleImageHighlight` rows.
4. The public vehicle gallery renders bubbles + a detail card when analysis is `ready`.

### Grok / xAI setup

1. Create an API key at [console.x.ai](https://console.x.ai/).
2. Put it in `.env` on the app host **and** the worker host (never commit the key):

```bash
XAI_API_KEY=xai-...
PHOTO_HIGHLIGHTS_ENGINE=grok
PHOTO_HIGHLIGHTS_GROK_MODEL=grok-4.5
PHOTO_HIGHLIGHTS_MAX=5
```

3. Restart the web app and `python -m app.highlight_worker`.
4. In Admin → vehicle edit, use **Re-analyze all photos** so existing images pick up Grok results.

### Run the worker

In a second terminal (or as a Procfile `worker` process):

```bash
python -m app.highlight_worker
# one-shot:
python -m app.highlight_worker --once
# flask CLI:
flask highlight-worker
flask highlight-enqueue-all
```

On platforms that use the included `Procfile`, start both `web` and `worker`.

### Admin controls

On **Edit Vehicle**:

- Per-image highlight status (`pending` / `processing` / `ready` / `failed`)
- **Analyze** one image or **Re-analyze all**
- Toggle visibility or delete individual bubbles

Optional queue snapshot: `GET /admin/api/highlight-queue` (logged-in admin).

## Analytics Events

Client-side tracking lives in `app/static/js/main.js` (`MarshallAnalytics`). Events are pushed to `dataLayer` (GTM), `gtag` (GA4 fallback), and Facebook Pixel where relevant:

| Event | When |
|-------|------|
| `page_context` | Every page load (page type + business) |
| `view_item` / Pixel `ViewContent` | Vehicle detail pages |
| `view_search_results` / `search` | Inventory with filters or search |
| `inventory_filter` | Filter form submit |
| `homepage_inventory_click` | Inventory calls to action on the homepage |
| `featured_vehicle_click` | Clicks from a homepage featured vehicle to its detail page |
| `homepage_inventory_search` | Make/model/budget search submitted from the homepage |
| `generate_lead` / Pixel `Lead` + `Contact` | Contact form success (AJAX or full POST) |
| `click_to_call` / `click_to_sms` / `click_to_email` | `tel:`, `sms:`, `mailto:` clicks |
| `file_download` | CarFax / PDF links |
| `gallery_engagement` | Vehicle photo thumbs / swipe |
| `payment_calculated` | Financing calculator results |

UTM parameters (`utm_*`, `gclid`, `fbclid`) are stored in `sessionStorage` and attached to lead form submissions. Leads persist attribution fields in the database for reporting.
**Admin → Analytics → Homepage shopping actions** reports those three homepage
actions and the unique visitors who clicked or searched inventory, compared with
unique homepage visitors for the selected date range. Action totals include
repeats; unique visitors are deduplicated across homepage actions. These metrics
are independent of page-type and device filters and complement scroll-depth and
time-on-page metrics.

### First-party source-to-inquiry reporting

**Admin → Analytics → Source-to-inquiry performance** groups sessions by their
first recorded source, medium, and campaign, and shows contact clicks,
browser-reported lead submissions, converting sessions, and conversion rate.
No external analytics service or new schema migration is required.

- A session qualifies when it has a non-bot page view matching the selected date,
  page-type, and device filters. Attribution uses its earliest recorded non-bot
  page view, including landings before the reporting period or on another page type.
- Only contact events within the reporting period, at or after that landing,
  are counted. The page-type filter also applies to contact events; device
  filtering selects sessions through their page views.
- Events match on both anonymous visitor and session IDs, not just the page-view
  ID, so contacts on later pages retain the landing source. Events without a
  qualifying session are excluded.
- Explicit UTM values take precedence. Otherwise Google click IDs map to
  `google / cpc`; Facebook click IDs map to `facebook / (not set)` (not necessarily
  paid); external referrers map to referral traffic and missing/internal
  referrers map to direct traffic. Unknown campaign/medium values are labeled
  `(not set)` rather than inferred.
- Conversion rate is the percentage of qualifying sessions with at least one
  call/text/email click or reported lead submission. Repeated actions increase
  action counts, but never count a session as converting more than once.

This is first-recorded-session attribution, not cross-session attribution.
Current browser session IDs last for a tab's session, not a 30-minute inactivity
window. Historical reporting depends on retained page views and captured tags.
Contact clicks are intent signals, not completed conversations or sales, and
browser-reported submissions are not reconciled with verified/non-spam leads.

## SEO Checklist

### Inventory and VIN indexing

Every retained vehicle listing, including sold and pending vehicles, has an
indexable detail page and appears in `/sitemap.xml`. VINs are server-rendered in
the listing text, title, description, and Car structured data when a VIN is on
file. `/inventory/history` provides paginated links to previous listings and
their VINs. Current inventory and `/feeds/vehicles.xml` remain available-only.
Sold pages clearly identify the vehicle as sold and link buyers to current stock.
Keep sold records rather than deleting them to preserve their URLs and VIN content.

Freshness is based on actual listing creation/update timestamps, not daily date
rewrites. Vehicle pages expose `datePublished` and `dateModified` in WebPage
structured data and show the listing update date. The sitemap uses precise UTC
update timestamps and does not invent modification dates for static pages.
Listing status/price/content changes update the vehicle timestamp through the
existing database model. Sitemap responses may be cached for up to one hour.

### Search engine rollout

1. Deploy the changes and confirm `SITE_URL` is the canonical HTTPS public domain.
   Production redirects GET and HEAD requests made to a raw IP address to this
   domain, preserving the path and query string. Check Search Console for any
   indexed IP-address URLs and request recrawling after deployment.
2. Verify the domain in Google Search Console and Bing Webmaster Tools. The admin
  settings support Google's verification tag; DNS verification also works for
  either service.
3. Submit `https://marshallautosanford.com/sitemap.xml` in both services, replacing
  the domain if your configured public domain differs.
4. Use Google's URL Inspection on the Sanford inventory page, a current vehicle,
  and a sold vehicle with a VIN. Request indexing for these representative URLs.
5. Validate rendered vehicle structured data and review indexing/crawl reports.
  Check search impressions and clicks for VIN queries and Sanford-area searches.
6. Keep the Google Business Profile address, phone, hours, inventory website link,
  photos, and genuine reviews accurate. Verify the website's mobile tap-to-call
  and Google Maps directions links use the same address. To show current Google
  reviews, set the Place ID in Admin → Settings or `GOOGLE_PLACE_ID`, enable
  Places API (New) for a restricted server key, and put the key in the production
  environment as `GOOGLE_PLACES_LIVE_API_KEY`. Restart the website after changing
  the environment. The home and vehicle pages fetch live reviews when visitors
  reach the review section and link to the full Google listing. Places returns
  up to five reviews sorted by relevance. Approved site reviews provide a fallback
  when live reviews are unavailable. Add useful, original Sanford-area buying
  guides and detailed vehicle descriptions for each city page.

These changes make pages discoverable and eligible for indexing; they cannot
force Google or Bing to index every VIN or guarantee rankings, rich results, or
traffic. VINs missing from records and listings that have been deleted cannot be
exposed by these changes. Archived VIN pages are dealership listing records, not
vehicle-history reports. Do not mark sold cars as available to attract searches.

- [ ] Set `SITE_URL` to your real domain
- [ ] Add Google Tag Manager and/or GA4 + Facebook Pixel IDs (env or Admin → Settings)
- [ ] Update business address and hours in `config.py`
- [ ] Replace placeholder images in `app/static/images/`
- [ ] Submit `sitemap.xml` to Google Search Console
- [ ] Create a Google Business Profile
- [ ] Add real social media links in the footer
- [ ] Confirm local landing pages for your service cities resolve and are in the sitemap
