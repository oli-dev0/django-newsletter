from datetime import timedelta

from django.conf import settings
from django.core.signing import salted_hmac
from django.db import transaction
from django.utils import timezone

from apps.core.client_ip import get_trusted_client_ip

from .models import NewsletterSite, SubscriptionAttempt, normalize_email_address


EMAIL_HASH_SALT = 'newsletter.attempt.email.v1'
CLIENT_IP_HASH_SALT = 'newsletter.attempt.ip.v1'


def _hash_value(salt, value):
    return salted_hmac(salt, value, secret=settings.SECRET_KEY, algorithm='sha1').hexdigest()


def get_attempt_hashes(request, email):
    client_ip = get_trusted_client_ip(request, settings.ADMIN_HOST_TRUSTED_PROXY_CIDRS)
    return _hash_value(EMAIL_HASH_SALT, normalize_email_address(email)), _hash_value(CLIENT_IP_HASH_SALT, client_ip)


def record_allowed_attempt(site: NewsletterSite, request, email):
    email_hash, client_ip_hash = get_attempt_hashes(request, email)
    now = timezone.now()
    ip_cutoff = now - timedelta(seconds=settings.NEWSLETTER_SUBSCRIBE_IP_WINDOW_SECONDS)
    email_cutoff = now - timedelta(seconds=settings.NEWSLETTER_SUBSCRIBE_EMAIL_WINDOW_SECONDS)

    # Serialize attempts per site so concurrent requests cannot all pass the
    # count checks before any of them records an attempt.
    with transaction.atomic():
        locked_site = NewsletterSite.objects.select_for_update().get(pk=site.pk)
        attempts = SubscriptionAttempt.objects.filter(newsletter_site=locked_site)
        if attempts.filter(
            client_ip_hash=client_ip_hash,
            created_at__gte=ip_cutoff,
        ).count() >= settings.NEWSLETTER_SUBSCRIBE_IP_LIMIT:
            return False
        if attempts.filter(
            email_hash=email_hash,
            created_at__gte=email_cutoff,
        ).count() >= settings.NEWSLETTER_SUBSCRIBE_EMAIL_LIMIT:
            return False

        SubscriptionAttempt.objects.create(
            newsletter_site=locked_site,
            email_hash=email_hash,
            client_ip_hash=client_ip_hash,
        )
    return True
