from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('releases', '0002_spec_template')]

    operations = [
        migrations.AddField(
            model_name='release', name='receptor_ref',
            field=models.CharField(blank=True, max_length=255, help_text='Receptor tag, branch or commit; empty selects the latest stable tag'),
        ),
        migrations.AddField(
            model_name='releasebuild', name='receptor_ref',
            field=models.CharField(blank=True, max_length=255),
        ),
        migrations.AddField(
            model_name='releasebuild', name='receptor_commit',
            field=models.CharField(blank=True, max_length=64),
        ),
        migrations.AddField(
            model_name='releasebuild', name='receptor_version',
            field=models.CharField(blank=True, max_length=100),
        ),
    ]
