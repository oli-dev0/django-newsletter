from django.core.management.base import BaseCommand

from apps.newsletter.services import cleanup_newsletter_data


class Command(BaseCommand):
    help = 'Remove expired newsletter throttle evidence and retained Post Office email rows.'

    def handle(self, *args, **options):
        attempts, emails, attachments, provider_events = cleanup_newsletter_data()
        self.stdout.write(
            f'Deleted {attempts} subscription-attempt rows, {emails} Post Office emails, '
            f'{attachments} attachments, and {provider_events} Mailtrap webhook events.'
        )
