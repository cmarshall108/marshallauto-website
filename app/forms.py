import json

from flask_wtf import FlaskForm
from wtforms import (
    BooleanField, DateField, DecimalField, FileField, HiddenField,
    IntegerField, PasswordField, SelectField, StringField, SubmitField,
    TextAreaField,
)
from wtforms.validators import (
    DataRequired, Email, InputRequired, Length, NumberRange, Optional, ValidationError,
)
from wtforms.validators import EqualTo


class LoginForm(FlaskForm):
    username = StringField('Username *', validators=[DataRequired(), Length(max=64)])
    password = PasswordField('Password *', validators=[DataRequired(), Length(max=128)])
    remember = BooleanField('Remember me')
    submit = SubmitField('Log In')


class ChangePasswordForm(FlaskForm):
    current_password = PasswordField('Current Password *', validators=[DataRequired(), Length(max=128)])
    new_password = PasswordField(
        'New Password *',
        validators=[DataRequired(), Length(min=10, max=128)],
        description='At least 10 characters. Mix in numbers/symbols for a stronger password.',
    )
    confirm_password = PasswordField(
        'Confirm New Password *',
        validators=[DataRequired(), EqualTo('new_password', message='Passwords must match.')],
    )
    submit = SubmitField('Change Password')


class TwoFactorForm(FlaskForm):
    code = StringField('Authenticator or Recovery Code *', validators=[DataRequired(), Length(max=32)])
    submit = SubmitField('Verify Code')


class TwoFactorRecoveryForm(TwoFactorForm):
    password = PasswordField('Current Password *', validators=[DataRequired(), Length(max=128)])
    submit = SubmitField('Replace Recovery Codes')


class SalesmanCreateForm(FlaskForm):
    username = StringField('Username *', validators=[DataRequired(), Length(min=3, max=64)])
    temporary_password = PasswordField(
        'Temporary Password *',
        validators=[DataRequired(), Length(min=10, max=128)],
        description='Shared once. The salesman must change it on first login.',
    )
    full_name = StringField('Full Name', validators=[Optional(), Length(max=128)])
    email = StringField('Email', validators=[Optional(), Email(), Length(max=120)])
    phone = StringField('Phone', validators=[Optional(), Length(max=32)])
    dealer_tag = StringField(
        'Dealer Tag',
        validators=[Optional(), Length(max=64)],
        description='Short name badge for quick-select on test drives (e.g. "J. Smith").',
    )
    is_active = BooleanField('Active', default=True)
    submit = SubmitField('Create Salesman')


class SalesmanEditForm(FlaskForm):
    full_name = StringField('Full Name', validators=[Optional(), Length(max=128)])
    email = StringField('Email', validators=[Optional(), Email(), Length(max=120)])
    phone = StringField('Phone', validators=[Optional(), Length(max=32)])
    dealer_tag = StringField('Dealer Tag', validators=[Optional(), Length(max=64)])
    is_active = BooleanField('Active')
    reset_temporary_password = PasswordField(
        'Reset Temporary Password',
        validators=[Optional(), Length(min=10, max=128)],
        description='Leave blank to keep the current password. Setting a value forces a password change on next login.',
    )
    submit = SubmitField('Save Salesman')


class ProfileSetupForm(FlaskForm):
    full_name = StringField('Full Name *', validators=[DataRequired(), Length(max=128)])
    email = StringField('Email *', validators=[DataRequired(), Email(), Length(max=120)])
    phone = StringField('Phone *', validators=[DataRequired(), Length(max=32)])
    dealer_tag = StringField(
        'Dealer Tag *',
        validators=[DataRequired(), Length(max=64)],
        description='How your name appears on test drives and sale paperwork.',
    )
    new_password = PasswordField(
        'New Password',
        validators=[Optional(), Length(min=10, max=128)],
        description='Required when a temporary password was assigned.',
    )
    confirm_password = PasswordField(
        'Confirm New Password',
        validators=[Optional(), EqualTo('new_password', message='Passwords must match.')],
    )
    submit = SubmitField('Save and Continue')

    def validate_new_password(self, field):
        # Enforced in the view when must_change_password is set.
        pass


