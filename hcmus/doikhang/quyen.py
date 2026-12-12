"""Ai vào được đấu trường nào, và nhóm "Đấu trường (tự đồng bộ)" gác mục menu.

Hai lớp, đừng nhầm:
  - Quyền THẬT để vào một đấu trường luôn kiểm ở phía máy chủ bằng can_access(), theo
    members, managers, organizations của chính đấu trường đó.
  - Quyền hcmus.use_doikhang chỉ để base.html hiện hay ẩn mục menu (key bắt đầu bằng
    "dk"). Nó đến từ một nhóm mà sync_group() tự giữ khớp với tập người vào được ít
    nhất một đấu trường.

Tên nhóm có dấu và khoảng trắng là CỐ Ý: PermSet (hcmus/models.py) chỉ tạo và xoá nhóm
trùng tên slug của nó, mà slug thì không có dấu cách, nên nhóm này không bao giờ bị
PermSet xoá hay ghi đè.
"""
import logging

from django.contrib.auth.models import Group, Permission
from django.db.models import Q

logger = logging.getLogger('hcmus')

GROUP_NAME = 'Đấu trường (tự đồng bộ)'


def is_manager(user, arena):
    """Giảng viên của đấu trường: superuser, hoặc nằm trong managers."""
    if not user.is_authenticated or not user.is_active:
        return False
    if user.is_superuser:
        return True
    return arena.managers.filter(id=user.profile.id).exists()


def can_access(user, arena):
    if not user.is_authenticated or not user.is_active:
        return False
    if user.is_superuser:
        return True
    from hcmus.doikhang.models import Arena
    return Arena.objects.filter(id=arena.id).filter(_access_filter(user.profile)).exists()


def _access_filter(profile):
    return (Q(members=profile) | Q(managers=profile)
            | Q(organizations__in=profile.organizations.all()))


def accessible_arenas(user):
    """Các đấu trường user vào được, theo thứ tự hiển thị."""
    from hcmus.doikhang.models import Arena
    if not user.is_authenticated or not user.is_active:
        return Arena.objects.none()
    if user.is_superuser:
        return Arena.objects.all()
    ids = Arena.objects.filter(_access_filter(user.profile)).values('id')
    return Arena.objects.filter(id__in=ids)


def required_users(restricted_to=None):
    """Tập id User vào được ít nhất một đấu trường (không tính superuser: superuser có
    mọi quyền sẵn rồi). restricted_to: chỉ xét trong tập id User này."""
    from hcmus.doikhang.models import Arena
    from judge.models import Profile

    def select(qs):
        if restricted_to is not None:
            qs = qs.filter(user_id__in=restricted_to)
        return set(qs.values_list('user_id', flat=True))

    ids = select(Profile.objects.filter(dk_member_arenas__isnull=False))
    ids |= select(Profile.objects.filter(dk_managed_arenas__isnull=False))
    organizations = list(Arena.objects.filter(organizations__isnull=False)
                   .values_list('organizations', flat=True).distinct())
    if organizations:
        ids |= select(Profile.objects.filter(organizations__in=organizations))
    return ids


def _group():
    group, _ = Group.objects.get_or_create(name=GROUP_NAME)
    permission = Permission.objects.filter(content_type__app_label='hcmus',
                                      codename='use_doikhang').first()
    if permission is not None:
        group.permissions.add(permission)        # thêm lại cũng không sao
    else:
        logger.warning('Chưa có quyền hcmus.use_doikhang, đã chạy migrate hcmus chưa?')
    return group


def sync_group(users=None):
    """Giữ nhóm GROUP_NAME khớp đúng với tập người vào được ít nhất một đấu trường.

    users=None: đồng bộ toàn bộ. users là danh sách id User: chỉ xét lại những người
    đó (dùng khi một người đổi tổ chức, khỏi duyệt cả trường).
    Trả về (số người thêm, số người bớt).
    """
    group = _group()
    if users is None:
        required = required_users()
        current = set(group.user_set.values_list('id', flat=True))
        added, removed = required - current, current - required
    else:
        selected = {int(u) for u in users if u is not None}
        if not selected:
            return 0, 0
        required = required_users(restricted_to=selected)
        current = set(group.user_set.filter(id__in=selected).values_list('id', flat=True))
        added, removed = required - current, current - required
    if added:
        group.user_set.add(*added)
    if removed:
        group.user_set.remove(*removed)
    return len(added), len(removed)
