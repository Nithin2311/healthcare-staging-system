from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('clinicians', '0006_overridelineage_ip_useragent'),
    ]

    operations = [
        migrations.AddField(
            model_name='extracteddata',
            name='field_coverage',
            field=models.FloatField(default=0.0),
        ),
        migrations.AddField(
            model_name='extracteddata',
            name='verification_confidence',
            field=models.FloatField(default=0.0),
        ),
        migrations.AddField(
            model_name='extracteddata',
            name='uncertainty_factors',
            field=models.JSONField(default=list),
        ),
    ]
