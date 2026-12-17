"""Create the dedicated internal-RPA access groups.

Membership is intentionally *not* backfilled: existing Django staff keep their
admin-site access but gain no RPA authority until an administrator explicitly
adds them to one of these groups.
"""
from django.conf import settings
from django.db import migrations

RPA_GROUPS = ('RPA Operators', 'RPA Approvers', 'RPA Managers')


def create_groups(apps, schema_editor):
    Group = apps.get_model('auth', 'Group')
    for name in RPA_GROUPS:
        Group.objects.get_or_create(name=name)


def remove_groups(apps, schema_editor):
    Group = apps.get_model('auth', 'Group')
    Group.objects.filter(name__in=RPA_GROUPS).delete()


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('automation', '0007_automationrequest_history_automationrequest_source_and_more'),
    ]

    operations = [
        migrations.RunPython(create_groups, remove_groups),
    ]
