# Newsletter decisions

## One reusable, site-scoped app

Use one `apps.newsletter` app and one Admin, with consent uniqueness and every
campaign scoped by `NewsletterSite`. This avoids duplicated newsletter systems
without mixing subscribers between products.

## Keep the core site registry authoritative

Database newsletter configuration adds editable content but does not define
host ownership. Public routes must match the settings-owned `SiteDefinition`.

## Double opt-in by default

New sites default to double opt-in. Versioned 24-hour tokens make resends
explicit and invalidate prior links while keeping repeat actions idempotent.

## Immediate unsubscribe by signed GET

This satisfies one-click withdrawal and works without an account. A link
scanner can trigger it; purpose-specific high-entropy tokens, idempotency,
no analytics, and safe result pages limit the residual risk.

## Django owns content and consent; Mailtrap transports

Local templates, subscriber state, campaigns, tokens, and delivery history stay
in Django. Mailtrap provides Transactional and Bulk SMTP transport/logs. This
keeps previews and delivery on the same rendering path.

## Mailtrap Bulk unsubscribe placeholder

Bulk campaign HTML uses Mailtrap's `__unsubscribe_url__` placeholder to prevent
Mailtrap from appending a duplicate footer. Mailtrap suppression remains the
provider safeguard, and its signed unsubscribe webhook mirrors the event into
the matching Django site subscription.

## Quiet human check instead of a CAPTCHA

Bots were submitting the subscribe form and triggering confirmation emails to
strangers, which hurts sender reputation. The form carries a signed timestamp
token; real visitors pass without seeing anything, and only rushed or
tokenless submissions answer a simple sum. No third-party CAPTCHA, cookies, or
stored visitor data are needed. The check runs before throttling and before any
email is queued.

## Purpose-separated, fail-closed streams

Confirmations use `transactional`; tests and campaigns use `bulk`. Missing or
unknown routing never falls back to the wrong stream.

## Durable bounded processing

Use `django-post-office`, one recipient per message, a renewable database
lease, bounded batches, durable attempt accounting, and explicit quotas. This
is simpler than adding a second worker/queue platform to the project.

## Snapshot campaign presentation

Capture sender, branding, subject, and content when sending starts. Template
footer presentation is deployed code, so it is not copied into campaign
snapshots. Site edits cannot silently alter an in-flight or historical
campaign.

## One optional stable-path featured image

Campaigns may reference one website-owned `NewsletterImage`. Process uploads
once into a maximum-1200-pixel WebP and discard the original. Keep a UUID-based
path stable across replacement, file removal, and restoration so a captured
campaign URL and protected relationship remain valid without introducing a
rendition hierarchy or media-library abstraction.

Treat file removal as a tombstone rather than deleting the row. This preserves
campaign history and makes restoration explicit. Because database transactions
cannot roll back filesystem writes, combine service-level restoration with an
Admin committed-state check and clear retry guidance.

## Automatic code-defined template families

Map each known website to one named confirmation, campaign, and preview family
in Django settings. Admin shows and previews the result but cannot choose or
edit it. This keeps brand presentation reviewable with the code that deploys
it and avoids database template markup.

Resolve the family when each message renders rather than copying a template
identity into the campaign snapshot. A deployed design correction therefore
applies to pending deliveries while the saved sender, branding, subject, and
campaign content remain stable.

An unregistered slug uses the named shared fallback and Admin labels that fact.
An explicit broken family never borrows another website's family.

## Validate the complete family and fail closed

Availability renders confirmation, campaign, preview, and shared plain-text
paths with synthetic content. Any invalid definition or render failure blocks
confirmation and campaign operations with safe operator-facing copy. This is
preferable to discovering a broken family after consent or campaign state has
already changed.

## Template-owned footers

Footer text and ordered footer links are deployed markup, not
`NewsletterSite` data. The included shared family keeps footer behavior minimal;
site-owned families may add reviewed, non-editable links in their deployed
templates.

## Preserve anonymized history on privacy deletion

Null delivery ownership and delete raw queue content while keeping delivery
states and attempt counts. This preserves operational history without retaining
the subscriber relation.

## Prefer native Django Admin behavior

Campaign/delivery sorting, multiple ordering, search, pagination, and website
filters use normal `ModelAdmin`, `ChangeList`, and `SimpleListFilter`
capabilities. The Campaign Delivery root is a compact campaign summary and the
selected campaign view shows real delivery rows.

## Family-owned email presentation

Each configured site and the shared fallback can own a separate HTML family
with its visual presentation defined in code.

## Deferred surfaces

- The fictional `primary_site` example remains English-only with unprefixed
  canonical newsletter routes; its language-prefixed routes are compatibility
  redirects.
- The Newsletter dashboard is implemented as a read-oriented, permission-scoped
  Admin page. Mutations remain in the existing model Admin pages; see
  [dashboard.md](./dashboard.md).
- There is no DRF API or mobile app. Mailtrap Bulk
  unsubscribe webhook synchronization is implemented; other provider events
  remain out of scope.
