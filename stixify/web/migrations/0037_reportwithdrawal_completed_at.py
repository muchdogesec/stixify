from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("stixify_core", "0036_reportwithdrawal")]

    operations = [
        migrations.AddField(
            model_name="reportwithdrawal",
            name="completed_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
