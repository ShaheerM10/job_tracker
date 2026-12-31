from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    """The first version used a script in the user's Google account, whose connections can't be carried over."""
    dependencies = [migrations.swappable_dependency(settings.AUTH_USER_MODEL), ('jobs', '0014_email_tracking')]
    operations = [
        migrations.DeleteModel(name='MailConnection'),
        migrations.CreateModel(name='MailConnection', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('address', models.CharField(blank=True, max_length=254)),
            ('key', models.TextField()),
            ('zone', models.CharField(blank=True, max_length=60)),
            ('checked_at', models.DateTimeField(blank=True, null=True)),
            ('busy_until', models.DateTimeField(blank=True, null=True)),
            ('older', models.CharField(blank=True, max_length=200)),
            ('problem', models.CharField(blank=True, max_length=200)),
            ('lost', models.BooleanField(default=False)),
            ('created_at', models.DateTimeField(auto_now_add=True)),
            ('user', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='mail_connection', to=settings.AUTH_USER_MODEL)),
        ]),
    ]
