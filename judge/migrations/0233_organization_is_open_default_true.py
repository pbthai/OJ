from django.db import migrations, models


class Migration(migrations.Migration):
    """HCMUS: tổ chức tạo mới mặc định là công khai.

    Viết tay thay vì makemigrations, vì makemigrations trên cây này còn đẻ kèm một
    migration rác cho Profile.timezone (choices lấy động từ pytz).
    """

    dependencies = [
        ('judge', '0232_hcmus_contest_hide_problem_statements'),
    ]

    operations = [
        migrations.AlterField(
            model_name='organization',
            name='is_open',
            field=models.BooleanField(default=True, help_text='Allow joining organization.',
                                      verbose_name='is open organization?'),
        ),
    ]
