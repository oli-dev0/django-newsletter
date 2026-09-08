import logging

from django.conf import settings
from django.template.loader import render_to_string
from django.utils.safestring import mark_safe
from django.utils.translation import override
import nh3

from .email_templates import (
    NewsletterEmailTemplateError,
    get_email_template_availability,
    render_email_template,
)
from .models import NewsletterSite
from .tokens import make_confirmation_token, make_unsubscribe_token


logger = logging.getLogger(__name__)


ALLOWED_CONTENT_TAGS = {
    'a', 'blockquote', 'br', 'em', 'h2', 'h3', 'h4', 'img', 'li', 'ol', 'p', 'strong', 'ul'
}
ALLOWED_CONTENT_ATTRIBUTES = {
    'a': {'href', 'title'},
    'img': {'alt', 'height', 'src', 'width'},
}
ALLOWED_URL_SCHEMES = {'http', 'https', 'mailto'}


def sanitize_campaign_html(value):
    return nh3.clean(
        value,
        tags=ALLOWED_CONTENT_TAGS,
        attributes=ALLOWED_CONTENT_ATTRIBUTES,
        url_schemes=ALLOWED_URL_SCHEMES,
        strip_comments=True,
        link_rel=None,
    )


def _render_plain_text_template(site_slug, template_path, context):
    try:
        return render_to_string(template_path, context)
    except Exception as error:
        logger.exception('Newsletter plain-text email template render failed for site %s (%s)', site_slug, template_path)
        raise NewsletterEmailTemplateError from error


def _snapshot_from_site(site: NewsletterSite, campaign=None):
    # Template identity is deliberately absent: pending deliveries resolve the deployed family when rendered.
    snapshot = {
        'schema_version': 2 if campaign is not None else 1,
        'site_slug': site.site_slug,
        'name': site.name,
        'domain': site.domain,
        'sender_name': site.sender_name,
        'sender_email': site.sender_email,
        'reply_to_email': site.reply_to_email,
        'home_url': site.home_url,
        'privacy_url': site.privacy_url,
        'email_header_text': site.email_header_text,
        'email_logo_url': site.email_logo_url,
        'email_logo_alt': site.email_logo_alt,
    }
    if campaign is not None:
        snapshot.update({
            'subject': campaign.subject,
            'html_content': sanitize_campaign_html(campaign.html_content),
            'text_content': campaign.text_content.strip(),
        })
        image = getattr(campaign, 'featured_image', None)
        if image and image.file and image.file.storage.exists(image.file.name):
            snapshot['featured_image_url'] = _absolute_url(snapshot, image.file.url)
    return snapshot


def build_rendering_snapshot(site, campaign):
    return _snapshot_from_site(site, campaign)


def _absolute_url(snapshot, path):
    from urllib.parse import urlsplit

    parsed_path = urlsplit(path)
    if parsed_path.scheme and parsed_path.netloc:
        return path
    scheme = 'http' if settings.DEBUG else 'https'
    return f'{scheme}://{snapshot["domain"]}/{path.lstrip("/")}'


def render_confirmation_email(site, subscription):
    from django.urls import reverse

    token = make_confirmation_token(site.site_slug, subscription.public_id, subscription.confirmation_version)
    path = (
        f'/newsletter/confirm/{token}/'
        if site.site_slug == 'primary_site'
        else reverse('newsletter:confirm', kwargs={'site_slug': site.site_slug, 'token': token})
    )
    brand = _snapshot_from_site(site)
    context = {
        'site': site,
        'brand': brand,
        'confirmation_url': _absolute_url(brand, path),
    }
    with override('en'):
        html = render_email_template(site.site_slug, 'confirmation', context)
        text = _render_plain_text_template(site.site_slug, 'newsletter/email/confirmation.txt', context)
    return {
        'subject': f'Confirm your {site.name} newsletter subscription',
        'html_message': html,
        'message': text,
        'sender': f'{site.sender_name} <{site.sender_email}>',
        'headers': {'Reply-To': site.reply_to_email} if site.reply_to_email else {},
    }


