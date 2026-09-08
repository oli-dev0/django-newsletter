# Newsletter locale behavior

## Public web

Shared newsletter URLs can live inside Django `i18n_patterns`; their active
language prefix is retained for subscribe, confirmation, unsubscribe,
recovery, and same-site home links. The `primary_site` example demonstrates an
optional English-only integration with canonical unprefixed routes and `308`
redirects from language-prefixed compatibility paths.

Shared public templates use Django gettext. This showcase includes a Serbian
Latin source catalog as an example. Its compiled `.mo` artifact is intentionally
excluded and should be produced with `compilemessages` in the host build.

No language is selected by IP address or geolocation.

## Email and editable content

Confirmation and campaign rendering explicitly uses English. Email subjects,
fixed shell copy, test markers, confirmation text, and unsubscribe text do not
follow the administrator's active language.

`NewsletterSite` presentation fields and `Campaign` content are single-value
data. There are no translation models or locale-specific campaign variants.

Translating email content or editable campaign/site data requires a separate
product design and data-model decision.
