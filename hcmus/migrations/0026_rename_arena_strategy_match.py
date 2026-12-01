"""Đổi định danh đấu trường; giữ nguyên bảng, dữ liệu và mã trạng thái đã lưu."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('hcmus', '0025_dautruong_chienthuat_tran_and_more'),
    ]

    operations = [
        migrations.RenameModel(old_name='DauTruong', new_name='Arena'),
        migrations.RenameModel(old_name='ChienThuat', new_name='Strategy'),
        migrations.RenameModel(old_name='Tran', new_name='Match'),
        migrations.RenameField(model_name='arena', old_name='ten', new_name='name'),
        migrations.RenameField(model_name='arena', old_name='thu_muc', new_name='directory'),
        migrations.RenameField(model_name='arena', old_name='dang_mo', new_name='is_open'),
        migrations.RenameField(model_name='arena', old_name='thanh_vien', new_name='members'),
        migrations.RenameField(model_name='arena', old_name='to_chuc', new_name='organizations'),
        migrations.RenameField(model_name='arena', old_name='quan_ly', new_name='managers'),
        migrations.RenameField(model_name='arena', old_name='toi_da_chien_thuat', new_name='max_strategies'),
        migrations.RenameField(model_name='arena', old_name='toi_da_tran_moi_gio', new_name='max_matches_per_hour'),
        migrations.RenameField(model_name='arena', old_name='thu_tu', new_name='order'),
        migrations.RenameField(model_name='strategy', old_name='dau_truong', new_name='arena'),
        migrations.RenameField(model_name='strategy', old_name='tac_gia', new_name='author'),
        migrations.RenameField(model_name='strategy', old_name='ten', new_name='name'),
        migrations.RenameField(model_name='strategy', old_name='tep', new_name='payload'),
        migrations.RenameField(model_name='strategy', old_name='bam', new_name='digest'),
        migrations.RenameField(model_name='strategy', old_name='trang_thai', new_name='status'),
        migrations.RenameField(model_name='strategy', old_name='loi_dich', new_name='compile_log'),
        migrations.RenameField(model_name='strategy', old_name='tao_luc', new_name='created_at'),
        migrations.RenameField(model_name='strategy', old_name='an', new_name='hidden'),
        migrations.RenameField(model_name='match', old_name='dau_truong', new_name='arena'),
        migrations.RenameField(model_name='match', old_name='ben_a', new_name='side_a'),
        migrations.RenameField(model_name='match', old_name='ben_b', new_name='side_b'),
        migrations.RenameField(model_name='match', old_name='ban_do', new_name='map_index'),
        migrations.RenameField(model_name='match', old_name='nguoi_tao', new_name='creator'),
        migrations.RenameField(model_name='match', old_name='trang_thai', new_name='status'),
        migrations.RenameField(model_name='match', old_name='tao_luc', new_name='created_at'),
        migrations.RenameField(model_name='match', old_name='bat_dau_luc', new_name='started_at'),
        migrations.RenameField(model_name='match', old_name='xong_luc', new_name='finished_at'),
        migrations.RenameField(model_name='match', old_name='diem_a', new_name='gold_a'),
        migrations.RenameField(model_name='match', old_name='diem_b', new_name='gold_b'),
        migrations.RenameField(model_name='match', old_name='thang', new_name='winner'),
        migrations.RenameField(model_name='match', old_name='tom_tat', new_name='summary'),
        migrations.RenameField(model_name='match', old_name='nhat_ky', new_name='log'),
        migrations.RenameField(model_name='match', old_name='loi', new_name='error'),
        migrations.AlterField(
            model_name='arena', name='members',
            field=models.ManyToManyField('judge.profile', blank=True, related_name='dk_member_arenas', verbose_name='thành viên'),
        ),
        migrations.AlterField(
            model_name='arena', name='organizations',
            field=models.ManyToManyField('judge.organization', blank=True, related_name='dk_arenas', verbose_name='tổ chức', help_text='Mọi thành viên của các tổ chức này đều vào được.'),
        ),
        migrations.AlterField(
            model_name='arena', name='managers',
            field=models.ManyToManyField('judge.profile', blank=True, related_name='dk_managed_arenas', verbose_name='giảng viên quản lý', help_text='Chọn được hai bên bất kỳ khi chạy trận, xem được mã và nhật ký của mọi sinh viên.'),
        ),
        migrations.AlterModelOptions(name='arena', options={'verbose_name': 'đấu trường', 'verbose_name_plural': 'đấu trường', 'ordering': ['order', 'name'], 'permissions': [('use_doikhang', 'Thấy mục Đấu trường')]}),
        migrations.AlterField(
            model_name='strategy', name='arena',
            field=models.ForeignKey('hcmus.arena', on_delete=models.CASCADE, related_name='strategies', verbose_name='đấu trường'),
        ),
        migrations.AlterField(
            model_name='strategy', name='author',
            field=models.ForeignKey('judge.profile', on_delete=models.CASCADE, null=True, blank=True, related_name='dk_strategies', verbose_name='tác giả', help_text='Để trống là bot của giảng viên.'),
        ),
        migrations.AlterModelOptions(name='strategy', options={'verbose_name': 'chiến thuật', 'verbose_name_plural': 'chiến thuật', 'ordering': ['-created_at']}),
        migrations.AlterField(
            model_name='match', name='arena',
            field=models.ForeignKey('hcmus.arena', on_delete=models.CASCADE, related_name='matches', verbose_name='đấu trường'),
        ),
        migrations.AlterField(
            model_name='match', name='side_a',
            field=models.ForeignKey('hcmus.strategy', on_delete=models.RESTRICT, related_name='matches_as_a', verbose_name='bên A'),
        ),
        migrations.AlterField(
            model_name='match', name='side_b',
            field=models.ForeignKey('hcmus.strategy', on_delete=models.RESTRICT, related_name='matches_as_b', verbose_name='bên B'),
        ),
        migrations.AlterField(
            model_name='match', name='creator',
            field=models.ForeignKey('judge.profile', on_delete=models.CASCADE, null=True, blank=True, related_name='dk_matches', verbose_name='người tạo'),
        ),
        migrations.AlterModelOptions(name='match', options={'verbose_name': 'trận', 'verbose_name_plural': 'trận', 'ordering': ['-created_at']}),
        migrations.RenameIndex(model_name='strategy', old_name='hcmus_chien_dau_tru_ce05da_idx',
                               new_name='dk_strategy_arena_author_idx'),
        migrations.RenameIndex(model_name='match', old_name='hcmus_tran_dau_tru_59555a_idx',
                               new_name='dk_match_arena_creator_idx'),
    ]
