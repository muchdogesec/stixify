import uuid
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("stixify_core", "0034_obstracts_source")]
    operations = [
        migrations.CreateModel(
            name="ObstractsUpload",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False)),
                ("created", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("keys", models.JSONField()),
            ],
        ),
    ]
