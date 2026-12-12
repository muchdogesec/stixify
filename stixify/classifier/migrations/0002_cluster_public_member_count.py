from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("classifier", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="cluster",
            name="public_member_count",
            field=models.PositiveIntegerField(editable=False, null=True),
        ),
    ]
