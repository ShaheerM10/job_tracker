"""Collect jobs from the companies in jobs/boards.txt. Find jobs starts this by itself; it can also be run by hand."""
import logging
import time

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection

from jobs import boards, stapply


class Command(BaseCommand):
    help = 'Collect jobs from company job pages that are due a check.'

    def add_arguments(self, parser):
        parser.add_argument('--live', action='store_true', help='Read Workday here and save it to the live site, checking again every hour.')
        parser.add_argument('--file', action='store_true', help="Only add missing jobs from Stapply's daily file.")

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
            if options['file']:
                stapply.update(self.stdout.write)
                self.stdout.write(f"{boards.progress()['jobs']:,} jobs saved.")
                return
            try:
                while True:
                    if options['live']:
                        self.stdout.write('Collecting Workday jobs for the live site. Press Ctrl+C to stop.')
                    boards.collect()
                    if not options['live']:
                        break
                    self.stdout.write(f"Up to date: {boards.progress()['jobs']:,} jobs on the live site. Checking again in an hour.")
                    connection.close()
                    time.sleep(3600)
            except KeyboardInterrupt:  # stopped with the server; it carries on next time
                return
        self.stdout.write(f"{boards.progress()['jobs']:,} jobs saved.")
