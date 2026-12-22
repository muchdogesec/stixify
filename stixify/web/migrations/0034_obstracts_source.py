from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("stixify_core", "0033_file_original_sha256")]
    operations = [
        migrations.AddField(
            model_name="file",
            name="obstracts_post_id",
            field=models.UUIDField(null=True, editable=False),
        ),
    ]
