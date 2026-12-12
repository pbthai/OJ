from django.apps import AppConfig
from django.conf import settings


class HCMUSConfig(AppConfig):
    name = 'hcmus'
    verbose_name = 'FIT-HCMUS'

    def ready(self):
        # Nạp signal ghi vết khi participation bị xoá (xem hcmus/audit.py).
        from hcmus import audit  # noqa: F401
        # Nạp signal cấp quyền giảng viên theo email khoa (xem hcmus/signals.py).
        from hcmus import signals  # noqa: F401
        from hcmus.doikhang import signals as _dk_signals  # noqa: F401  nhóm menu Đấu trường

        # deploy-app only ships hcmus: install the page gate without editing local
        # settings. It must run before DMOJ's login/TOTP redirect, after auth.
        gate = 'hcmus.api.middleware.KeyPageGate'
        middleware = list(settings.MIDDLEWARE)
        if gate not in middleware:
            index = middleware.index('django.contrib.auth.middleware.AuthenticationMiddleware') + 1
            middleware.insert(index, gate)
            settings.MIDDLEWARE = tuple(middleware)
