from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("stixify_core", "0037_reportwithdrawal_completed_at")]

    operations = [
        migrations.AddField(
            model_name="reportwithdrawal",
            name="replacement_manifest",
            field=models.JSONField(editable=False, null=True),
        ),
    ]
