import re
from urllib.parse import urlsplit
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import models
from django.utils.translation import gettext_lazy as _
from apps.core.sites import get_site_definition, normalize_host


DOMAIN_RE = re.compile(r'^[a-zA-Z0-9.-]+$')
ALLOWED_URL_SCHEMES = {'http', 'https'}


def normalize_email_address(value):
    return value.strip().casefold()


def normalize_newsletter_domain(value):
    value = value.strip().lower().rstrip('.')
    if not value or not DOMAIN_RE.fullmatch(value) or ':' in value or '/' in value:
        raise ValidationError('Enter a host name without a scheme, port, or path.')
    return value


def validate_http_url(value):
    parsed = urlsplit(value.strip())
    if parsed.scheme not in ALLOWED_URL_SCHEMES or not parsed.netloc or parsed.username or parsed.password:
        raise ValidationError('Use an absolute HTTP or HTTPS URL.')
    URLValidator(schemes=sorted(ALLOWED_URL_SCHEMES))(value)


class NewsletterSite(models.Model):
    site_slug = models.SlugField(max_length=50, unique=True)
    name = models.CharField(max_length=120)
    domain = models.CharField(max_length=255)
    sender_name = models.CharField(max_length=120)
    sender_email = models.EmailField(max_length=254)
    reply_to_email = models.EmailField(max_length=254, blank=True)
    is_active = models.BooleanField(default=False)
    double_opt_in = models.BooleanField(default=True)
    public_heading = models.CharField(max_length=160, default='Stay up to date')
    public_description = models.TextField(blank=True)
    confirmation_success_message = models.TextField(blank=True)
    home_url = models.URLField(max_length=500)
    privacy_url = models.URLField(max_length=500)
    email_header_text = models.CharField(max_length=160)
    email_logo_url = models.URLField(max_length=500, blank=True)
    email_logo_alt = models.CharField(max_length=160, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'pk']

    def __str__(self):
        return self.name

    def clean(self):
        errors = {}
        site_definition = get_site_definition(self.site_slug)
        if site_definition is None:
            errors['site_slug'] = 'Choose a configured public website.'
        else:
            try:
                self.domain = normalize_newsletter_domain(self.domain)
            except ValidationError as error:
                errors['domain'] = error.messages
            if self.domain and normalize_host(self.domain) not in site_definition.hosts:
                errors['domain'] = 'The domain must be an allowed public host for this website.'

            for field_name in ('home_url', 'privacy_url'):
                value = (getattr(self, field_name) or '').strip()
                try:
                    validate_http_url(value)
                except ValidationError as error:
                    errors[field_name] = error.messages
                    continue
                parsed = urlsplit(value)
                if normalize_host(parsed.hostname or '') not in site_definition.hosts:
                    errors[field_name] = 'The URL must belong to an allowed public host for this website.'
                elif not settings.DEBUG and parsed.scheme != 'https':
                    errors[field_name] = 'Use HTTPS outside local development.'

        allowed_senders = {normalize_email_address(address) for address in settings.NEWSLETTER_ALLOWED_FROM_ADDRESSES}
        if self.is_active and normalize_email_address(self.sender_email) not in allowed_senders:
            errors['sender_email'] = 'The sender address must be present in NEWSLETTER_ALLOWED_FROM_ADDRESSES before activation.'
        if self.email_logo_url and not self.email_logo_alt.strip():
            errors['email_logo_alt'] = 'Alternative text is required when a logo URL is configured.'
        if not self.email_header_text.strip():
            errors['email_header_text'] = 'Enter the email header identity.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.site_slug = self.site_slug.strip().lower()
        self.domain = self.domain.strip().lower().rstrip('.')
        self.sender_email = normalize_email_address(self.sender_email)
        self.reply_to_email = normalize_email_address(self.reply_to_email) if self.reply_to_email else ''
        return super().save(*args, **kwargs)


