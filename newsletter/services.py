from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from post_office.models import Email

from .email_rendering import (
    build_rendering_snapshot,
    get_template_availability,
    render_campaign_email,
    render_confirmation_email,
    sanitize_campaign_html,
)
from .email_templates import NewsletterEmailTemplateError
from .models import (
    Campaign,
    CampaignDelivery,
    CampaignDeliveryAttempt,
    NewsletterDispatchLease,
    Subscription,
    SubscriptionAttempt,
)
from .post_office_backend import (
    cleanup_post_office,
    get_email_delivery_state,
    latest_failure_summary,
    queue_email,
    queue_many_emails,
    record_campaign_delivery_attempts,
    requeue_failed_email,
    BULK_PURPOSE,
    TRANSACTIONAL_PURPOSE,
)
from .selectors import get_due_campaigns, get_retryable_failed_deliveries
from .tokens import (
    CONFIRMATION_PURPOSE,
    UNSUBSCRIBE_PURPOSE,
    load_confirmation_token,
    load_unsubscribe_token,
)
from .webhook_services import cleanup_mailtrap_webhook_events


CONFIRMATION_WINDOW = timedelta(hours=24)
MAX_ERROR_LENGTH = 500
CAMPAIGN_TEMPLATE_UNAVAILABLE_ERROR = _(
    "This campaign cannot be previewed, tested, scheduled, or sent because the website's email template is unavailable."
)


class NewsletterConfigurationError(Exception):
    pass


class CampaignWorkflowError(Exception):
    pass


@dataclass(frozen=True)
class SubscribeOutcome:
    code: str
    subscription: Subscription


@dataclass(frozen=True)
class TokenOutcome:
    code: str
    subscription: Subscription | None = None


def normalize_email_address(value):
    return value.strip().casefold()


def _safe_error(error):
    return ' '.join(str(error).split())[:MAX_ERROR_LENGTH]


def _ensure_delivery_enabled():
    if not settings.NEWSLETTER_DELIVERY_ENABLED:
        raise NewsletterConfigurationError('Newsletter delivery is disabled.')


def _ensure_active_site(site):
    _ensure_delivery_enabled()
    if not site.is_active:
        raise NewsletterConfigurationError('This newsletter is not available.')
    try:
        site.full_clean()
    except ValidationError as error:
        raise NewsletterConfigurationError('Newsletter sender configuration is incomplete.') from error


def _ensure_email_template_family_available(site):
    if not get_template_availability(site).available:
        raise NewsletterEmailTemplateError


def _queue_confirmation_email(site, subscription):
    try:
        _ensure_email_template_family_available(site)
        rendered = render_confirmation_email(site, subscription)
    except NewsletterEmailTemplateError as error:
        raise NewsletterConfigurationError('Newsletter email template is unavailable.') from error
    email = queue_email(
        sender=rendered['sender'],
        recipient=subscription.email,
        subject=rendered['subject'],
        message=rendered['message'],
        html_message=rendered['html_message'],
        headers=rendered['headers'],
        purpose=TRANSACTIONAL_PURPOSE,
        priority='high',
    )
    subscription.confirmation_emails.add(email)


