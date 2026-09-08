import logging
from collections.abc import Mapping
from dataclasses import dataclass

from django.conf import settings
from django.template.loader import render_to_string


logger = logging.getLogger(__name__)

MESSAGE_KINDS = frozenset({'confirmation', 'campaign', 'preview'})
UNAVAILABLE_MESSAGE = 'The newsletter email template is unavailable.'
UNAVAILABLE_TEMPLATE_NAME = 'Unavailable email template'


class NewsletterEmailTemplateError(Exception):
    """Raised when the deployed newsletter email template cannot render."""

    def __init__(self):
        super().__init__(UNAVAILABLE_MESSAGE)


@dataclass(frozen=True)
class EmailTemplateDefinition:
    name: str
    confirmation: str
    campaign: str
    preview: str

    def path_for(self, message_kind):
        if message_kind not in MESSAGE_KINDS:
            raise ValueError(f'Unsupported newsletter email message kind: {message_kind!r}')
        return getattr(self, message_kind)


@dataclass(frozen=True)
class ResolvedEmailTemplate:
    definition: EmailTemplateDefinition
    uses_fallback: bool


@dataclass(frozen=True)
class EmailTemplateAvailability:
    name: str
    available: bool
    uses_fallback: bool


def _definition_from_mapping(value):
    if not isinstance(value, Mapping):
        raise ValueError('Template definition must be a mapping.')
    required = ('name', *MESSAGE_KINDS)
    if any(not isinstance(value.get(key), str) or not value[key].strip() for key in required):
        raise ValueError('Template definition is missing a required value.')
    return EmailTemplateDefinition(
        name=value['name'].strip(),
        confirmation=value['confirmation'].strip(),
        campaign=value['campaign'].strip(),
        preview=value['preview'].strip(),
    )


def _configured_definition(site_slug):
    registry = getattr(settings, 'NEWSLETTER_EMAIL_TEMPLATES', {})
    if not isinstance(registry, Mapping):
        raise ValueError('Newsletter email template registry must be a mapping.')
    if site_slug in registry:
        return registry[site_slug], False
    return getattr(settings, 'NEWSLETTER_DEFAULT_EMAIL_TEMPLATE', {}), True


def _safe_definition_name(site_slug):
    try:
        value, _uses_fallback = _configured_definition(site_slug)
    except Exception:
        return UNAVAILABLE_TEMPLATE_NAME
    if isinstance(value, Mapping) and isinstance(value.get('name'), str) and value['name'].strip():
        return value['name'].strip()
    return UNAVAILABLE_TEMPLATE_NAME


def resolve_email_template(site_slug):
    try:
        value, uses_fallback = _configured_definition(site_slug)
        definition = _definition_from_mapping(value)
    except Exception as error:
        logger.warning(
            'Newsletter email template definition is invalid for site %s (%s): %s',
            site_slug,
            _safe_definition_name(site_slug),
            error,
        )
        raise NewsletterEmailTemplateError from error
    return ResolvedEmailTemplate(definition=definition, uses_fallback=uses_fallback)


def get_email_template_identity(site_slug):
    """Return safe Admin identity data without exposing configuration details."""
    try:
        _value, uses_fallback = _configured_definition(site_slug)
    except Exception:
        return UNAVAILABLE_TEMPLATE_NAME, False
    return _safe_definition_name(site_slug), uses_fallback


def render_email_template(site_slug, message_kind, context):
    try:
        resolved = resolve_email_template(site_slug)
        template_path = resolved.definition.path_for(message_kind)
        return render_to_string(template_path, context)
    except NewsletterEmailTemplateError:
        raise
    except Exception as error:
        try:
            identity = resolve_email_template(site_slug).definition.name
        except NewsletterEmailTemplateError:
            identity = _safe_definition_name(site_slug)
        logger.exception('Newsletter email template render failed for site %s (%s)', site_slug, identity)
        raise NewsletterEmailTemplateError from error


def get_email_template_availability(site, render_preview=None):
    """Return site-scoped availability after rendering a representative context."""
    if render_preview is None:
        from .email_rendering import render_template_preview

        render_preview = render_template_preview
    name, uses_fallback = get_email_template_identity(site.site_slug)
    try:
        render_preview(site)
    except NewsletterEmailTemplateError:
        return EmailTemplateAvailability(name=name, available=False, uses_fallback=uses_fallback)
    return EmailTemplateAvailability(name=name, available=True, uses_fallback=uses_fallback)
