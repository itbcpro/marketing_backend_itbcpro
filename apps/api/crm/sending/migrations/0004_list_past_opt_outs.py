"""Put the address of everyone who already opted out of email on the suppression list."""

from django.db import migrations

from core import tenancy

NOTE = "past opt-out"


def forwards(apps, schema_editor):
    workspaces = apps.get_model("workspaces", "Workspace")
    states = apps.get_model("crm_consent", "ConsentState")
    suppression = apps.get_model("crm_sending", "Suppression")
    for workspace_id in list(workspaces.objects.values_list("pk", flat=True)):
        with tenancy.use_workspace(workspace_id):
            emails = (
                states.objects.filter(
                    workspace_id=workspace_id, channel="email", status="opted_out"
                )
                .exclude(contact__email="")
                .values_list("contact__email", flat=True)
                .distinct()
            )
            for email in list(emails):
                suppression.objects.get_or_create(
                    workspace_id=workspace_id,
                    channel="email",
                    address=email.strip().lower(),
                    defaults={"reason": "unsubscribed", "note": NOTE},
                )


def backwards(apps, schema_editor):
    workspaces = apps.get_model("workspaces", "Workspace")
    suppression = apps.get_model("crm_sending", "Suppression")
    for workspace_id in list(workspaces.objects.values_list("pk", flat=True)):
        with tenancy.use_workspace(workspace_id):
            suppression.objects.filter(workspace_id=workspace_id, reason="unsubscribed").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("crm_sending", "0003_unsubscribed_reason"),
        ("crm_consent", "0001_initial"),
        ("workspaces", "__first__"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
