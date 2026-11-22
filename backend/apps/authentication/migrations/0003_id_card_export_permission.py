from django.db import migrations


def add_id_card_export_permission(apps, schema_editor):
    """Grant the least-privilege ID-card export permission to the roles that
    already operate the HOD / College Admin export screens.

    The permission is intentionally separate from ``student.export``: the
    ID-card pack contains photos and signatures, so it must be grantable (and
    revocable) without also allowing general student-list exports.
    """
    database = schema_editor.connection.alias
    Permission = apps.get_model('authentication', 'Permission')
    Role = apps.get_model('authentication', 'Role')
    RolePermission = apps.get_model('authentication', 'RolePermission')

    permission, _ = Permission.objects.using(database).get_or_create(
        codename='student.id_card_export',
        defaults={
            'name': 'Export ID card data packs',
            'module': 'student',
        },
    )
    for role_code in ('COLLEGE_ADMIN', 'ADMIN_HEAD', 'HOD', 'SYSADMIN'):
        role = Role.objects.using(database).filter(codename=role_code).first()
        if role is not None:
            RolePermission.objects.using(database).get_or_create(
                role=role, permission=permission)


class Migration(migrations.Migration):
    dependencies = [('authentication', '0002_college_admin')]
    # Keep historical grants intact if the migration is rolled back.
    operations = [
        migrations.RunPython(add_id_card_export_permission, migrations.RunPython.noop),
    ]
