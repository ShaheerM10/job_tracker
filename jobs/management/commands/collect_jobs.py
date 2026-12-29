"""Collect jobs from the companies in jobs/boards.txt. Find jobs starts this by itself; it can also be run by hand."""
import logging

from django.conf import settings
from django.core.management.base import BaseCommand

from jobs import boards


class Command(BaseCommand):
    help = 'Collect jobs from company job pages that are due a check.'

    def handle(self, *args, **options):
        handlers = [logging.StreamHandler()]
        try:
            handlers.append(logging.FileHandler(settings.BASE_DIR / 'collect.log', delay=True))
        except OSError:
            pass
        logging.basicConfig(level=logging.WARNING, format='%(asctime)s Collecting jobs: %(message)s', handlers=handlers)
        settings.DEBUG = False  # otherwise Django keeps a copy of every query
        with boards.only_one() as free:
            if not free:
                self.stdout.write('Jobs are already being collected.')
                return
            try:
                boards.collect()
            except KeyboardInterrupt:  # stopped with the server; it carries on next time
                return
        self.stdout.write(f"{boards.progress()['jobs']:,} jobs saved.")
