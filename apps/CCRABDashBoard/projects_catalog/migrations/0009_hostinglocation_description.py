from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("projects_catalog", "0008_hostinglocationfile"),
    ]

    operations = [
        migrations.AddField(
            model_name="hostinglocation",
            name="description",
            field=models.TextField(blank=True, null=True),
        ),
    ]