class NewsletterImage(models.Model):
    newsletter_site = models.ForeignKey(
        NewsletterSite,
        on_delete=models.PROTECT,
        related_name='images',
    )
    name = models.CharField(max_length=120)
    stable_path = models.CharField(max_length=255, unique=True, editable=False, blank=True)
    file = models.ImageField(max_length=255, upload_to='', blank=True, editable=False)
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_newsletter_images',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        verbose_name = 'image'
        verbose_name_plural = 'images'

    def __str__(self):
        return self.name or f'Image {self.pk}'

    @property
    def is_available(self):
        return bool(self.file and self.file.storage.exists(self.file.name))

    def clean(self):
        errors = {}
        if self.file and not self.stable_path:
            errors['stable_path'] = _('Available images must have a stable path.')
        elif self.file and self.file.name != self.stable_path:
            errors['file'] = _('The image file must use its stable path.')
        if self.file and (self.width <= 0 or self.height <= 0):
            errors['file'] = _('Available images must have processed dimensions.')
        if not self.file and (self.width or self.height):
            errors['width'] = _('Unavailable images must have zero dimensions.')
        if errors:
            raise ValidationError(errors)


class Subscription(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending confirmation'
        ACTIVE = 'active', 'Active'
        UNSUBSCRIBED = 'unsubscribed', 'Unsubscribed'

    class Source(models.TextChoices):
        PUBLIC_FORM = 'public_form', 'Public form'
        ADMIN = 'admin', 'Admin'

    public_id = models.UUIDField(default=uuid4, unique=True, editable=False)
    newsletter_site = models.ForeignKey(NewsletterSite, on_delete=models.PROTECT, related_name='subscriptions')
    email = models.EmailField(max_length=254)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    source = models.CharField(max_length=20, choices=Source.choices, default=Source.PUBLIC_FORM)
    confirmation_emails = models.ManyToManyField('post_office.Email', blank=True, related_name='+')
    confirmation_version = models.PositiveIntegerField(default=1)
    confirmation_requested_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    unsubscribed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['newsletter_site', 'email'], name='newsletter_site_email_unique'),
        ]
        indexes = [
            models.Index(fields=['newsletter_site', 'status', 'created_at'], name='newsletter_sub_status_created'),
        ]
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'{self.email} ({self.newsletter_site})'

    def clean(self):
        self.email = normalize_email_address(self.email)
        errors = {}
        if self.status == self.Status.PENDING:
            if self.confirmed_at or self.activated_at or self.unsubscribed_at:
                errors['status'] = 'Pending subscriptions cannot have completed lifecycle timestamps.'
        elif self.status == self.Status.ACTIVE:
            if not self.activated_at or self.unsubscribed_at:
                errors['status'] = 'Active subscriptions require activation and cannot be unsubscribed.'
        elif self.status == self.Status.UNSUBSCRIBED:
            if not self.unsubscribed_at:
                errors['status'] = 'Unsubscribed records require an unsubscribe timestamp.'
        if not self.confirmation_version:
            errors['confirmation_version'] = 'Confirmation version must be positive.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.email = normalize_email_address(self.email)
        return super().save(*args, **kwargs)


class SubscriptionAttempt(models.Model):
    newsletter_site = models.ForeignKey(NewsletterSite, on_delete=models.CASCADE, related_name='subscription_attempts')
    email_hash = models.CharField(max_length=64)
    client_ip_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['newsletter_site', 'email_hash', 'created_at'], name='newsletter_attempt_email'),
            models.Index(fields=['newsletter_site', 'client_ip_hash', 'created_at'], name='newsletter_attempt_ip'),
        ]


