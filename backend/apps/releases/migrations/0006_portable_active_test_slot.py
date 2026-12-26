from django.db import migrations, models
from django.db.models import Q


def clear_inactive_slots(apps, schema_editor):
    test = apps.get_model('releases', 'ReleaseTest')
    test.objects.using(schema_editor.connection.alias).filter(active=False).update(slot=None)


def restore_inactive_slots(apps, schema_editor):
    test = apps.get_model('releases', 'ReleaseTest')
    test.objects.using(schema_editor.connection.alias).filter(active=False).update(slot=1)


class Migration(migrations.Migration):
    dependencies = [
        ('releases', '0005_release_resources_label'),
    ]

    operations = [
        migrations.RemoveConstraint(model_name='releasetest', name='one_active_release_test'),
        migrations.AlterField(
            model_name='releasetest', name='slot',
            field=models.PositiveSmallIntegerField(default=1, editable=False, null=True),
        ),
        migrations.RunPython(clear_inactive_slots, restore_inactive_slots),
        migrations.AlterField(
            model_name='releasetest', name='slot',
            field=models.PositiveSmallIntegerField(default=1, editable=False, null=True, unique=True),
        ),
        migrations.AddConstraint(
            model_name='releasetest',
            constraint=models.CheckConstraint(
                check=Q(active=True, slot__isnull=False, slot=1) | Q(active=False, slot__isnull=True),
                name='release_test_active_slot',
            ),
        ),
    ]