class DealerTagForm(FlaskForm):
    name = StringField('Dealer Tag *', validators=[DataRequired(), Length(max=64)])
    sort_order = IntegerField('Sort Order', validators=[Optional(), NumberRange(min=0, max=9999)], default=0)
    is_active = BooleanField('Active', default=True)
    submit = SubmitField('Save Tag')


class VehicleForm(FlaskForm):
    marketplace_url = StringField('Craigslist or Facebook listing', validators=[Optional(), Length(max=512)])
    marketplace_token = HiddenField()
    marketplace_permission = BooleanField('I have permission to import this listing and its photos')
    marketplace_sync_enabled = BooleanField('Refresh from source listing every 6 hours', default=True)
    year = IntegerField('Year *', validators=[DataRequired(), NumberRange(1900, 2100)])
    make = StringField('Make *', validators=[DataRequired(), Length(max=64)])
    model = StringField('Model *', validators=[DataRequired(), Length(max=64)])
    trim = StringField('Trim', validators=[Optional(), Length(max=128)])
    vin = StringField('VIN', validators=[Optional(), Length(max=17)])
    vin_decode_data = HiddenField(validators=[Optional(), Length(max=32768)])
    stock_number = StringField('Stock Number', validators=[Optional(), Length(max=32)])

    price = DecimalField('Price *', validators=[DataRequired(), NumberRange(min=0)])
    sale_price = DecimalField('Sale Price', validators=[Optional(), NumberRange(min=0)])
    market_value = DecimalField(
        'Retail Clean-Title Value (JD Power / NADAguides)',
        validators=[Optional(), NumberRange(min=0)],
        description=(
            'Look this vehicle up at jdpower.com/cars or nadaguides.com and enter the '
            'clean-title retail value here. When set higher than our price, the site '
            'shows shoppers an eye-catching "below retail" savings comparison.'
        ),
    )
    mileage = IntegerField('Mileage *', validators=[DataRequired(), NumberRange(min=0)])
    condition = SelectField('Condition', choices=[
        ('used', 'Used'),
        ('certified', 'Certified Pre-Owned'),
        ('rebuilt', 'Rebuilt Title'),
    ])
    title_status = SelectField('Title Status', choices=[
        ('clean', 'Clean Title'),
        ('rebuilt', 'Rebuilt Title'),
        ('salvage', 'Salvage Title'),
    ])
    reconstructed = SelectField('Reconstructed', choices=[
        ('auto', 'Automatic (yes when salvage)'),
        ('yes', 'Yes'),
        ('no', 'No'),
    ], default='auto', description=(
        'Used on MVR-181. Salvage titles are marked reconstructed unless you specifically select No.'
    ))
    status = SelectField('Status', choices=[
        ('available', 'Available'),
        ('pending', 'Pending'),
        ('sold', 'Sold'),
    ])
    is_coming_soon = BooleanField('Show in Coming Soon section')

    body_style = StringField('Body Style', validators=[Optional(), Length(max=64)])
    exterior_color = StringField('Exterior Color', validators=[Optional(), Length(max=64)])
    interior_color = StringField('Interior Color', validators=[Optional(), Length(max=64)])
    engine = StringField('Engine', validators=[Optional(), Length(max=128)])
    transmission = StringField('Transmission', validators=[Optional(), Length(max=128)])
    drivetrain = SelectField('Drivetrain', choices=[
        ('', '-- Select --'),
        ('FWD', 'FWD'),
        ('RWD', 'RWD'),
        ('AWD', 'AWD'),
        ('4WD', '4WD'),
    ], validators=[Optional()])
    fuel_type = StringField('Fuel Type', validators=[Optional(), Length(max=32)])
    mpg_city = IntegerField('MPG City', validators=[Optional(), NumberRange(min=0)])
    mpg_highway = IntegerField('MPG Highway', validators=[Optional(), NumberRange(min=0)])
    mpg_combined = IntegerField('MPG Combined', validators=[Optional(), NumberRange(min=0)])
    doors = IntegerField('Doors', validators=[Optional(), NumberRange(min=0)])
    passenger_capacity = IntegerField(
        'Passenger Capacity', validators=[Optional(), NumberRange(min=0)],
    )
    gvwr = StringField('Gross Vehicle Weight Rating', validators=[Optional(), Length(max=64)])

    description = TextAreaField('Description')
    features = TextAreaField('Features (comma-separated)')
    exterior_features = TextAreaField('Exterior Features')
    interior_features = TextAreaField('Interior Features')
    entertainment_features = TextAreaField('Entertainment Features')
    mechanical_features = TextAreaField('Mechanical Features')
    safety_features = TextAreaField('Safety Features')
    additional_specifications = TextAreaField('Additional Specifications')

    video_url = StringField(
        'Video Walkaround URL',
        validators=[Optional(), Length(max=500)],
        description='YouTube, Vimeo, or a direct .mp4/.webm link showing a walkaround of the vehicle.',
    )
    video_file = FileField(
        'Or Upload a Video File',
        description='Uploaded here is heavily compressed automatically (this VPS has limited disk space). Replaces the URL above.',
    )
    remove_video = BooleanField('Remove current video', default=False)

    seo_title = StringField('SEO Title', validators=[Optional(), Length(max=160)])
    seo_description = TextAreaField('SEO Description', validators=[Optional(), Length(max=320)])
    meta_keywords = StringField('Meta Keywords', validators=[Optional(), Length(max=255)])

    def validate_vin_decode_data(self, field):
        if not field.data:
            return
        try:
            decoded = json.loads(field.data)
        except json.JSONDecodeError as exc:
            raise ValidationError('VIN decoder data is invalid. Decode the VIN again.') from exc
        nhtsa_data = decoded.get('NHTSA') if isinstance(decoded, dict) else None
        decoded_vin = nhtsa_data.get('VIN') if isinstance(nhtsa_data, dict) else None
        if str(decoded_vin or '').upper() != str(self.vin.data or '').strip().upper():
            raise ValidationError('VIN decoder data must match the vehicle VIN.')

    images = FileField('Vehicle Images', render_kw={'multiple': True})

    # Facebook Page post on save (Marketplace auto-list is not available via public API)
    post_to_facebook = BooleanField(
        'Post to Facebook Page on save',
        default=False,
        description=(
            'Creates a Facebook Page post with photos/caption and a link to this listing. '
            'Does not create a Marketplace listing (Meta does not allow that via public API).'
        ),
    )

    submit = SubmitField('Save Vehicle')


