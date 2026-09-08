from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase

from apps.newsletter.tokens import (
    CONFIRMATION_MAX_AGE,
    load_confirmation_token,
    load_unsubscribe_token,
    make_confirmation_token,
    make_unsubscribe_token,
)


class NewsletterTokenTests(SimpleTestCase):
    def test_confirmation_token_is_valid_through_exact_24_hour_boundary(self):
        issued_at = 1_000_000
        with patch('django.core.signing.time.time', return_value=issued_at):
            token = make_confirmation_token('product_site', uuid4(), 1)

        with patch(
            'django.core.signing.time.time',
            return_value=issued_at + CONFIRMATION_MAX_AGE,
        ):
            at_boundary = load_confirmation_token(token)
        with patch(
            'django.core.signing.time.time',
            return_value=issued_at + CONFIRMATION_MAX_AGE + 1,
        ):
            after_boundary = load_confirmation_token(token)

        self.assertIsNotNone(at_boundary.payload)
        self.assertFalse(at_boundary.expired)
        self.assertIsNone(after_boundary.payload)
        self.assertTrue(after_boundary.expired)

    def test_confirmation_and_unsubscribe_tokens_are_not_interchangeable(self):
        public_id = uuid4()
        confirmation = make_confirmation_token('product_site', public_id, 1)
        unsubscribe = make_unsubscribe_token('product_site', public_id)

        self.assertIsNone(load_unsubscribe_token(confirmation).payload)
        self.assertIsNone(load_confirmation_token(unsubscribe).payload)
