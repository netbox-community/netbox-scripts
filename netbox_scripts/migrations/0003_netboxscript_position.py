from django.db import migrations, models


def populate_positions(apps, schema_editor):
    """Copy each Script's position from the snapshot of the revision that last published it."""
    NetBoxScript = apps.get_model('netbox_scripts', 'NetBoxScript')
    ScriptProjectRevision = apps.get_model('netbox_scripts', 'ScriptProjectRevision')
    using = schema_editor.connection.alias
    scripts = NetBoxScript.objects.using(using).order_by()
    revisions = (
        ScriptProjectRevision.objects.using(using)
        .filter(pk__in=scripts.values('last_seen_revision'))
        .order_by()
        .only('discovered_scripts')
    )
    for revision in revisions.iterator(chunk_size=20):
        # Published snapshots were validated during activation.
        positions = {
            (record['module_path'], record['class_name']): record['position'] for record in revision.discovered_scripts
        }
        rows = list(scripts.filter(last_seen_revision=revision.pk).only('module_path', 'class_name'))
        for row in rows:
            row._position = positions.get((row.module_path, row.class_name))
        scripts.bulk_update(rows, ['_position'], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ('netbox_scripts', '0002_allow_data_source_root'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='netboxscript',
            options={'ordering': ('project__name', 'project_id', 'module_path', 'is_retired', '_position', 'class_name'), 'permissions': (('run', 'Can run a Script'), ('schedule', 'Can schedule a Script'))},
        ),
        migrations.AddField(
            model_name='netboxscript',
            name='_position',
            field=models.PositiveIntegerField(blank=True, editable=False, null=True),
        ),
        migrations.RunPython(populate_positions, migrations.RunPython.noop),
    ]
