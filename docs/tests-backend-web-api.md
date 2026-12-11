# Newsletter backend and web tests

## Included coverage

The extracted `tests/` folder contains 150 Django test methods:

| File | Tests | Main coverage |
| --- | ---: | --- |
| `test_admin.py` | 36 | Permissions, privacy deletion, actions, previews, filters, sorting, search, pagination, and read-only delivery history |
| `test_admin_dashboard.py` | 24 | Permission-scoped summaries, readiness, failure handling, links, caching, and noindex behavior |
| `test_email_templates.py` | 24 | Explicit families, fallback, safe failures, preview privacy, fail-closed workflows, and unsubscribe-link contracts |
| `test_images.py` | 14 | Upload validation, WebP conversion, stable paths, replacement, removal, restoration, snapshots, and permission scoping |
| `test_services.py` | 30 | Site validation, consent transitions, rendering, sanitization, queueing, quotas, retries, leases, and privacy deletion |
| `test_views.py` | 12 | Safe states, localized links, validation, throttling, honeypot, human check, inactive sites, CSRF, and host isolation |
| `test_commands.py` | 3 | Lease exclusion, release, and cleanup |
| `test_webhooks.py` | 5 | Parsing, signatures, unsubscribe synchronization, idempotency, and site isolation |
| `test_tokens.py` | 2 | Exact confirmation expiry boundary and token-purpose separation |

## Running the tests

These tests import `apps.newsletter` and require the host contracts listed in
the repository README. They cannot run from this extracted folder alone.

After copying the app and tests into a configured host project, run the focused
suite with the project's test settings, for example:

```text
DJANGO_SETTINGS_MODULE=config.settings.test python manage.py test tests.newsletter
```

Also run:

```text
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py collectstatic --noinput
ruff check apps/newsletter tests/newsletter
```

PostgreSQL coverage is important for delivery locking and migration behavior.
Run `compilemessages` before locale-dependent tests when compiled catalogs are
not produced by the host project's normal build.

## Verification boundary

The extracted Python files can be compiled independently, but the Django suite
requires the omitted host project, dependencies, settings, templates, and site
registry. Automated tests also do not establish real SMTP delivery, provider
account configuration, scheduled-job execution, browser rendering, email-client
layout, or production storage behavior.
