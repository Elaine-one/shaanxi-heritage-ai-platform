from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('heritage_api', '0019_delete_travelplan_ghost_tables'),
    ]

    operations = [
        migrations.AddField(
            model_name='usercreation',
            name='is_recommended',
            field=models.BooleanField(default=False, verbose_name='是否推荐'),
        ),
    ]