def subscribe(site, email, source=Subscription.Source.PUBLIC_FORM, request_context=None):
    _ensure_active_site(site)
    normalized_email = normalize_email_address(email)
    now = timezone.now()

    try:
        with transaction.atomic():
            subscription, created = Subscription.objects.select_for_update().get_or_create(
                newsletter_site=site,
                email=normalized_email,
                defaults={'source': source, 'status': Subscription.Status.PENDING},
            )
            if created:
                if site.double_opt_in:
                    subscription.confirmation_requested_at = now
                    subscription.save(update_fields=['confirmation_requested_at', 'updated_at'])
                    _queue_confirmation_email(site, subscription)
                    return SubscribeOutcome('check-email', subscription)
                subscription.status = Subscription.Status.ACTIVE
                subscription.activated_at = now
                subscription.save(update_fields=['status', 'activated_at', 'updated_at'])
                return SubscribeOutcome('subscribed', subscription)

            if subscription.status == Subscription.Status.ACTIVE:
                return SubscribeOutcome('check-email' if site.double_opt_in else 'subscribed', subscription)

            if subscription.status == Subscription.Status.PENDING:
                requested_at = subscription.confirmation_requested_at
                if requested_at and now < requested_at + CONFIRMATION_WINDOW:
                    return SubscribeOutcome('check-email', subscription)
                subscription.confirmation_version += 1
                subscription.confirmation_requested_at = now
                subscription.confirmed_at = None
                subscription.activated_at = None
                subscription.source = source
                subscription.save(
                    update_fields=[
                        'confirmation_version', 'confirmation_requested_at', 'confirmed_at', 'activated_at', 'source', 'updated_at'
                    ]
                )
                _queue_confirmation_email(site, subscription)
                return SubscribeOutcome('check-email', subscription)

            if site.double_opt_in:
                subscription.status = Subscription.Status.PENDING
                subscription.confirmation_version += 1
                subscription.confirmation_requested_at = now
                subscription.confirmed_at = None
                subscription.activated_at = None
                subscription.unsubscribed_at = None
                subscription.source = source
                subscription.save(
                    update_fields=[
                        'status', 'confirmation_version', 'confirmation_requested_at', 'confirmed_at',
                        'activated_at', 'unsubscribed_at', 'source', 'updated_at'
                    ]
                )
                _queue_confirmation_email(site, subscription)
                return SubscribeOutcome('check-email', subscription)

            subscription.status = Subscription.Status.ACTIVE
            subscription.activated_at = now
            subscription.unsubscribed_at = None
            subscription.source = source
            subscription.save(update_fields=['status', 'activated_at', 'unsubscribed_at', 'source', 'updated_at'])
            return SubscribeOutcome('subscribed', subscription)
    except IntegrityError:
        # A concurrent request may win the site/email uniqueness race. Re-run the idempotent transition.
        return subscribe(site, normalized_email, source=source, request_context=request_context)


def resend_subscription_confirmation(subscription):
    with transaction.atomic():
        locked = Subscription.objects.select_for_update().select_related('newsletter_site').get(pk=subscription.pk)
        if locked.status != Subscription.Status.PENDING:
            raise CampaignWorkflowError('Only pending subscriptions can receive a confirmation email.')
        _ensure_active_site(locked.newsletter_site)
        locked.confirmation_version += 1
        locked.confirmation_requested_at = timezone.now()
        locked.save(update_fields=['confirmation_version', 'confirmation_requested_at', 'updated_at'])
        _queue_confirmation_email(locked.newsletter_site, locked)
        return locked


def confirm_subscription(site, token):
    if not site.is_active or not settings.NEWSLETTER_DELIVERY_ENABLED:
        return TokenOutcome('unavailable')
    try:
        site.full_clean()
    except ValidationError:
        return TokenOutcome('unavailable')
    loaded = load_confirmation_token(token)
    if loaded.payload is None:
        return TokenOutcome('expired' if loaded.expired else 'unavailable')
    payload = loaded.payload
    if payload.get('purpose') != CONFIRMATION_PURPOSE or payload.get('site') != site.site_slug:
        return TokenOutcome('unavailable')
    try:
        public_id = UUID(str(payload['subscription']))
        token_version = int(payload['version'])
    except (KeyError, TypeError, ValueError):
        return TokenOutcome('unavailable')

    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().filter(
            newsletter_site=site, public_id=public_id
        ).first()
        if subscription is None or subscription.confirmation_version != token_version:
            return TokenOutcome('unavailable')
        if subscription.status == Subscription.Status.ACTIVE:
            return TokenOutcome('already-confirmed', subscription)
        if subscription.status != Subscription.Status.PENDING:
            return TokenOutcome('unavailable', subscription)
        now = timezone.now()
        if not subscription.confirmation_requested_at or now > subscription.confirmation_requested_at + CONFIRMATION_WINDOW:
            return TokenOutcome('expired', subscription)
        subscription.status = Subscription.Status.ACTIVE
        subscription.confirmed_at = now
        subscription.activated_at = now
        subscription.save(update_fields=['status', 'confirmed_at', 'activated_at', 'updated_at'])
        return TokenOutcome('confirmed', subscription)


