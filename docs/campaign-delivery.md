# Newsletter Campaign Delivery

Django owns subscriber consent, campaign state, recipient eligibility, durable
delivery history, retries, and privacy cleanup. Mailtrap transports messages and
reports provider events; it is not the source of truth for consent or campaign
state.

## Campaign lifecycle

Administrators preview, test, schedule, cancel, or request sending through
permission-checked Admin actions. Starting a campaign locks the campaign,
revalidates state and configuration, counts currently active subscribers for
that site, and freezes the rendering snapshot. Double-start and stale-form
paths fail closed.

The processor creates bounded one-recipient `CampaignDelivery` rows, rechecks
consent before queueing, and records `CampaignDeliveryAttempt` entries for
admission and provider outcomes. Queued work for a subscriber who later
unsubscribes is skipped before delivery.

## Processing and concurrency

`process_newsletter_mail` is the minute worker. A singleton database lease
prevents overlapping processors. The worker renews and releases the lease,
applies configured batch and quota limits, starts due campaigns, queues eligible
deliveries, reconciles Post Office state, completes terminal campaigns, and
processes accepted Mailtrap unsubscribe events.

Failed deliveries can be retried through the permission-checked Admin action.
Retry rechecks campaign state, site ownership, current consent, and attempt
limits. Durable attempt rows are the quota and audit boundary; provider logs do
not replace them.

`cleanup_newsletter_data` removes expired throttle evidence, retained raw Post
Office rows, and processed webhook records according to configured retention.
It preserves the durable anonymized campaign/delivery history required for
operations.

## Mailtrap boundary

Confirmation messages use the Transactional stream. Campaign, test, and bulk
delivery use the Bulk stream. Campaign HTML contains one provider unsubscribe
placeholder. Signed Mailtrap webhook requests are authenticated, stored
idempotently, and mapped by sending domain and normalized recipient to the
matching site subscription.

Provider failures remain visible through durable Django delivery state and raw
Post Office records during their retention window. Mailtrap logs support
diagnosis but cannot activate, unsubscribe, or delete arbitrary Django records.

## Privacy and permissions

Recipients always come from active subscriptions for the campaign's site.
Admin mutation uses normal model permissions; delivery history is read-only
apart from explicit retry actions. Site-scoped privacy deletion removes the
selected subscription and linked raw queue content while preserving anonymized
delivery history and leaving subscriptions on other sites unchanged.

## Configuration and operations

Delivery is disabled by default and fails closed when required site, sender,
template, backend, or provider configuration is unavailable. The host
deployment must run the minute processor and daily cleanup task in the deployed
application context. Environment configuration starts with the repository's
`.env.example`; release, rollback, and provider checks remain host-project
responsibilities.

## Implementation map

- Lifecycle and processor services: `apps/newsletter/services.py`
- Campaign/delivery selectors: `apps/newsletter/selectors.py`
- Queue/backend mapping: `apps/newsletter/post_office_backend.py`
- Commands: `management/commands/process_newsletter_mail.py` and
  `cleanup_newsletter_data.py`
- Mailtrap intake: `webhook_views.py`, `webhook_services.py`, `webhook_urls.py`
- Models: `Campaign`, `CampaignDelivery`, `CampaignDeliveryAttempt`,
  `MailtrapWebhookEvent`

## Tests

`tests/newsletter/test_services.py` covers state transitions, snapshots,
bounded queueing, quotas, retries, leases, and privacy deletion.
`test_commands.py` covers lease exclusion/release and cleanup.
`test_webhooks.py` covers request parsing, signatures, idempotency, Bulk
unsubscribe synchronization, and site isolation. Admin lifecycle and delivery
history are covered by `test_admin.py`.

PostgreSQL CI is important for locking behavior. Real provider delivery,
scheduled-task execution, and email-client rendering remain operational checks.
