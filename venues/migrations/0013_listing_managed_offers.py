from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('venues', '0012_listing_slug_alias')]

    operations = [
        migrations.AddField(model_name='listing', name='managed_offers', field=models.JSONField(blank=True, default=None, null=True)),
    ]
