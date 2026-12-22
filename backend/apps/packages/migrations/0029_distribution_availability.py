from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('packages', '0028_cleanup_review'),
    ]

    operations = [
        migrations.AddField(
            model_name='package', name='direct_requirements',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='package', name='distribution_providers',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='package', name='distribution_checked_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='package', name='distribution_error',
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name='package', name='distribution_config',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='package', name='distribution_input_hash',
            field=models.CharField(blank=True, max_length=64),
        ),
    ]
