"""The CS branch files one consolidated receipt per day per channel.

Existing rows get channel "" (retail: one receipt a day), so every branch-day
already filed keeps its one row and the uniqueness still holds for it.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("bravepos", "0112_cs_orders"),
    ]

    operations = [
        migrations.AddField(
            model_name="consolidatedreceipt",
            name="channel",
            field=models.CharField(blank=True, default="", max_length=24),
        ),
        migrations.AlterUniqueTogether(
            name="consolidatedreceipt",
            unique_together={("branch", "date", "channel")},
        ),
    ]