class VehicleSaleForm(FlaskForm):
    sold_price = DecimalField(
        'Actual Amount Received ($)',
        validators=[Optional(), NumberRange(min=0, max=99999999.99)],
    )
    payment_method = SelectField('Payment Method', choices=[
        ('', '-- Select --'),
        ('cash', 'Cash'),
        ('cashiers_check', "Cashier's Check"),
        ('certified_check', 'Certified Check'),
        ('personal_check', 'Personal Check'),
        ('financing', 'Financing'),
        ('wire', 'Wire / Bank Transfer'),
        ('other', 'Other / Mixed Payment'),
    ], validators=[Optional()])
    salesperson = StringField('Salesperson', validators=[Optional(), Length(max=128)])
    sale_notes = TextAreaField('Sale Notes', validators=[Optional(), Length(max=20000)])
    buyer_id_images = FileField('Buyer ID Photos', render_kw={'multiple': True})
    scanned_documents = FileField('Scanned Documents', render_kw={'multiple': True})
    scanned_document_data = HiddenField()
    printer_label = StringField('Selected Printer', validators=[Optional(), Length(max=128)])
    submit = SubmitField('Save Sale Details')


class VehicleSaleReceiptForm(FlaskForm):
    buyer_name = StringField('Customer Name', validators=[Optional(), Length(max=128)])
    buyer_address = TextAreaField('Customer Address', validators=[Optional(), Length(max=512)])
    salesman = StringField('Salesman', validators=[Optional(), Length(max=128)])
    otd_price = DecimalField(
        'OTD Sale Price ($) *',
        validators=[InputRequired(), NumberRange(min=0, max=99999999.99)],
        description=(
            'Out-the-door sale price. The bill-of-sale price is '
            '(this amount − title and plate fees) / 1.03. Tax and those fees are separate.'
        ),
    )
    title_plate_fees = DecimalField(
        'Title & Plate Fees ($)',
        validators=[Optional(), NumberRange(min=0, max=99999999.99)],
    )
    sales_tax_amount = DecimalField(
        'Sales Tax ($)',
        validators=[Optional(), NumberRange(min=0, max=99999999.99)],
    )
    bill_of_sale_price = DecimalField(
        'Bill of Sale Price ($)',
        validators=[Optional(), NumberRange(min=0, max=99999999.99)],
    )
    document_fee = DecimalField(
        'Doc Fee ($)',
        validators=[Optional(), NumberRange(min=0, max=99999999.99)],
        default=0,
    )
    warranty_fee = DecimalField(
        'Warranty Fee ($)',
        validators=[Optional(), NumberRange(min=0, max=99999999.99)],
        default=0,
    )
    tags_fee = DecimalField(
        'Extra Tags Fee ($)',
        validators=[Optional(), NumberRange(min=0, max=99999999.99)],
        default=0,
        description='Added on top of the out-the-door price. Do not re-enter the plate fee already included in that price.',
    )
    other_charges_data = HiddenField()
    down_payment = DecimalField(
        'Down Payment ($)',
        validators=[Optional(), NumberRange(min=0, max=99999999.99)],
        default=0,
    )
    trade_allow = DecimalField(
        'Trade-Allow ($)',
        validators=[Optional(), NumberRange(min=0, max=99999999.99)],
        default=0,
    )
    payment_method = SelectField('Payment Method', choices=[
        ('', '-- Select --'),
        ('cash', 'Cash'),
        ('cashiers_check', "Cashier's Check"),
        ('certified_check', 'Certified Check'),
        ('personal_check', 'Personal Check'),
        ('financing', 'Financing'),
        ('wire', 'Wire / Bank Transfer'),
        ('other', 'Other / Mixed Payment'),
    ], validators=[Optional()])
    submit = SubmitField('Save and Preview Receipt')


