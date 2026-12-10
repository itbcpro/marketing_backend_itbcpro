from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("crm_agent_access", "0002_agent_email")]

    operations = [
        migrations.AddField(
            model_name="agenttoken",
            name="allow_contact_edit",
            field=models.BooleanField(default=False),
        ),
    ]
