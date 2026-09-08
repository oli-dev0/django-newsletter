from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from post_office import mail
from post_office.models import STATUS, Email, Log
from post_office.settings import get_sending_order


TRANSACTIONAL_PURPOSE = 'transactional'
BULK_PURPOSE = 'bulk'
_PURPOSE_BACKENDS = {
    TRANSACTIONAL_PURPOSE: 'transactional',
    BULK_PURPOSE: 'bulk',
}


@dataclass(frozen=True)
class QueueResult:
    email: Email


def _sender_headers(sender, headers):
    return headers or {}


def _backend_for_purpose(purpose):
    try:
        return _PURPOSE_BACKENDS[purpose]
    except KeyError as error:
        raise ValueError(f'Unsupported newsletter email purpose: {purpose!r}.') from error


def queue_email(*, sender, recipient, subject, message, html_message, purpose,
                headers=None, priority='high'):
    return mail.send(
        sender=sender,
        recipients=[recipient],
        subject=subject,
        message=message,
        html_message=html_message,
        headers=_sender_headers(sender, headers),
        priority=priority,
        backend=_backend_for_purpose(purpose),
    )


def queue_many_emails(messages):
    return mail.send_many([
        {
            'sender': item['sender'],
            'recipients': [item['recipient']],
            'subject': item['subject'],
            'message': item['message'],
            'html_message': item['html_message'],
            'headers': _sender_headers(item['sender'], item.get('headers')),
            'priority': item.get('priority', 'low'),
            'backend': _backend_for_purpose(item['purpose']),
        }
        for item in messages
    ])


def send_one_bounded_batch():
    return mail.send_queued(processes=1)


def record_campaign_delivery_attempts():
    from .models import CampaignDeliveryAttempt

    recorded_log_ids = CampaignDeliveryAttempt.objects.values('post_office_log_id')
    attempt_rows = [
        CampaignDeliveryAttempt(
            delivery_id=delivery_id,
            post_office_log_id=log_id,
            attempted_at=attempted_at,
        )
        for log_id, attempted_at, delivery_id in Log.objects.filter(
            email__newsletter_delivery__isnull=False,
        ).exclude(
            pk__in=recorded_log_ids,
        ).values_list(
            'pk',
            'date',
            'email__newsletter_delivery__pk',
        )
    ]
    if attempt_rows:
        CampaignDeliveryAttempt.objects.bulk_create(attempt_rows, ignore_conflicts=True)
    return len(attempt_rows)


def defer_campaign_emails_over_capacity(capacity, now=None):
    from .models import CampaignDelivery

    now = now or timezone.now()
    due_campaign_emails = Email.objects.filter(
        newsletter_delivery__status=CampaignDelivery.Status.QUEUED,
        status__in=[STATUS.queued, STATUS.requeued],
    ).filter(
        Q(scheduled_time__lte=now) | Q(scheduled_time__isnull=True),
    ).filter(
        Q(expires_at__gt=now) | Q(expires_at__isnull=True),
    ).order_by(*get_sending_order())

    capacity = max(0, capacity)
    allowed_ids = list(due_campaign_emails.values_list('pk', flat=True)[:capacity])
    excess = due_campaign_emails.exclude(pk__in=allowed_ids)
    next_utc_day = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return excess.update(scheduled_time=next_utc_day, last_updated=now)


def get_email_delivery_state(email):
    if email is None:
        return None
    if not isinstance(email, Email):
        email = Email.objects.get(pk=email)
    return {
        STATUS.queued: 'queued',
        STATUS.requeued: 'queued',
        STATUS.sent: 'sent',
        STATUS.failed: 'failed',
    }.get(email.status, 'queued')


def latest_failure_summary(email, max_length=500):
    if email is None:
        return ''
    log = email.logs.filter(status=STATUS.failed).order_by('-date', '-pk').first()
    if log is None:
        return ''
    summary = ' '.join(str(log.message).split())
    return summary[:max_length]


def requeue_failed_email(email):
    email.status = STATUS.queued
    # Keep admin retries out of a processor batch that has already applied its
    # campaign quota. The next minute's processor will admit or defer it.
    email.scheduled_time = timezone.now() + timedelta(minutes=1)
    email.number_of_retries = 0
    email.save(update_fields=['status', 'scheduled_time', 'number_of_retries', 'last_updated'])
    return email


def cleanup_post_office(cutoff):
    from post_office.utils import cleanup_expired_mails

    return cleanup_expired_mails(cutoff, delete_attachments=True)


def smtp_is_configured():
    return all(
        getattr(settings, name, '')
        for name in (
            'EMAIL_TRANSACTIONAL_HOST',
            'EMAIL_TRANSACTIONAL_USERNAME',
            'EMAIL_TRANSACTIONAL_PASSWORD',
            'EMAIL_BULK_HOST',
            'EMAIL_BULK_USERNAME',
            'EMAIL_BULK_PASSWORD',
        )
    )
