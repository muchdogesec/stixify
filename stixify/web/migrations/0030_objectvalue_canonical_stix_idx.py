from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("stixify_core", "0029_alter_job_state")]

    operations = [
        AddIndexConcurrently(
            model_name="objectvalue",
            index=models.Index(
                fields=["stix_id"],
                name="stixify_ov_canonical_stix_idx",
                condition=models.Q(is_dupe=False),
            ),
        ),
    ]
