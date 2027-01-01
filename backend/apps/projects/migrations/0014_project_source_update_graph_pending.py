from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("projects", "0013_project_source_update_skipped"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="source_update_graph_pending",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
