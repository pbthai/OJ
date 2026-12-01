"""Signal giữ nhóm "Đấu trường (tự đồng bộ)" khớp với người vào được đấu trường.

Nạp ở HCMUSConfig.ready(). Mọi handler nuốt lỗi và ghi log: đồng bộ menu hỏng thì
không được làm hỏng việc chính (lưu đấu trường trong admin, cấp tài khoản theo mẻ,
người dùng tự vào tổ chức). Lệnh `manage.py dk_dong_bo_nhom` sửa lại được bất cứ lúc nào.
"""
import logging

from django.db.models.signals import m2m_changed, post_delete
from django.dispatch import receiver

from hcmus.doikhang.models import Arena
from hcmus.doikhang.quyen import sync_group
from judge.models import Organization, Profile

logger = logging.getLogger('hcmus')

_POST_ACTIONS = ('post_add', 'post_remove', 'post_clear')


def _sync_safely(users=None):
    try:
        sync_group(users)
    except Exception:  # noqa: BLE001
        logger.exception('Không đồng bộ được nhóm Đấu trường')


# Danh sách người của một đấu trường đổi: hiếm, đồng bộ toàn bộ cho chắc (kể cả
# post_clear, lúc đó không còn biết ai vừa bị bỏ ra).
@receiver(m2m_changed, sender=Arena.members.through, dispatch_uid='dk_members')
@receiver(m2m_changed, sender=Arena.managers.through, dispatch_uid='dk_managers')
@receiver(m2m_changed, sender=Arena.organizations.through, dispatch_uid='dk_organizations')
def _arena_members_changed(sender, action, **kwargs):
    if action in _POST_ACTIONS:
        _sync_safely()


@receiver(post_delete, sender=Arena, dispatch_uid='dk_arena_deleted')
def _arena_deleted(sender, **kwargs):
    _sync_safely()


@receiver(post_delete, sender=Organization, dispatch_uid='dk_organization_deleted')
def _organization_deleted(sender, instance, **kwargs):
    # Xoá tổ chức thì hàng nối với đấu trường mất theo mà không có m2m_changed.
    _sync_safely()


@receiver(m2m_changed, sender=Profile.organizations.through, dispatch_uid='dk_profile_organizations')
def _profile_organizations_changed(sender, instance, action, reverse, pk_set, **kwargs):
    """Một người vào hoặc rời tổ chức. Tín hiệu này bắn ở MỌI lần đổi tổ chức trên
    site (cả mẻ cấp 700 tài khoản), nên chỉ xét lại đúng những người bị đổi, và bỏ qua
    ngay khi không đấu trường nào dùng tổ chức đó."""
    if action not in _POST_ACTIONS:
        return
    try:
        used = Arena.organizations.through.objects
        if not reverse:
            # instance là Profile, pk_set là id tổ chức
            if pk_set and not used.filter(organization_id__in=pk_set).exists():
                return
            if not pk_set and not used.exists():
                return
            _sync_safely([instance.user_id])
        else:
            # instance là Organization, pk_set là id Profile
            if not used.filter(organization_id=instance.pk).exists():
                return
            if action == 'post_clear' or not pk_set:
                _sync_safely()
            else:
                _sync_safely(list(Profile.objects.filter(id__in=pk_set)
                              .values_list('user_id', flat=True)))
    except Exception:  # noqa: BLE001
        logger.exception('Không xét được thay đổi tổ chức cho nhóm Đấu trường')