def unsubscribe(site, token):
    loaded = load_unsubscribe_token(token)
    if loaded.payload is None:
        return TokenOutcome('unavailable')
    payload = loaded.payload
    if payload.get('purpose') != UNSUBSCRIBE_PURPOSE or payload.get('site') != site.site_slug:
        return TokenOutcome('unavailable')
    try:
        public_id = UUID(str(payload['subscription']))
    except (KeyError, TypeError, ValueError):
        return TokenOutcome('unavailable')

    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().filter(
            newsletter_site=site, public_id=public_id
        ).first()
        if subscription is None:
            return TokenOutcome('unavailable')
        if subscription.status == Subscription.Status.UNSUBSCRIBED:
            return TokenOutcome('already-unsubscribed', subscription)
        if subscription.status != Subscription.Status.ACTIVE:
            return TokenOutcome('unavailable', subscription)
        subscription.status = Subscription.Status.UNSUBSCRIBED
        subscription.unsubscribed_at = timezone.now()
        subscription.save(update_fields=['status', 'unsubscribed_at', 'updated_at'])
        return TokenOutcome('unsubscribed', subscription)


def delete_subscription_data(subscription):
    with transaction.atomic():
        locked = Subscription.objects.select_for_update().get(pk=subscription.pk)
        record_campaign_delivery_attempts()
        email_ids = set(locked.confirmation_emails.values_list('pk', flat=True))
        delivery_qs = CampaignDelivery.objects.select_for_update().filter(subscription=locked)
        email_ids.update(delivery_qs.exclude(post_office_email=None).values_list('post_office_email_id', flat=True))
        delivery_qs.update(subscription=None, post_office_email=None)
        locked.confirmation_emails.clear()
        if email_ids:
            Email.objects.filter(pk__in=email_ids).delete()
        locked.delete()


def preview_campaign(campaign, *, preview_media_origin=None):
    try:
        _ensure_email_template_family_available(campaign.newsletter_site)
        return render_campaign_email(
            campaign,
            preview=True,
            preview_media_origin=preview_media_origin,
        )
    except NewsletterEmailTemplateError as error:
        raise CampaignWorkflowError(CAMPAIGN_TEMPLATE_UNAVAILABLE_ERROR) from error


def queue_test_campaign(campaign, recipient):
    _validate_campaign(campaign)
    try:
        rendered = render_campaign_email(campaign, test=True)
    except NewsletterEmailTemplateError as error:
        raise CampaignWorkflowError(CAMPAIGN_TEMPLATE_UNAVAILABLE_ERROR) from error
    return queue_email(
        sender=rendered['sender'],
        recipient=recipient,
        subject=rendered['subject'],
        message=rendered['message'],
        html_message=rendered['html_message'],
        headers=rendered['headers'],
        purpose=BULK_PURPOSE,
        priority='high',
    )


def _validate_campaign(campaign):
    _ensure_active_site(campaign.newsletter_site)
    if not campaign.subject.strip() or not campaign.text_content.strip():
        raise CampaignWorkflowError('Save a subject and plain-text content before sending.')
    sanitized = sanitize_campaign_html(campaign.html_content)
    if sanitized != campaign.html_content:
        raise CampaignWorkflowError('Campaign HTML contains unsupported markup.')
    try:
        _ensure_email_template_family_available(campaign.newsletter_site)
        render_campaign_email(campaign, preview=True)
    except NewsletterEmailTemplateError as error:
        raise CampaignWorkflowError(CAMPAIGN_TEMPLATE_UNAVAILABLE_ERROR) from error


