from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('events', '0014_eventorder_cash_collected_and_more')]

    operations = [
        migrations.AddField(model_name='event', name='offers', field=models.JSONField(blank=True, default=list)),
        migrations.AddField(model_name='event', name='ticket_order', field=models.CharField(choices=[('custom', 'Custom'), ('price_asc', 'Price low to high'), ('price_desc', 'Price high to low')], default='custom', max_length=12)),
        migrations.AddField(model_name='eventorder', name='offer', field=models.JSONField(blank=True, default=dict)),
    ]
