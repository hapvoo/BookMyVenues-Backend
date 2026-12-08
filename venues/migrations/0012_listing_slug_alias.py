import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('venues', '0011_custom_subcategory')]

    operations = [
        migrations.AddField(
            model_name='listing',
            name='public_updated_at',
            field=models.DateTimeField(editable=False, null=True),
        ),
        migrations.CreateModel(
            name='ListingSlugAlias',
            fields=[
                ('slug', models.SlugField(max_length=220, primary_key=True, serialize=False)),
                ('listing', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name='slug_aliases', to='venues.listing',
                )),
            ],
        ),
    ]
