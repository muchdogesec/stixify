from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("stixify_core", "0030_objectvalue_canonical_stix_idx")]

    operations = [
        migrations.CreateModel(
            name="ReprocessCheckpoint",
            fields=[
                ("file", models.OneToOneField(on_delete=models.CASCADE, primary_key=True, serialize=False, to="stixify_core.file")),
                ("job", models.ForeignKey(on_delete=models.CASCADE, to="stixify_core.job")),
                ("fingerprint", models.CharField(max_length=64)),
                ("payload", models.TextField()),
                ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            ],
        ),
    ]
