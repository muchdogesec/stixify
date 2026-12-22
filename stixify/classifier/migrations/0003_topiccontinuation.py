from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("classifier", "0002_cluster_public_member_count")]

    operations = [
        migrations.CreateModel(
            name="TopicContinuation",
            fields=[
                ("previous_topic_id", models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ("next_topic_id", models.UUIDField(editable=False, unique=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
        ),
    ]