def schedule_campaign(campaign, scheduled_for):
    _validate_campaign(campaign)
    if scheduled_for <= timezone.now():
        raise CampaignWorkflowError('Choose a future UTC date and time.')
    with transaction.atomic():
        locked = Campaign.objects.select_for_update().get(pk=campaign.pk)
        _ensure_active_site(locked.newsletter_site)
        if locked.status != Campaign.Status.DRAFT:
            raise CampaignWorkflowError('Only draft campaigns can be scheduled.')
        locked.status = Campaign.Status.SCHEDULED
        locked.scheduled_for = scheduled_for
        locked.last_error = ''
        locked.save(update_fields=['status', 'scheduled_for', 'last_error', 'updated_at'])
    return locked


def cancel_scheduled_campaign(campaign):
    with transaction.atomic():
        locked = Campaign.objects.select_for_update().get(pk=campaign.pk)
        if locked.status != Campaign.Status.SCHEDULED:
            raise CampaignWorkflowError('Only scheduled campaigns can be cancelled.')
        locked.status = Campaign.Status.DRAFT
        locked.scheduled_for = None
        locked.last_error = ''
        locked.save(update_fields=['status', 'scheduled_for', 'last_error', 'updated_at'])
    return locked


def request_campaign_send(campaign):
    _validate_campaign(campaign)
    no_recipient_error = None
    with transaction.atomic():
        locked = Campaign.objects.select_for_update().get(pk=campaign.pk)
        _ensure_active_site(locked.newsletter_site)
        if locked.status != Campaign.Status.DRAFT:
            raise CampaignWorkflowError('Only draft campaigns can be sent.')
        eligible_count = Subscription.objects.filter(
            newsletter_site=locked.newsletter_site, status=Subscription.Status.ACTIVE
        ).count()
        if not eligible_count:
            locked.last_error = 'No active subscribers are eligible for this campaign.'
            locked.save(update_fields=['last_error', 'updated_at'])
            no_recipient_error = locked.last_error
        else:
            locked.status = Campaign.Status.QUEUED
            locked.send_requested_at = timezone.now()
            locked.last_error = ''
            locked.save(update_fields=['status', 'send_requested_at', 'last_error', 'updated_at'])
    if no_recipient_error:
        raise CampaignWorkflowError(no_recipient_error)
    return locked


def start_campaign(campaign, now=None):
    now = now or timezone.now()
    with transaction.atomic():
        locked = Campaign.objects.select_for_update().select_related('newsletter_site').get(pk=campaign.pk)
        if locked.status not in {Campaign.Status.QUEUED, Campaign.Status.SCHEDULED}:
            return False
        if locked.status == Campaign.Status.SCHEDULED and (not locked.scheduled_for or locked.scheduled_for > now):
            return False
        try:
            _validate_campaign(locked)
            locked.full_clean()
        except (NewsletterConfigurationError, CampaignWorkflowError, ValidationError) as error:
            locked.status = Campaign.Status.DRAFT
            locked.last_error = _safe_error(error)
            locked.save(update_fields=['status', 'last_error', 'updated_at'])
            return False

        subscriptions = list(Subscription.objects.filter(
            newsletter_site=locked.newsletter_site, status=Subscription.Status.ACTIVE
        ).only('pk'))
        if not subscriptions:
            locked.status = Campaign.Status.DRAFT
            locked.last_error = 'No active subscribers are eligible for this campaign.'
            locked.save(update_fields=['status', 'last_error', 'updated_at'])
            return False

        locked.rendering_snapshot = build_rendering_snapshot(locked.newsletter_site, locked)
        deliveries = [CampaignDelivery(campaign=locked, subscription=subscription) for subscription in subscriptions]
        CampaignDelivery.objects.bulk_create(deliveries, ignore_conflicts=True)
        locked.target_count = CampaignDelivery.objects.filter(campaign=locked).count()
        locked.status = Campaign.Status.SENDING
        locked.sending_started_at = now
        locked.last_error = ''
        locked.save(update_fields=['rendering_snapshot', 'target_count', 'status', 'sending_started_at', 'last_error', 'updated_at'])
    return True


