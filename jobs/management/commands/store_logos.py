"""Find and store company logos. Trackr starts this by itself when somebody visits."""
from django.core.management.base import BaseCommand

from jobs import logos


class Command(BaseCommand):
    help = "Store the logo of every company that hasn't been looked for yet."

    def add_arguments(self, parser):
        parser.add_argument('--wrong', nargs='+', metavar='COMPANY', help="Replace these companies' logos with Logo.dev's.")

    def handle(self, *args, **options):
        for company in options['wrong'] or []:
            row = logos.replace(company)
            self.stdout.write(f"{company}: {'replaced' if row and row.image else 'Logo.dev has none, or is out of credits'}")
        if not options['wrong']:
            logos.run(self.stdout.write)