class VehicleAcquisitionCostForm(FlaskForm):
    acquisition_cost = DecimalField(
        'Vehicle Purchase / Acquisition Cost',
        validators=[Optional(), NumberRange(min=0, max=99999999.99)],
    )
    submit = SubmitField('Save Acquisition Cost')


class RebuildCostEntryForm(FlaskForm):
    entry_id = HiddenField()
    category = SelectField('Cost Type *', choices=[
        ('parts', 'Parts & Materials'),
        ('labor', 'Labor'),
        ('service', 'Service / Repair'),
        ('supplies', 'Shop Supplies'),
        ('transport', 'Transport'),
        ('fees', 'Fees & Taxes'),
        ('other', 'Other'),
    ], validators=[DataRequired()])
    description = StringField(
        'Item or service *',
        validators=[DataRequired(), Length(max=180)],
    )
    vendor = StringField('Store / Provider', validators=[Optional(), Length(max=128)])
    purchase_date = DateField('Date', validators=[Optional()])
    quantity = DecimalField(
        'Quantity *',
        default=1,
        validators=[DataRequired(), NumberRange(min=0.01, max=100000)],
    )
    unit_cost = DecimalField(
        'Unit Cost *',
        validators=[DataRequired(), NumberRange(min=0, max=99999999.99)],
    )
    notes = TextAreaField('Notes', validators=[Optional(), Length(max=2000)])
    submit = SubmitField('Add Cost')


class ServiceRecordForm(FlaskForm):
    vehicle_id = SelectField('Vehicle *', coerce=int, validators=[DataRequired()])
    service_date = DateField('Service Date *', validators=[DataRequired()])
    mileage_at_service = IntegerField('Mileage at Service', validators=[Optional(), NumberRange(min=0)])
    service_type = StringField('Service Type *', validators=[DataRequired(), Length(max=128)])
    provider = StringField('Provider', validators=[Optional(), Length(max=128)])
    description = TextAreaField('Description')
    submit = SubmitField('Save Service Record')


class CarfaxReportForm(FlaskForm):
    vehicle_id = SelectField('Vehicle *', coerce=int, validators=[DataRequired()])
    report_date = DateField('Report Date', validators=[Optional()])
    accidents_reported = IntegerField('Accidents Reported', validators=[Optional(), NumberRange(min=0)])
    owners_reported = IntegerField('Owners Reported', validators=[Optional(), NumberRange(min=0)])
    summary = TextAreaField('Summary')
    report_file = FileField('CarFax PDF')
    report_url = StringField('External Report URL', validators=[Optional(), Length(max=512)])
    submit = SubmitField('Save CarFax Report')