def queue_pending_campaign_deliveries(limit=None):
    limit = limit or settings.NEWSLETTER_CAMPAIGN_BATCH_SIZE
    candidates = list(CampaignDelivery.objects.filter(
        status=CampaignDelivery.Status.PENDING,
        campaign__status=Campaign.Status.SENDING,
    ).only('pk', 'subscription_id').order_by(
        'campaign__send_requested_at', 'pk'
    )[:limit])
    selected = []
    messages = []
    template_family_availability = {}
    now = timezone.now()
    with transaction.atomic():
        for candidate in candidates:
            # Match privacy deletion's subscription-then-delivery lock order
            # without joining the nullable subscription into FOR UPDATE.
            subscription = (
                Subscription.objects.select_for_update().filter(pk=candidate.subscription_id).first()
                if candidate.subscription_id
                else None
            )
            delivery = CampaignDelivery.objects.select_for_update().select_related(
                'campaign__newsletter_site'
            ).get(pk=candidate.pk)
            if (
                delivery.status != CampaignDelivery.Status.PENDING
                or delivery.campaign.status != Campaign.Status.SENDING
            ):
                continue
            if (
                subscription is None
                or delivery.subscription_id != subscription.pk
                or subscription.status != Subscription.Status.ACTIVE
            ):
                delivery.status = CampaignDelivery.Status.SKIPPED_UNSUBSCRIBED
                delivery.skipped_at = now
                delivery.save(update_fields=['status', 'skipped_at', 'updated_at'])
                continue
            delivery.status = CampaignDelivery.Status.QUEUED
            delivery.queued_at = now
            delivery.save(update_fields=['status', 'queued_at', 'updated_at'])
            try:
                site_id = delivery.campaign.newsletter_site_id
                if site_id not in template_family_availability:
                    template_family_availability[site_id] = get_template_availability(
                        delivery.campaign.newsletter_site
                    ).available
                if not template_family_availability[site_id]:
                    raise NewsletterEmailTemplateError
                rendered = render_campaign_email(delivery.campaign, subscription)
            except Exception as error:
                delivery.status = CampaignDelivery.Status.FAILED
                delivery.queued_at = None
                delivery.failed_at = now
                delivery.last_error_summary = _safe_error(error)
                delivery.save(update_fields=['status', 'queued_at', 'failed_at', 'last_error_summary', 'updated_at'])
                continue
            selected.append(delivery)
            messages.append({
                'sender': rendered['sender'],
                'recipient': subscription.email,
                'subject': rendered['subject'],
                'message': rendered['message'],
                'html_message': rendered['html_message'],
                'headers': rendered['headers'],
                'purpose': BULK_PURPOSE,
                'priority': 'low',
            })
        if not messages:
            return 0
        try:
            emails = queue_many_emails(messages)
        except Exception as error:
            summary = _safe_error(error)
            for delivery in selected:
                delivery.status = CampaignDelivery.Status.PENDING
                delivery.queued_at = None
                delivery.last_error_summary = summary
            CampaignDelivery.objects.bulk_update(selected, ['status', 'queued_at', 'last_error_summary', 'updated_at'])
            raise
        if len(emails) != len(selected):
            raise CampaignWorkflowError('The email queue returned an unexpected recipient count.')
        for delivery, email in zip(selected, emails):
            delivery.post_office_email = email
        CampaignDelivery.objects.bulk_update(selected, ['post_office_email', 'updated_at'])
    return len(selected)


