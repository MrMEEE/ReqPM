from django.db import migrations, models


def record_logged_pulls(apps, schema_editor):
    """Take the time of each project's last logged pull."""
    Project = apps.get_model('projects', 'Project')
    ProjectLog = apps.get_model('projects', 'ProjectLog')
    for project in Project.objects.all():
        pulled = (ProjectLog.objects
                  .filter(project=project, message__startswith='Repository cloned successfully')
                  .order_by('-timestamp').values_list('timestamp', flat=True).first())
        if pulled:
            Project.objects.filter(pk=project.pk).update(last_pulled_at=pulled)


class Migration(migrations.Migration):

    dependencies = [
        ("projects", "0014_project_source_update_graph_pending"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="last_pulled_at",
            field=models.DateTimeField(
                blank=True, help_text="When the source repository was last fetched", null=True,
            ),
        ),
        migrations.RunPython(record_logged_pulls, migrations.RunPython.noop),
    ]