class TestDriveForm(FlaskForm):
    vehicle_id = SelectField('Vehicle *', coerce=int, validators=[DataRequired()])
    customer_name = StringField('Customer Name *', validators=[DataRequired(), Length(max=128)])
    customer_phone = StringField('Phone', validators=[Optional(), Length(max=32)])
    customer_email = StringField('Email', validators=[Optional(), Email(), Length(max=120)])
    license_number = StringField("Driver's License #", validators=[Optional(), Length(max=64)])
    license_state = StringField('License State', validators=[Optional(), Length(max=32)])
    license_date_of_birth = DateField('Date of Birth', validators=[Optional()])
    license_expiration_date = DateField('Expiration Date', validators=[Optional()])
    license_address = StringField('License Address', validators=[Optional(), Length(max=255)])
    license_image = FileField("Driver's License Photo / Scan")
    license_image_data = HiddenField()  # base64 snapshot from in-browser camera capture, if used
    salesperson = StringField('Salesperson', validators=[Optional(), Length(max=128)])
    start_mileage = IntegerField('Starting Mileage *', validators=[DataRequired(), NumberRange(min=0)])
    notes = TextAreaField('Notes')
    submit = SubmitField('Check Out Vehicle')


class TestDriveReturnForm(FlaskForm):
    end_mileage = IntegerField('Returning Mileage *', validators=[DataRequired(), NumberRange(min=0)])
    notes = TextAreaField('Return Notes')
    submit = SubmitField('Mark Returned')


class TestDriveEditForm(FlaskForm):
    customer_name = StringField('Customer Name *', validators=[DataRequired(), Length(max=128)])
    customer_phone = StringField('Phone', validators=[Optional(), Length(max=32)])
    customer_email = StringField('Email', validators=[Optional(), Email(), Length(max=120)])
    license_number = StringField("Driver's License #", validators=[Optional(), Length(max=64)])
    license_state = StringField('License State', validators=[Optional(), Length(max=32)])
    license_date_of_birth = DateField('Date of Birth', validators=[Optional()])
    license_expiration_date = DateField('Expiration Date', validators=[Optional()])
    license_address = StringField('License Address', validators=[Optional(), Length(max=255)])
    license_image = FileField("Driver's License Photo / Scan")
    license_image_data = HiddenField()
    salesperson = StringField('Salesperson', validators=[Optional(), Length(max=128)])
    start_mileage = IntegerField('Starting Mileage *', validators=[DataRequired(), NumberRange(min=0)])
    end_mileage = IntegerField('Returning Mileage', validators=[Optional(), NumberRange(min=0)])
    status = SelectField('Status', choices=[
        ('out', 'Out'),
        ('returned', 'Returned'),
        ('cancelled', 'Cancelled'),
    ])
    notes = TextAreaField('Notes')
    submit = SubmitField('Save Test Drive')


