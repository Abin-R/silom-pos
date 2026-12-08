"""Joins main's branch phone/GP migrations (0110_branch_phone, 0111_branch_gp)
with the CS orders line (0110_product_names_settle … 0118).  Changes nothing."""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("bravepos", "0111_branch_gp"),
        ("bravepos", "0118_settings_tax_invoice_signature"),
    ]

    operations = []
