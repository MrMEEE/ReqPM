from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('packages', '0027_git_requirement_metadata'),
    ]

    operations = [
        migrations.AddField(
            model_name='package',
            name='cleanup_keep',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='package',
            name='cleanup_candidate',
            field=models.BooleanField(default=False),
        ),
    ]
