from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('projects', '0009_project_enable_epel'),
    ]

    operations = [
        migrations.CreateModel(
            name='DependencyCleanupRequest',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('package_ids', models.JSONField(default=list)),
                ('status', models.CharField(db_index=True, default='pending', max_length=20)),
                ('detail', models.TextField(blank=True)),
                ('removed_names', models.JSONField(default=list)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('completed_at', models.DateTimeField(blank=True, null=True)),
                ('project', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='dependency_cleanups', to='projects.project',
                )),
            ],
        ),
    ]
