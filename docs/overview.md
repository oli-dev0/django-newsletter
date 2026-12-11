# Newsletter overview

## Purpose

`apps.newsletter` is a reusable Django app for site-scoped newsletter consent,
campaigns, delivery state, and unsubscribe handling. Multiple public websites
share one Admin and database while keeping subscribers and campaigns isolated
by `NewsletterSite`.

This extracted showcase uses three fictional site identifiers:
`primary_site`, `product_site`, and `secondary_site`. The primary-site example
also demonstrates optional canonical routes without a language prefix. A host
project should replace or remove these examples to match its own site registry.

## Main flows

1. A visitor submits a site-owned or shared subscribe form.
2. Django validates the site slug and request host, then checks CSRF, a
   honeypot, the human check, and database-backed email/IP throttles.
3. With double opt-in enabled, Django stores one pending site-scoped
   subscription and queues a transactional confirmation email.
4. A valid 24-hour, versioned confirmation token activates the subscription.
5. An administrator previews, tests, schedules, or sends a campaign. A draft
   campaign may include one optional site-owned featured image.
6. The processor creates and sends bounded, one-recipient bulk messages and
   reconciles durable delivery state.
7. Mailtrap replaces the campaign unsubscribe placeholder and sends signed
   unsubscribe events back to Django.
8. The processor applies a valid provider event to the matching site-scoped
   subscription idempotently.

## Permissions and privacy

- Public subscription uses a CSRF-protected POST.
- Confirmation and fallback unsubscribe routes use signed, purpose-separated,
  site-scoped tokens.
- Admin behavior follows Django model permissions. Subscriber privacy deletion
  requires delete permission.
- Raw IP addresses are not stored. Throttle evidence uses secret-key-backed
  HMAC digests.
- Privacy deletion removes the selected subscription and retained raw queue
  content while preserving anonymized delivery history.

## Documentation

- [HTTP contract](./api.md)
- [Backend and host-project contract](./tech-backend-web-api.md)
- [Database model](./database.md)
- [Admin dashboard](./dashboard.md)
- [Campaign delivery](./campaign-delivery.md)
- [Email templates](./email-templates.md)
- [Featured images](./featured-images.md)
- [Services and selectors](./services-selectors.md)
- [Locale behavior](./locale.md)
- [Design decisions](./decisions.md)
- [Focused tests](./tests-backend-web-api.md)

## Operational boundary

Delivery fails closed and defaults to disabled. Confirmation messages use a
transactional stream; campaign and test messages use a bulk stream. The host
deployment must run the processor every minute and cleanup daily. Provider,
database, storage, scheduled-job, and public-route behavior must be verified in
the integrated application; this showcase contains no deployment runbook.
