import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """Lets a user keep several resumes. The one each user already has becomes the main one."""

    dependencies = [
        ('jobs', '0018_logo_sources'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField('resume', 'user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='resumes', to=settings.AUTH_USER_MODEL)),
        migrations.AddField('resume', 'is_main', models.BooleanField(default=True)),
        migrations.AlterField('resume', 'is_main', models.BooleanField(default=False)),
        migrations.AddField('resume', 'created_at', models.DateTimeField(auto_now_add=True, default=django.utils.timezone.now), preserve_default=False),
        migrations.AlterModelOptions('resume', options={'ordering': ['-is_main', '-created_at', '-pk']}),
        migrations.AddConstraint('resume', models.UniqueConstraint(condition=models.Q(('is_main', True)), fields=('user',), name='one_main_resume')),
    ]