class SiteSettingForm(FlaskForm):
    admin_two_factor_required = BooleanField('Require two-factor authentication for every admin')
    site_title = StringField('Site Title *', validators=[DataRequired(), Length(max=160)])
    site_tagline = StringField('Site Tagline', validators=[Optional(), Length(max=255)])
    meta_description = TextAreaField('Default Meta Description', validators=[Optional(), Length(max=500)])
    meta_keywords = TextAreaField('Meta Keywords', validators=[Optional(), Length(max=500)])
    about_text = TextAreaField('About Page Text')
    home_hero_title = StringField('Home Hero Title', validators=[Optional(), Length(max=255)])
    home_hero_subtitle = StringField('Home Hero Subtitle', validators=[Optional(), Length(max=500)])
    google_search_console = StringField(
        'Google Search Console Verification Meta Tag',
        validators=[Optional(), Length(max=512)],
        description='Paste the full meta tag or just the content token.',
    )
    google_analytics_id = StringField('Google Analytics 4 Measurement ID', validators=[Optional(), Length(max=32)])
    google_tag_id = StringField(
        'Google Tag Manager Container ID',
        validators=[Optional(), Length(max=32)],
        description='e.g. GTM-XXXXXXX. When set, GTM loads instead of the direct GA4 snippet.',
    )
    facebook_pixel_id = StringField(
        'Facebook / Meta Pixel ID',
        validators=[Optional(), Length(max=64)],
        description='Numeric Pixel ID for Meta ads conversion tracking.',
    )
    facebook_app_id = StringField(
        'Facebook App ID',
        validators=[Optional(), Length(max=64)],
        description='Meta app ID (Open Graph fb:app_id and developer console reference).',
    )
    facebook_page_id = StringField(
        'Facebook Page ID',
        validators=[Optional(), Length(max=64)],
        description='Numeric Page ID used for Graph API posts (Page → About, or Graph API Explorer).',
    )
    facebook_page_access_token = PasswordField(
        'Facebook Page Access Token',
        validators=[Optional(), Length(max=512)],
        description=(
            'Long-lived Page access token with pages_manage_posts, pages_read_engagement, '
            'and pages_show_list. Leave blank when saving to keep the current token.'
        ),
    )
    clear_facebook_page_access_token = BooleanField(
        'Clear saved Page access token',
        default=False,
        description='Remove the token stored in Admin Settings (env token still applies if set).',
    )
    facebook_page_posting_enabled = BooleanField(
        'Enable Facebook Page vehicle posts',
        default=False,
        description=(
            'When enabled, available vehicles can be posted to your Facebook Page. '
            'Marketplace listings still require manual paste (no public Marketplace create API).'
        ),
    )
    facebook_auto_post_on_create = BooleanField(
        'Auto-post new available vehicles to Facebook Page',
        default=False,
    )
    facebook_auto_post_on_edit = BooleanField(
        'Auto-post again when an available vehicle is edited',
        default=False,
        description='Creates a new Page post with updated details (does not edit the old post).',
    )
    twitter_handle = StringField('Twitter / X Handle', validators=[Optional(), Length(max=64)])
    instagram_url = StringField('Instagram URL', validators=[Optional(), Length(max=512)])
    facebook_url = StringField('Facebook URL', validators=[Optional(), Length(max=512)])
    youtube_url = StringField('YouTube URL', validators=[Optional(), Length(max=512)])
    google_business_url = StringField(
        'Google Business Profile URL',
        validators=[Optional(), Length(max=512)],
        description='Share or Maps link customers use to read/write Google reviews.',
    )
    google_place_id = StringField(
        'Google Place ID',
        validators=[Optional(), Length(max=128)],
        description='Required with GOOGLE_PLACES_LIVE_API_KEY to display live Google reviews.',
    )
    google_rating = StringField(
        'Google rating (1–5)',
        validators=[Optional(), Length(max=8)],
        description='Fallback rating for the website (e.g. 4.9).',
    )
    google_review_count = StringField(
        'Google review count',
        validators=[Optional(), Length(max=16)],
        description='Fallback Google review count for the website (e.g. 47).',
    )
    business_latitude = StringField('Business Latitude', validators=[Optional(), Length(max=32)])
    business_longitude = StringField('Business Longitude', validators=[Optional(), Length(max=32)])
    submit = SubmitField('Save Settings')


class ShopperRequestForm(FlaskForm):
    name = StringField('Full Name *', validators=[DataRequired(), Length(max=128)])
    email = StringField('Email *', validators=[DataRequired(), Email(), Length(max=120)])
    phone = StringField('Phone *', validators=[DataRequired(), Length(min=7, max=32)])
    honeypot = StringField('Website', validators=[Optional(), Length(max=100)])


class TestDriveRequestForm(ShopperRequestForm):
    appointment_at = SelectField('Requested time *', validators=[DataRequired()])
    notes = TextAreaField('Notes', validators=[Optional(), Length(max=1000)])
    submit = SubmitField('Request Test Drive')


class InventoryAlertForm(ShopperRequestForm):
    alert_type = SelectField('Alert me about *', validators=[DataRequired()])
    max_price = DecimalField(
        'Maximum price',
        places=2,
        validators=[Optional(), NumberRange(min=1, max=1000000)],
    )
    submit = SubmitField('Create Alert')


