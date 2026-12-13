from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('events', '0012_eventorder_ticket_address')]

    operations = [
        migrations.AddField(
            model_name='event',
            name='convenience_fee',
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
    ]
