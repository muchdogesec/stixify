from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("stixify_core", "0030_objectvalue_canonical_stix_idx")]

    operations = [
        migrations.CreateModel(
            name="PDFConversionBudgetDay",
            fields=[
                ("date", models.DateField(primary_key=True, serialize=False)),
                ("reserved_pages", models.PositiveIntegerField(default=0)),
            ],
        ),
        migrations.CreateModel(
            name="PDFConversionReservation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("job_id", models.UUIDField()),
                ("file_id", models.UUIDField()),
                ("pages", models.PositiveIntegerField()),
                ("day", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="stixify_core.pdfconversionbudgetday")),
            ],
            options={"constraints": [
                models.UniqueConstraint(fields=("job_id", "file_id"), name="unique_pdf_conversion_attempt"),
            ]},
        ),
    ]
