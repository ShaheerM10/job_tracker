import logging

from django.db import DatabaseError, migrations, transaction

INDEXES = {'jobs_title_trigrams': ('jobs_boardjob', 'title'), 'jobs_skills_trigrams': ('jobs_boardjobtext', 'skills')}


def add(apps, schema_editor):
    """Without this, Postgres reads every job for each search. Searching still works if the server doesn't offer it."""
    if schema_editor.connection.vendor != 'postgresql':
        return
    try:
        with transaction.atomic(), schema_editor.connection.cursor() as c:
            c.execute('CREATE EXTENSION IF NOT EXISTS pg_trgm')
            for name, (table, column) in INDEXES.items():
                c.execute(f'CREATE INDEX IF NOT EXISTS {name} ON {table} USING gin (UPPER({column}::text) gin_trgm_ops)')
    except DatabaseError as e:
        logging.getLogger(__name__).warning('Searches will be slower: %s', e)


def remove(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        with schema_editor.connection.cursor() as c:
            for name in INDEXES:
                c.execute(f'DROP INDEX IF EXISTS {name}')


class Migration(migrations.Migration):
    dependencies = [('jobs', '0012_daily_file')]
    operations = [migrations.RunPython(add, remove)]
