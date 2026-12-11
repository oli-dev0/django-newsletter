from django.core.signing import loads

from apps.core import form_abuse
from apps.core.form_abuse import AbuseOutcome


FORM_TOKEN_SALT = 'newsletter.form-token'
VERIFICATION_TOKEN_SALT = 'newsletter.verification-token'
MIN_FORM_FILL_SECONDS = 3
FORM_TOKEN_MAX_AGE_SECONDS = 3600
VERIFICATION_MAX_AGE_SECONDS = 600


def create_form_token(*, nonce=None):
    return form_abuse.create_form_token(salt=FORM_TOKEN_SALT, nonce=nonce)


def _load_form_token(token, *, max_age=None):
    return loads(token, salt=FORM_TOKEN_SALT, max_age=max_age)


def inspect_form_token(token):
    return form_abuse.inspect_form_token(
        token,
        loader=_load_form_token,
        max_age=FORM_TOKEN_MAX_AGE_SECONDS,
        min_fill_seconds=MIN_FORM_FILL_SECONDS,
    )


def create_challenge():
    """Return a fresh form token and a sum question bound to the same nonce."""
    form_token = create_form_token()
    nonce = form_abuse.get_signed_form_nonce(form_token, loader=_load_form_token)
    return form_token, form_abuse.create_verification_challenge(nonce, salt=VERIFICATION_TOKEN_SALT)


def is_verified_human(*, form_token, verification_token, answer):
    """True when the form took a human amount of time or the sum was answered correctly."""
    state = inspect_form_token(form_token)
    if verification_token or answer not in (None, ''):
        return form_abuse.validate_verification(
            token=verification_token,
            answer=answer,
            submission_nonce=state.nonce,
            salt=VERIFICATION_TOKEN_SALT,
            max_age=VERIFICATION_MAX_AGE_SECONDS,
        )
    return state.outcome == AbuseOutcome.ALLOWED