class Campaign(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        SCHEDULED = 'scheduled', 'Scheduled'
        QUEUED = 'queued', 'Queued'
        SENDING = 'sending', 'Sending'
        COMPLETED = 'completed', 'Completed'
        COMPLETED_WITH_FAILURES = 'completed_with_failures', 'Completed with failures'

    newsletter_site = models.ForeignKey(NewsletterSite, on_delete=models.PROTECT, related_name='campaigns')
    featured_image = models.ForeignKey(
        'NewsletterImage',
        on_delete=models.PROTECT,
        related_name='campaigns',
        null=True,
        blank=True,
    )
    subject = models.CharField(max_length=255)
    html_content = models.TextField()
    text_content = models.TextField()
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.DRAFT)
    scheduled_for = models.DateTimeField(null=True, blank=True)
    send_requested_at = models.DateTimeField(null=True, blank=True)
    sending_started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    target_count = models.PositiveIntegerField(null=True, blank=True)
    rendering_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    last_error = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['status', 'scheduled_for'], name='newsletter_campaign_due'),
            models.Index(fields=['newsletter_site', 'status', 'created_at'], name='newsletter_camp_site_status'),
        ]
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return self.subject or f'Campaign {self.pk}'

    def clean(self):
        errors = {}
        if self.featured_image_id and self.newsletter_site_id:
            image_site_id = self.featured_image.newsletter_site_id
            if image_site_id != self.newsletter_site_id:
                errors['featured_image'] = _('Choose an image owned by the campaign website.')
        if '\r' in self.subject or '\n' in self.subject:
            errors['subject'] = 'Subject lines cannot contain line breaks.'
        if not self.subject.strip():
            errors['subject'] = 'Enter a subject.'
        if not self.html_content.strip():
            errors['html_content'] = 'Enter HTML content.'
        if not self.text_content.strip():
            errors['text_content'] = 'Enter plain-text content.'
        if self.status == self.Status.SCHEDULED and not self.scheduled_for:
            errors['scheduled_for'] = 'Scheduled campaigns require a UTC date and time.'
        if self.status != self.Status.SCHEDULED and self.scheduled_for and self.status == self.Status.DRAFT:
            errors['scheduled_for'] = 'Draft campaigns cannot retain a schedule.'
        if errors:
            raise ValidationError(errors)


class CampaignDelivery(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        QUEUED = 'queued', 'Queued'
        SENT = 'sent', 'Sent'
        FAILED = 'failed', 'Failed'
        SKIPPED_UNSUBSCRIBED = 'skipped_unsubscribed', 'Skipped - unsubscribed'

    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name='deliveries')
    subscription = models.ForeignKey(Subscription, on_delete=models.SET_NULL, null=True, blank=True, related_name='campaign_deliveries')
    post_office_email = models.OneToOneField(
        'post_office.Email', on_delete=models.SET_NULL, null=True, blank=True, related_name='newsletter_delivery'
    )
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.PENDING)
    queued_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)
    skipped_at = models.DateTimeField(null=True, blank=True)
    manual_retry_count = models.PositiveIntegerField(default=0)
    last_error_summary = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['campaign', 'subscription'], name='newsletter_campaign_subscription_unique'),
        ]
        indexes = [
            models.Index(fields=['campaign', 'status', 'id'], name='newsletter_delivery_campaign'),
            models.Index(fields=['status', 'updated_at'], name='newsletter_delivery_status'),
        ]
        ordering = ['pk']
        verbose_name = 'Campaign delivery'
        verbose_name_plural = 'Campaign delivery'

    def __str__(self):
        return f'{self.campaign} / {self.status}'


class CampaignDeliveryAttempt(models.Model):
    delivery = models.ForeignKey(
        CampaignDelivery,
        on_delete=models.CASCADE,
        related_name='send_attempts',
    )
    post_office_log_id = models.PositiveBigIntegerField(unique=True)
    attempted_at = models.DateTimeField()

    class Meta:
        indexes = [
            models.Index(fields=['attempted_at'], name='newsletter_attempted_at'),
        ]
        ordering = ['attempted_at', 'pk']

    def __str__(self):
        return f'{self.delivery} / {self.attempted_at}'


class NewsletterDispatchLease(models.Model):
    name = models.CharField(max_length=50, unique=True, default='default')
    lease_token = models.UUIDField(null=True, blank=True)
    locked_until = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class MailtrapWebhookEvent(models.Model):
    event_id = models.CharField(max_length=255, unique=True)
    event = models.CharField(max_length=40)
    sending_stream = models.CharField(max_length=30)
    email = models.EmailField(max_length=254)
    sending_domain_name = models.CharField(max_length=255)
    received_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    processing_error = models.CharField(max_length=500, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['processed_at', 'received_at'], name='newsletter_provider_pending'),
        ]
        ordering = ['received_at', 'pk']

    def __str__(self):
        return f'{self.event} / {self.email}'
