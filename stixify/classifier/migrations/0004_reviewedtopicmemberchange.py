from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("classifier", "0003_topiccontinuation")]

    operations = [
        migrations.CreateModel(
            name="ReviewedTopicMemberChange",
            fields=[
                ("checkpoint", models.CharField(editable=False, max_length=64, primary_key=True, serialize=False)),
                ("topic_id", models.UUIDField(editable=False)),
                ("report_id", models.UUIDField(editable=False)),
                ("embedding_id", models.UUIDField(editable=False)),
                ("before_digest", models.CharField(editable=False, max_length=64)),
                ("after_digest", models.CharField(editable=False, max_length=64)),
                ("retained_evidence_digest", models.CharField(editable=False, max_length=64)),
                ("applied_at", models.DateTimeField(auto_now_add=True)),
                ("reverted_at", models.DateTimeField(editable=False, null=True)),
            ],
        ),
    ]
