from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("stixify_core", "0035_obstracts_upload")]

    operations = [
        migrations.CreateModel(
            name="ReportWithdrawal",
            fields=[
                ("id", models.UUIDField(primary_key=True, serialize=False)),
                ("identity_id", models.CharField(max_length=64)),
                ("original_sha256", models.CharField(max_length=64)),
                ("phase", models.CharField(
                    choices=[
                        ("quarantined", "Quarantined"), ("graph_removed", "Graph Removed"),
                        ("rebuilding", "Rebuilding"), ("completed", "Completed"),
                    ],
                    default="quarantined", max_length=20,
                )),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("file", models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE, to="stixify_core.file",
                )),
                ("rebuild_job", models.OneToOneField(
                    null=True, on_delete=django.db.models.deletion.SET_NULL, to="stixify_core.job",
                )),
            ],
        ),
    ]
