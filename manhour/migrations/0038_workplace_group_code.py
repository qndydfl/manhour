from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("manhour", "0037_maintenanceteam_workplace_team")]

    operations = [
        migrations.AddField(
            model_name="workplace",
            name="group_code",
            field=models.CharField(blank=True, default="", max_length=50),
        ),
    ]
