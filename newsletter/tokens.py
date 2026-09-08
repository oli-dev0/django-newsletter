from dataclasses import dataclass

from django.core import signing


CONFIRMATION_SALT = 'newsletter.confirmation.v1'
UNSUBSCRIBE_SALT = 'newsletter.unsubscribe.v1'
CONFIRMATION_PURPOSE = 'confirm'
UNSUBSCRIBE_PURPOSE = 'unsubscribe'
CONFIRMATION_MAX_AGE = 24 * 60 * 60


@dataclass(frozen=True)
class TokenLoadResult:
    payload: dict | None
    expired: bool = False


def make_confirmation_token(site_slug, public_id, confirmation_version):
    return signing.dumps(
        {
            'site': site_slug,
            'subscription': str(public_id),
            'version': confirmation_version,
            'purpose': CONFIRMATION_PURPOSE,
        },
        salt=CONFIRMATION_SALT,
    )


def make_unsubscribe_token(site_slug, public_id):
    return signing.dumps(
        {
            'site': site_slug,
            'subscription': str(public_id),
            'purpose': UNSUBSCRIBE_PURPOSE,
        },
        salt=UNSUBSCRIBE_SALT,
    )


def load_confirmation_token(token):
    try:
        payload = signing.loads(token, salt=CONFIRMATION_SALT, max_age=CONFIRMATION_MAX_AGE)
    except signing.SignatureExpired:
        return TokenLoadResult(None, expired=True)
    except signing.BadSignature:
        return TokenLoadResult(None)
    return TokenLoadResult(payload)


def load_unsubscribe_token(token):
    try:
        payload = signing.loads(token, salt=UNSUBSCRIBE_SALT)
    except signing.BadSignature:
        return TokenLoadResult(None)
    return TokenLoadResult(payload)
