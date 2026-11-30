from django.db import migrations, models

# The two branches kept for trying things out on prod.
TEST_BRANCHES = ("test branch (IND)", "test branch (TH)")


def mark_test_branches(apps, schema_editor):
    Branch = apps.get_model("bravepos", "Branch")
    Branch.objects.filter(name__in=TEST_BRANCHES).update(is_test=True)


class Migration(migrations.Migration):

    dependencies = [
        ("bravepos", "0107_periodic_stock_check"),
    ]

    operations = [
        migrations.AddField(
            model_name="branch",
            name="is_test",
            field=models.BooleanField(default=False, verbose_name="Test branch"),
        ),
        migrations.RunPython(mark_test_branches, migrations.RunPython.noop),
    ]