def render_campaign_email(
    campaign,
    subscription=None,
    *,
    test=False,
    preview=False,
    preview_media_origin=None,
):
    from django.urls import reverse

    snapshot = (
        _snapshot_from_site(campaign.newsletter_site, campaign)
        if preview
        else campaign.rendering_snapshot or _snapshot_from_site(campaign.newsletter_site, campaign)
    )
    if preview and snapshot.get('featured_image_url'):
        image_url = campaign.featured_image.file.url
        snapshot['featured_image_url'] = (
            f'{preview_media_origin.rstrip("/")}/{image_url.lstrip("/")}'
            if preview_media_origin
            else _absolute_url(snapshot, image_url)
        )
    if subscription is None or preview:
        unsubscribe_url = f'{snapshot["home_url"].rstrip("/")}/newsletter-unsubscribe-preview/'
    else:
        token = make_unsubscribe_token(snapshot['site_slug'], subscription.public_id)
        path = (
            f'/newsletter/unsubscribe/{token}/'
            if snapshot['site_slug'] == 'primary_site'
            else reverse('newsletter:unsubscribe', kwargs={'site_slug': snapshot['site_slug'], 'token': token})
        )
        unsubscribe_url = _absolute_url(snapshot, path)

    context = {
        'brand': snapshot,
        'site': campaign.newsletter_site,
        'campaign_html': mark_safe(sanitize_campaign_html(snapshot.get('html_content', campaign.html_content))),
        'campaign_text': snapshot.get('text_content', campaign.text_content.strip()),
        'featured_image_url': snapshot.get('featured_image_url'),
        'unsubscribe_url': unsubscribe_url,
        'unsubscribe_href': '__unsubscribe_url__' if not preview else unsubscribe_url,
        'is_test': test,
    }
    with override('en'):
        html = render_email_template(snapshot['site_slug'], 'campaign', context)
        text = _render_plain_text_template(snapshot['site_slug'], 'newsletter/email/campaign.txt', context)
    subject = snapshot.get('subject', campaign.subject)
    if test:
        subject = f'[TEST] {subject}'
    return {
        'subject': subject,
        'html_message': html,
        'message': text,
        'sender': f'{snapshot["sender_name"]} <{snapshot["sender_email"]}>',
        'headers': {'Reply-To': snapshot['reply_to_email']} if snapshot.get('reply_to_email') else {},
    }


def render_template_preview(site):
    """Render a synthetic preview without constructing subscriber or delivery data."""
    brand = _snapshot_from_site(site)
    confirmation_url = _absolute_url(brand, '/newsletter-confirmation-preview/')
    unsubscribe_url = _absolute_url(brand, '/newsletter-unsubscribe-preview/')
    campaign_html = sanitize_campaign_html(
        '<h2>Example campaign content</h2>'
        '<p>This illustrative content demonstrates the saved website email identity.</p>'
        '<p><a href="https://example.com/newsletter-example/">Read the illustrative update</a></p>'
    )
    context = {
        'site': site,
        'brand': brand,
        'confirmation_url': confirmation_url,
        'unsubscribe_url': unsubscribe_url,
        'unsubscribe_href': unsubscribe_url,
        'campaign_html': mark_safe(campaign_html),
        'campaign_text': (
            'Email template preview\n\n'
            'This illustrative content demonstrates the saved website email identity.\n\n'
            f'Confirm the illustrative subscription:\n{confirmation_url}'
        ),
        'is_test': False,
    }
    with override('en'):
        # Validate every required family member so readiness cannot report a broken family as available.
        render_email_template(site.site_slug, 'confirmation', context)
        render_email_template(site.site_slug, 'campaign', context)
        html = render_email_template(site.site_slug, 'preview', context)
        _render_plain_text_template(site.site_slug, 'newsletter/email/confirmation.txt', context)
        text = _render_plain_text_template(site.site_slug, 'newsletter/email/campaign.txt', context)
    return {
        'subject': 'Newsletter email template preview',
        'html_message': html,
        'message': text,
        'sender': f'{site.sender_name} <{site.sender_email}>',
        'headers': {'Reply-To': site.reply_to_email} if site.reply_to_email else {},
    }


def get_template_availability(site):
    return get_email_template_availability(site, render_template_preview)
