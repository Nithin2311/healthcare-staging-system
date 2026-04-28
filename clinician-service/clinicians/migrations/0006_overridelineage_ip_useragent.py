from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('clinicians', '0005_encrypt_phi_fields'),
    ]

    operations = [
        migrations.AddField(
            model_name='overridelineage',
            name='ip_address',
            field=models.GenericIPAddressField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='overridelineage',
            name='user_agent',
            field=models.CharField(blank=True, max_length=512, null=True),
        ),
    ]
