"""Cổng trang khóa chạy sau AuthenticationMiddleware, trước chuyển hướng TOTP."""
from django.http import HttpResponseNotFound

from hcmus.api.core import mode


class KeyPageGate:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path_info == '/ket-noi-api/':
            current_mode = mode()
            if ((current_mode not in ('on', 'staff') and not request.user.is_superuser) or
                    (current_mode == 'staff' and not request.user.is_staff)):
                return HttpResponseNotFound('Không tìm thấy trang.')
        return self.get_response(request)
