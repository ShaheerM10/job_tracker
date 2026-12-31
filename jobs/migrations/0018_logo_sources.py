from django.db import migrations, models


def mark(apps, schema_editor):
    """Everything stored so far came from Logo.dev."""
    Logo = apps.get_model('jobs', 'Logo')
    Logo.objects.update(asked=True)
    Logo.objects.exclude(image=b'').update(source='logo.dev')


class Migration(migrations.Migration):
    dependencies = [('jobs', '0017_logos')]
    operations = [
        migrations.AddField('logo', 'source', models.CharField(blank=True, default='', max_length=10), preserve_default=False),
        migrations.AddField('logo', 'site', models.CharField(blank=True, default='', max_length=253), preserve_default=False),
        migrations.AddField('logo', 'mark', models.CharField(blank=True, db_index=True, default='', max_length=64), preserve_default=False),
        migrations.AddField('logo', 'asked', models.BooleanField(default=False)),
        migrations.RunPython(mark, migrations.RunPython.noop),
    ]
