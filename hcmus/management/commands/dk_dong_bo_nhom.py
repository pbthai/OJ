"""Đồng bộ lại toàn bộ nhóm "Đấu trường (tự đồng bộ)" (quyền hcmus.use_doikhang).

Bình thường signal tự giữ khớp. Chạy tay khi nghi lệch, ví dụ sau khi xoá hàng loạt
hay sửa thẳng trong cơ sở dữ liệu:
    python manage.py dk_dong_bo_nhom
"""
from django.core.management.base import BaseCommand

from hcmus.doikhang.quyen import GROUP_NAME, sync_group


class Command(BaseCommand):
    help = 'Đồng bộ lại nhóm "%s" theo thành viên các đấu trường.' % GROUP_NAME

    def handle(self, *args, **options):
        from django.contrib.auth.models import Group
        added, removed = sync_group()
        total = Group.objects.get(name=GROUP_NAME).user_set.count()
        self.stdout.write(self.style.SUCCESS(
            'Nhóm "%s": thêm %d, bớt %d, hiện có %d người.' % (GROUP_NAME, added, removed, total)))
