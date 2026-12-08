from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('events', '0009_event_maps_link_resolved')]

    operations = [
        migrations.AddField(
            model_name='event',
            name='public_updated_at',
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
