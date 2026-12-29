from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("stixify_core", "0038_reportwithdrawal_replacement_manifest")]

    operations = [
        migrations.AddField(
            model_name="reportwithdrawal",
            name="retirement_receipt",
            field=models.JSONField(editable=False, null=True),
        ),
    ]
