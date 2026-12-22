from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('packages', '0030_distribution_selection'),
    ]

    operations = [
        migrations.AddField(
            model_name='package',
            name='distribution_auto_select_pending',
            field=models.BooleanField(default=False),
        ),
    ]
