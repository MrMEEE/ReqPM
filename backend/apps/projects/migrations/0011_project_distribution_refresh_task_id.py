from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('projects', '0010_dependencycleanuprequest'),
    ]

    operations = [
        migrations.AddField(
            model_name='project',
            name='distribution_refresh_task_id',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
    ]