class InventorySearchAlertForm(ShopperRequestForm):
    """Notify me when inventory matches the shopper's current filters."""
    phone = StringField('Phone', validators=[Optional(), Length(max=32)])
    make = StringField('Make', validators=[Optional(), Length(max=64)])
    body_style = StringField('Body style', validators=[Optional(), Length(max=64)])
    title_status = SelectField(
        'Title status',
        choices=[
            ('', 'Any title'),
            ('clean', 'Clean title'),
            ('rebuilt', 'Rebuilt title'),
            ('salvage', 'Salvage title'),
        ],
        validators=[Optional()],
    )
    min_price = DecimalField(
        'Minimum price',
        places=2,
        validators=[Optional(), NumberRange(min=1, max=1000000)],
    )
    max_price = DecimalField(
        'Maximum price',
        places=2,
        validators=[Optional(), NumberRange(min=1, max=1000000)],
    )
    max_mileage = IntegerField(
        'Maximum mileage',
        validators=[Optional(), NumberRange(min=1, max=1000000)],
    )
    search_query = StringField('Keywords', validators=[Optional(), Length(max=128)])
    submit = SubmitField('Email me new matches')


class ContactForm(FlaskForm):
    name = StringField('Full Name *', validators=[DataRequired(), Length(max=128)])
    email = StringField('Email *', validators=[DataRequired(), Email(), Length(max=128)])
    phone = StringField('Phone', validators=[Optional(), Length(max=32)])
    message = TextAreaField('Message', validators=[Optional(), Length(max=5000)])
    vehicle_id = HiddenField(validators=[Optional()])
    # Honeypot — leave empty; bots often fill hidden fields
    honeypot = StringField('Website', validators=[Optional(), Length(max=100)])
    submit = SubmitField('Send Message')

    def validate_vehicle_id(self, field):
        if field.data in (None, ''):
            field.data = None
            return
        try:
            field.data = int(field.data)
        except (TypeError, ValueError):
            raise ValidationError('Invalid vehicle reference.')


class OutreachStopTextsForm(FlaskForm):
    phone = StringField('Mobile number *', validators=[DataRequired(), Length(max=32)])
    submit = SubmitField('Stop texts')


class ReviewForm(FlaskForm):
    author_name = StringField('Author Name *', validators=[DataRequired(), Length(max=128)])
    rating = SelectField('Rating *', coerce=int, choices=[
        (5, '5 Stars - Excellent'),
        (4, '4 Stars - Very Good'),
        (3, '3 Stars - Average'),
        (2, '2 Stars - Poor'),
        (1, '1 Star - Terrible'),
    ], validators=[DataRequired()])
    title = StringField('Review Title', validators=[Optional(), Length(max=160)])
    # Form field is "body"; model column is "content"
    body = TextAreaField('Review Body *', validators=[DataRequired(), Length(max=5000)])
    source = StringField(
        'Source',
        validators=[Optional(), Length(max=64)],
        description='Use "Google" for reviews copied from Google Business Profile.',
    )
    source_url = StringField('Original Review URL', validators=[Optional(), Length(max=1024)])
    is_approved = BooleanField('Approved', default=True)
    is_featured = BooleanField('Featured on homepage')
    submit = SubmitField('Save Review')

    def validate_source_url(self, field):
        from app.google_reviews import _review_url

        if not _review_url(field.data):
            raise ValidationError('Enter a valid HTTPS link to the original review.')


class BlogPostForm(FlaskForm):
    title = StringField('Title *', validators=[DataRequired(), Length(max=200)])
    excerpt = TextAreaField('Excerpt', validators=[Optional(), Length(max=320)])
    content = TextAreaField('Content *', validators=[DataRequired()])
    cover_image_url = StringField('Cover Image URL', validators=[Optional(), Length(max=500)])
    author_name = StringField('Author Name', validators=[Optional(), Length(max=128)])
    is_published = BooleanField('Published', default=False)
    seo_title = StringField('SEO Title', validators=[Optional(), Length(max=160)])
    seo_description = TextAreaField('SEO Description', validators=[Optional(), Length(max=320)])
    submit = SubmitField('Save Post')
