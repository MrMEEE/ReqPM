from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('projects', '0008_project_rhel_version_alter_project_rhel_versions'),
    ]

    operations = [
        migrations.AlterField(
            model_name='project',
            name='build_repositories',
            field=models.TextField(
                blank=True,
                help_text='Signed repositories, one per line: name|HTTPS base URL|HTTPS signing-key URL',
            ),
        ),
        migrations.AddField(
            model_name='project',
            name='enable_epel',
            field=models.BooleanField(
                default=False,
                help_text='Enable EPEL for builds and distribution availability checks',
            ),
        ),
    ]
