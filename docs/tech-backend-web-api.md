# Newsletter backend and web implementation

## Architecture

The reusable `apps.newsletter` app owns models, forms, public views, token
signing, services, selectors, email rendering, Post Office integration, Admin,
and management commands. Site apps own their concrete page templates and CSS.

Important modules:

| Module | Responsibility |
| --- | --- |
| `models.py` | Site, image, consent, campaign, delivery, attempt, and lease persistence |
| `services.py` | All state-changing subscription and campaign workflows |
| `selectors.py` | Reusable site, campaign, and delivery reads |
| `views.py` / `forms.py` | Host-validated server-rendered public flows |
| `webhook_views.py` / `webhook_services.py` | Signed Mailtrap unsubscribe ingestion and consent synchronization |
| `abuse.py` | Signed form token and sum challenge for the subscribe form |
| `tokens.py` | Purpose-separated signed confirmation/unsubscribe tokens |
| `email_templates.py` | Settings-backed family resolution, identity, rendering, and safe availability errors |
| `email_rendering.py` | Sanitization, snapshots, and HTML/plain-text rendering |
| `image_services.py` | Featured-image validation, WebP processing, stable-path replacement, soft deletion, and restoration |
| `post_office_backend.py` | Queue purpose routing and Post Office status mapping |
| `admin.py` | Permission-checked operational UI |

There is no DRF API, HTMX flow, Alpine component, or client-side app. Mailtrap
Bulk unsubscribe events are accepted through a signed provider webhook.

## Routes and response contract

The host URL configuration can include `apps.newsletter.urls` inside
`i18n_patterns`. The extracted `primary_site` example additionally maps three
canonical unprefixed routes and redirects its language-prefixed compatibility
paths with `308`. Replace or remove this example for the host project's URL
contract. All three views validate both the site slug and request host.
Confirmation requires an active site and enabled delivery; unsubscribe
deliberately does not.

Subscribe POST returns a bound form with status `400` for validation errors.
Before any throttle record or email, the POST passes a human check
(`abuse.py`, built on the shared `apps.core.form_abuse` helpers, which are not
part of this showcase). The GET form carries a signed `form_token` recording
when it was shown. A submission passes silently when the token is valid, at
least 3 seconds old, and under an hour old. Otherwise (missing, tampered,
rushed, or stale) the view re-renders the form with a simple sum; the signed
`verification_token` is bound to the same nonce and valid for 10 minutes. A
wrong answer shows an error and a fresh sum.

Valid, throttled, or honeypot submissions redirect to a non-sensitive result
state. Transactional pages set:

```text
X-Robots-Tag: noindex, nofollow, noarchive
Cache-Control: no-store
Referrer-Policy: same-origin
```

## Email rendering and delivery

Rendering, template selection, snapshots, queue routing, processing, and
provider unsubscribe behavior are documented in
[email-templates.md](./email-templates.md) and
[campaign-delivery.md](./campaign-delivery.md).

SMTP handoff is narrowly at-least-once: a remote server may accept a message
before a crashed process records local success.

## Django Admin

The permission-scoped Newsletter dashboard is registered in both the normal
and development Admin sites through `NewsletterDashboardAdminSiteMixin`. Its
route, query, failure, and privacy contract is documented in
[dashboard.md](./dashboard.md).

Custom Admin views use `AdminSite.admin_view`. Consequential changes require
POST confirmation. `CampaignDelivery` is read-only and cannot be added,
changed, or deleted. Its root changelist uses one representative row per
campaign with ORM annotations; selecting a campaign shows its real recipient
rows. Native Django ordering, multi-ordering, search, pagination, and
`SimpleListFilter` website/status filters are preserved.

The subscription change form uses a project-owned fieldset template aligned
with Django 6.1's label, help, error, input, and checkbox structure. It keeps
the permission-checked “Send email” status control in the same business row.

Featured-image Admin behavior, storage, processing, permissions, and recovery
are documented in [featured-images.md](./featured-images.md).

## Configuration

Values not supplied at runtime use these settings defaults:

