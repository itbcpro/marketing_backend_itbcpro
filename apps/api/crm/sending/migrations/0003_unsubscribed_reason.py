from django.db import migrations, models

REASONS = ["hard_bounce", "complaint", "manual", "unsubscribed"]
CHOICES = [
    ("hard_bounce", "Hard Bounce"),
    ("complaint", "Complaint"),
    ("manual", "Manual"),
    ("unsubscribed", "Unsubscribed"),
]


class Migration(migrations.Migration):
    dependencies = [("crm_sending", "0002_sending_domains")]

    operations = [
        migrations.RemoveConstraint(model_name="suppression", name="suppression_reason_valid"),
        migrations.AlterField(
            model_name="suppression",
            name="reason",
            field=models.CharField(choices=CHOICES, max_length=20),
        ),
        migrations.AddConstraint(
            model_name="suppression",
            constraint=models.CheckConstraint(
                condition=models.Q(("reason__in", REASONS)), name="suppression_reason_valid"
            ),
        ),
    ]
