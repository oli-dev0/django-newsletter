# Newsletter HTTP and API contract

No DRF or public JSON API exists. The supported public contract is normal
server-rendered Django HTTP:

| Method | Path | Authentication | Result |
| --- | --- | --- | --- |
| `GET` | `/<language>/newsletter/<site>/subscribe/` | Public | Form or safe result page |
| `POST` | same | Public + CSRF | `400` bound form, safe result redirect, or unavailable page |
| `GET` | `/<language>/newsletter/<site>/confirm/<token>/` | Signed token | Confirmation result |
| `GET` | `/<language>/newsletter/<site>/unsubscribe/<token>/` | Signed token | Immediate unsubscribe result |
| `POST` | `/webhooks/mailtrap/` | Mailtrap HMAC signature | Accepts JSON/JSON Lines provider events; Bulk unsubscribe events are processed by the minute command |

The primary site's canonical equivalents are `/newsletter/subscribe/`,
`/newsletter/confirm/<token>/`, and `/newsletter/unsubscribe/<token>/`, with
the `primary_site` site fixed by the route. Legacy language-prefixed primary
paths return `308` redirects.

The site is derived from the URL and validated against the request host. It is
never accepted from a hidden field. Tokens contain no email address or
sequential database ID.

There is no pagination, filtering, versioning, JSON error schema,
`Accept-Language` API negotiation, or external client compatibility promise.
Django Admin URLs are private operational views, not an integration API.
The Mailtrap webhook is an external provider integration endpoint, not a public
client API: it requires the `Mailtrap-Signature` HMAC header, rejects malformed
or oversized payloads, and deduplicates events by `event_id`.
The configured JSON format uses Mailtrap's `{"events": [...]}` envelope;
JSON Lines remains supported for provider configurations that send one event per
line.
