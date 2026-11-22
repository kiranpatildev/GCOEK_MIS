from django.db import migrations


def seed_college_admin(apps, schema_editor):
    database = schema_editor.connection.alias
    roles = apps.get_model('authentication', 'Role').objects.using(database)
    permissions = apps.get_model('authentication', 'Permission').objects.using(database)
    mappings = apps.get_model('authentication', 'RolePermission').objects.using(database)
    role, _ = roles.get_or_create(codename='COLLEGE_ADMIN', defaults={
        'name': 'College Admin',
        'description': 'College-wide student, class, faculty role and admissions operations.',
    })
    for code, name, module in [
        ('college.overview', 'View college operations dashboard', 'college'),
        ('student.account_manage', 'Unlock student profiles and reset student passwords', 'student'),
        ('academic.class_manage', 'Manage classes across departments', 'academic'),
        ('faculty.role_manage', 'Manage faculty teaching roles', 'faculty'),
        ('student.view', 'View student profile and records', 'student'),
        ('faculty.view', 'View faculty profile and biodata', 'faculty'),
        ('academic.view', 'View departments, programs, divisions, and years', 'academic'),
        ('admissions.import', 'Upload and process government candidate lists', 'admissions'),
        ('admissions.view', 'View admission import batches and rows', 'admissions'),
        ('finance.fee_view', 'View fee configurations and student ledgers', 'finance'),
    ]:
        permission, _ = permissions.get_or_create(codename=code, defaults={'name': name, 'module': module})
        mappings.get_or_create(role=role, permission=permission)


class Migration(migrations.Migration):
    dependencies = [('authentication', '0001_initial')]
    # Preserve existing assignments and their audit history on an application rollback.
    operations = [migrations.RunPython(seed_college_admin, migrations.RunPython.noop)]
