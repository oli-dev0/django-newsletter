import hashlib
import hmac
import json

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from .models import MailtrapWebhookEvent


MAX_WEBHOOK_BODY_BYTES = 512 * 1024
MAX_WEBHOOK_EVENTS = 500


def _signature_is_valid(body, signature):
    if not settings.NEWSLETTER_MAILTRAP_WEBHOOK_SECRET or not signature:
        return False
    expected = hmac.new(
        settings.NEWSLETTER_MAILTRAP_WEBHOOK_SECRET.encode(),
        body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def _parse_events(body):
    if len(body) > MAX_WEBHOOK_BODY_BYTES:
        raise ValueError('Webhook payload is too large.')
    try:
        decoded = body.decode('utf-8')
    except UnicodeDecodeError as error:
        raise ValueError('Webhook payload is not valid UTF-8.') from error

    stripped = decoded.lstrip()
    try:
        if stripped.startswith('[') or stripped.startswith('{'):
            payload = json.loads(decoded)
            if isinstance(payload, dict) and 'events' in payload:
                events = payload['events']
            elif isinstance(payload, dict):
                events = [payload]
            else:
                events = payload
        else:
            events = [json.loads(line) for line in decoded.splitlines() if line.strip()]
    except json.JSONDecodeError:
        try:
            events = [json.loads(line) for line in decoded.splitlines() if line.strip()]
        except json.JSONDecodeError as error:
            raise ValueError('Webhook payload is not valid JSON Lines or JSON.') from error
    if not isinstance(events, list) or not events or len(events) > MAX_WEBHOOK_EVENTS:
        raise ValueError('Webhook payload must contain between one and 500 events.')
    return events


@csrf_exempt
def mailtrap_webhook(request):
    if request.method != 'POST':
        return HttpResponse(status=405)
    if not settings.NEWSLETTER_MAILTRAP_WEBHOOK_ENABLED:
        return HttpResponse(status=404)
    body = request.body
    if not _signature_is_valid(body, request.headers.get('Mailtrap-Signature')):
        return HttpResponse('Invalid webhook signature.', status=400)
    try:
        events = _parse_events(body)
    except ValueError as error:
        return HttpResponse(str(error), status=400)

    rows = []
    for event in events:
        if not isinstance(event, dict):
            return HttpResponse('Invalid webhook event.', status=400)
        required = ('event_id', 'event', 'sending_stream', 'email', 'sending_domain_name')
        if any(not isinstance(event.get(field), str) or not event[field].strip() for field in required):
            return HttpResponse('Invalid webhook event.', status=400)
        rows.append(
            MailtrapWebhookEvent(
                event_id=event['event_id'].strip(),
                event=event['event'].strip().lower(),
                sending_stream=event['sending_stream'].strip().lower(),
                email=event['email'].strip().casefold(),
                sending_domain_name=event['sending_domain_name'].strip().lower().rstrip('.'),
            )
        )
    MailtrapWebhookEvent.objects.bulk_create(rows, ignore_conflicts=True)
    return JsonResponse({'accepted': len(rows)})
