"""Read connected Gmail accounts that are due. Trackr starts this by itself when somebody visits."""
from django.core.management.base import BaseCommand

from jobs import gmail


class Command(BaseCommand):
    help = 'Find applications and rejections in connected Gmail accounts.'

    def handle(self, *args, **options):
        gmail.read_due()
