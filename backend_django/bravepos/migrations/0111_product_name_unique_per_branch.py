"""One product per name per branch, Removed rows included — see
``Product.Meta.constraints``.  Its own migration, after 0110 settled the
names, so the index is not built in the transaction that rewrote the rows.
"""
from django.db import migrations, models
from django.db.models.functions import Lower


class Migration(migrations.Migration):

    dependencies = [
        ("bravepos", "0110_product_names_settle"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="product",
            constraint=models.UniqueConstraint(
                Lower("name"), "branch", name="product_name_unique_per_branch",
            ),
        ),
    ]