def skip_queued_unsubscribed_deliveries():
    now = timezone.now()
    deliveries = list(CampaignDelivery.objects.filter(
        status=CampaignDelivery.Status.QUEUED,
        subscription__status__in=[Subscription.Status.UNSUBSCRIBED],
    ).select_related('post_office_email'))
    if not deliveries:
        return 0
    email_ids = [delivery.post_office_email_id for delivery in deliveries if delivery.post_office_email_id]
    with transaction.atomic():
        CampaignDelivery.objects.filter(pk__in=[delivery.pk for delivery in deliveries]).update(
            status=CampaignDelivery.Status.SKIPPED_UNSUBSCRIBED,
            skipped_at=now,
            post_office_email=None,
            updated_at=now,
        )
        if email_ids:
            Email.objects.filter(pk__in=email_ids).delete()
    return len(deliveries)


def reconcile_delivery_statuses():
    changed = 0
    for delivery in CampaignDelivery.objects.filter(post_office_email__isnull=False).select_related('post_office_email'):
        state = get_email_delivery_state(delivery.post_office_email)
        if state == 'sent' and delivery.status != CampaignDelivery.Status.SENT:
            delivery.status = CampaignDelivery.Status.SENT
            delivery.sent_at = delivery.post_office_email.last_updated
            delivery.save(update_fields=['status', 'sent_at', 'updated_at'])
            changed += 1
        elif state == 'failed' and delivery.status != CampaignDelivery.Status.FAILED:
            delivery.status = CampaignDelivery.Status.FAILED
            delivery.failed_at = delivery.post_office_email.last_updated
            delivery.last_error_summary = latest_failure_summary(delivery.post_office_email)
            delivery.save(update_fields=['status', 'failed_at', 'last_error_summary', 'updated_at'])
            changed += 1
        elif state == 'queued' and delivery.status != CampaignDelivery.Status.QUEUED:
            delivery.status = CampaignDelivery.Status.QUEUED
            delivery.save(update_fields=['status', 'updated_at'])
            changed += 1
    return changed


def retry_failed_deliveries(campaign):
    _ensure_active_site(campaign.newsletter_site)
    with transaction.atomic():
        locked_campaign = Campaign.objects.select_for_update().select_related('newsletter_site').get(pk=campaign.pk)
        if locked_campaign.status not in {Campaign.Status.COMPLETED_WITH_FAILURES, Campaign.Status.SENDING}:
            raise CampaignWorkflowError('This campaign has no retryable failed deliveries.')
        try:
            _ensure_email_template_family_available(locked_campaign.newsletter_site)
        except NewsletterEmailTemplateError as error:
            raise CampaignWorkflowError(CAMPAIGN_TEMPLATE_UNAVAILABLE_ERROR) from error
        deliveries = list(get_retryable_failed_deliveries(locked_campaign))
        eligible = 0
        for delivery in deliveries:
            if delivery.subscription is None or delivery.subscription.status != Subscription.Status.ACTIVE:
                delivery.status = CampaignDelivery.Status.SKIPPED_UNSUBSCRIBED
                delivery.skipped_at = timezone.now()
                delivery.save(update_fields=['status', 'skipped_at', 'updated_at'])
                continue
            if delivery.post_office_email_id:
                email = delivery.post_office_email
            else:
                try:
                    rendered = render_campaign_email(locked_campaign, delivery.subscription)
                except NewsletterEmailTemplateError as error:
                    raise CampaignWorkflowError(CAMPAIGN_TEMPLATE_UNAVAILABLE_ERROR) from error
                email = queue_email(
                    sender=rendered['sender'], recipient=delivery.subscription.email, subject=rendered['subject'],
                    message=rendered['message'], html_message=rendered['html_message'], headers=rendered['headers'],
                    priority='low', purpose=BULK_PURPOSE,
                )
                delivery.post_office_email = email
            requeue_failed_email(email)
            delivery.status = CampaignDelivery.Status.QUEUED
            delivery.queued_at = timezone.now()
            delivery.failed_at = None
            delivery.manual_retry_count += 1
            delivery.last_error_summary = ''
            delivery.save(update_fields=[
                'post_office_email', 'status', 'queued_at', 'failed_at', 'manual_retry_count', 'last_error_summary', 'updated_at'
            ])
            eligible += 1
        if eligible:
            locked_campaign.status = Campaign.Status.SENDING
            locked_campaign.completed_at = None
            locked_campaign.last_error = ''
            locked_campaign.save(update_fields=['status', 'completed_at', 'last_error', 'updated_at'])
    return eligible


