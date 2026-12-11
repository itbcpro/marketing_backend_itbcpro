from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("crm_agent_access", "0003_contact_edit")]

    operations = [
        migrations.AddField(
            model_name="agenttoken",
            name="allow_notes_read",
            field=models.BooleanField(default=False),
        ),
    ]