| Variable | Purpose | Default |
| --- | --- | --- |
| `NEWSLETTER_DELIVERY_ENABLED` | Global forms/sending kill switch | `False` |
| `NEWSLETTER_ALLOWED_FROM_ADDRESSES` | Sender activation allowlist | empty |
| `NEWSLETTER_CAMPAIGN_BATCH_SIZE` | New campaign deliveries per processor run | `20` |
| `NEWSLETTER_CAMPAIGN_DAILY_LIMIT` | Campaign attempts per day | `130` |
| `NEWSLETTER_CAMPAIGN_MONTHLY_LIMIT` | Campaign attempts per month | `3500` |
| `NEWSLETTER_DISPATCH_LEASE_SECONDS` | Processor lease lifetime | `180` |
| `NEWSLETTER_SUBSCRIBE_IP_LIMIT` | Allowed IP attempts per window/site | `10` |
| `NEWSLETTER_SUBSCRIBE_IP_WINDOW_SECONDS` | IP throttle window | `900` |
| `NEWSLETTER_SUBSCRIBE_EMAIL_LIMIT` | Allowed email attempts per window/site | `3` |
| `NEWSLETTER_SUBSCRIBE_EMAIL_WINDOW_SECONDS` | Email throttle window | `86400` |
| `NEWSLETTER_ATTEMPT_RETENTION_HOURS` | HMAC throttle evidence retention | `48` |
| `NEWSLETTER_POST_OFFICE_RETENTION_DAYS` | Raw email/log retention | `90` |
| `NEWSLETTER_PROVIDER_EVENT_RETENTION_DAYS` | Processed Mailtrap event retention | `90` |
| `NEWSLETTER_MAILTRAP_WEBHOOK_ENABLED` | Enable signed Mailtrap webhook | `False` |
| `NEWSLETTER_MAILTRAP_WEBHOOK_SECRET` | Mailtrap HMAC signing secret | empty |

Code settings, not environment variables, own template selection:

| Setting | Purpose |
| --- | --- |
| `NEWSLETTER_EMAIL_TEMPLATES` | Explicit named family per known `site_slug` |
| `NEWSLETTER_DEFAULT_EMAIL_TEMPLATE` | Named fallback family for an unregistered slug |

Each family mapping must contain non-empty `name`, `confirmation`, `campaign`,
and `preview` strings. Template paths are Django template names, not filesystem
paths supplied by an administrator.

Each SMTP stream has `HOST`, `PORT`, `USE_TLS`, `USE_SSL`, `USERNAME`,
`PASSWORD`, and `TIMEOUT` variables under `EMAIL_TRANSACTIONAL_*` and
`EMAIL_BULK_*`. The safe examples are in `.env.example`; passwords must remain
runtime-only. Production settings raise `ImproperlyConfigured` when delivery
is enabled without both streams or a sender allowlist.

`POST_OFFICE` uses a 25-message batch, one thread, three retries, a 15-minute
retry interval, and priority-first ordering.

## Host-project integration

The extracted app does not include project settings, dependency metadata,
Docker configuration, CI, deployment setup, or site-owned templates. The host
project must compile messages, collect static files, run migrations, configure
PostgreSQL and local-path-capable media storage, and provide the contracts in
the repository README. Production checks and provider verification belong to
that host project.

## Limitations

- Only Mailtrap Bulk unsubscribe events are synchronized; bounce, rejection,
  spam, and other provider events remain outside the application workflow.
- No public archive, segmentation, imports/exports, tracking, automation, or
  per-locale campaigns exist. Shared public pages may use the active locale,
  while email content remains English-only.
- The bulk Admin activation action updates selected site rows directly and
  does not rerun model validation. Use it only for records already saved and
  validated through the site form.
- Provider plan limits must be reviewed operationally; SMTP configuration
  alone cannot prove account capacity.
- Template changes are deployment changes. There is no Admin editor, database
  version, or per-campaign template pin.
- Newsletter image processing requires storage that exposes a safe local
  filesystem path. Database transactions cannot roll back filesystem writes;
  the service rollback and post-Admin consistency checks reduce this risk but
  do not provide a distributed transaction with storage.