def complete_finished_campaigns():
    completed = 0
    for campaign in Campaign.objects.filter(status=Campaign.Status.SENDING):
        statuses = set(campaign.deliveries.values_list('status', flat=True))
        if not statuses or statuses & {CampaignDelivery.Status.PENDING, CampaignDelivery.Status.QUEUED}:
            continue
        campaign.status = (
            Campaign.Status.COMPLETED_WITH_FAILURES
            if CampaignDelivery.Status.FAILED in statuses
            else Campaign.Status.COMPLETED
        )
        campaign.completed_at = timezone.now()
        campaign.save(update_fields=['status', 'completed_at', 'updated_at'])
        completed += 1
    return completed


def acquire_dispatch_lease():
    now = timezone.now()
    locked_until = now + timedelta(seconds=settings.NEWSLETTER_DISPATCH_LEASE_SECONDS)
    token = uuid4()
    try:
        with transaction.atomic():
            NewsletterDispatchLease.objects.get_or_create(name='default')
            updated = NewsletterDispatchLease.objects.filter(name='default').filter(
                Q(locked_until__isnull=True) | Q(locked_until__lt=now)
            ).update(lease_token=token, locked_until=locked_until, updated_at=now)
            return token if updated else None
    except IntegrityError:
        return None


def release_dispatch_lease(token):
    NewsletterDispatchLease.objects.filter(name='default', lease_token=token).update(
        lease_token=None, locked_until=None, updated_at=timezone.now()
    )


def renew_dispatch_lease(token):
    now = timezone.now()
    locked_until = now + timedelta(seconds=settings.NEWSLETTER_DISPATCH_LEASE_SECONDS)
    return NewsletterDispatchLease.objects.filter(
        name='default',
        lease_token=token,
    ).update(
        locked_until=locked_until,
        updated_at=now,
    ) == 1


def campaign_capacity_remaining(now=None):
    now = now or timezone.now()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    day_used = CampaignDeliveryAttempt.objects.filter(attempted_at__gte=day_start).count()
    month_used = CampaignDeliveryAttempt.objects.filter(attempted_at__gte=month_start).count()
    return max(0, min(settings.NEWSLETTER_CAMPAIGN_DAILY_LIMIT - day_used, settings.NEWSLETTER_CAMPAIGN_MONTHLY_LIMIT - month_used))


def start_due_campaigns(now=None):
    now = now or timezone.now()
    started = 0
    for campaign in get_due_campaigns(now):
        if start_campaign(campaign, now=now):
            started += 1
    return started


def cleanup_newsletter_data():
    attempts_cutoff = timezone.now() - timedelta(hours=settings.NEWSLETTER_ATTEMPT_RETENTION_HOURS)
    deleted_attempts, _ = SubscriptionAttempt.objects.filter(created_at__lt=attempts_cutoff).delete()
    reconcile_delivery_statuses()
    record_campaign_delivery_attempts()
    cutoff = timezone.now() - timedelta(days=settings.NEWSLETTER_POST_OFFICE_RETENTION_DAYS)
    deleted_emails, deleted_attachments = cleanup_post_office(cutoff)
    deleted_provider_events = cleanup_mailtrap_webhook_events()
    return deleted_attempts, deleted_emails, deleted_attachments, deleted_provider_events
