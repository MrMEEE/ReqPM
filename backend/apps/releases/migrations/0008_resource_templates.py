from django.db import migrations, models


def forwards(apps, schema_editor):
    Release = apps.get_model('releases', 'Release')
    ReleaseBuild = apps.get_model('releases', 'ReleaseBuild')
    for release in Release.objects.all():
        if release.receptor_ref:
            release.template_parameters = {'receptor_ref': release.receptor_ref}
        # The AWX template now comes from the release resources; without them only
        # the generic template remains.
        if not release.spec_repo_url:
            release.spec_template = 'python'
        elif release.spec_template in ('awx', 'python'):
            release.spec_template = ''
        release.save(update_fields=['spec_template', 'template_parameters'])
    for build in ReleaseBuild.objects.exclude(receptor_version=''):
        build.details = {'Receptor': f'{build.receptor_version}: {build.receptor_ref} ({build.receptor_commit[:12]})'}
        build.save(update_fields=['details'])


class Migration(migrations.Migration):

    dependencies = [
        ('releases', '0007_release_git_credential_release_spec_repo_credential'),
    ]

    operations = [
        migrations.AlterField(
            model_name='release',
            name='spec_template',
            field=models.CharField(
                blank=True, default='', max_length=100,
                help_text='Template of the release resources (reqpm.yaml), or "python" for the '
                          'generic Python application',
            ),
        ),
        migrations.AddField(
            model_name='release',
            name='template_parameters',
            field=models.JSONField(blank=True, default=dict,
                                   help_text='Values for the parameters of the selected template'),
        ),
        migrations.AddField(
            model_name='releasebuild',
            name='details',
            field=models.JSONField(blank=True, default=dict,
                                   help_text='Extra information reported by the template'),
        ),
        migrations.AddField(
            model_name='releasebuild',
            name='template',
            field=models.JSONField(blank=True, null=True,
                                   help_text='Release resources template used by this build'),
        ),
        migrations.RunPython(forwards, migrations.RunPython.noop),
        migrations.RemoveField(model_name='release', name='receptor_ref'),
        migrations.RemoveField(model_name='releasebuild', name='receptor_ref'),
        migrations.RemoveField(model_name='releasebuild', name='receptor_commit'),
        migrations.RemoveField(model_name='releasebuild', name='receptor_version'),
    ]
