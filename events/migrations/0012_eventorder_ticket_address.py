from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('events', '0011_event_custom_category')]

    operations = [
        migrations.AddField(
            model_name='eventorder',
            name='ticket_address',
            field=models.TextField(editable=False, null=True),
        ),
    ]
