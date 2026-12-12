from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("stixify_core", "0032_pdf_conversion_budget")]

    operations = [
        migrations.AddField(
            model_name="file",
            name="original_sha256",
            field=models.CharField(max_length=64, null=True, editable=False),
        ),
        AddIndexConcurrently(
            model_name="file",
            index=models.Index(
                fields=["original_sha256"],
                name="stixify_file_original_sha_idx",
                condition=models.Q(original_sha256__isnull=False),
            ),
        ),
    ]
