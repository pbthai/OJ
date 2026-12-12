"""Trang quản lý khóa có session, CSRF và xác nhận TOTP như form web."""
import logging
import uuid
from datetime import timedelta
from functools import wraps

from django import forms
from django.contrib.auth.views import redirect_to_login
from django.db import transaction
from django.http import Http404, HttpResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from hcmus.api.core import client_ip, mode
from hcmus.api.models import ACTIVE_SCOPES, ApiKey, ApiLog
from hcmus.services.api_access import eligible, managed_classes
from judge.models import Profile


logger = logging.getLogger(__name__)


def safe_key_errors(view):
    @wraps(view)
    def wrapped(request):
        try:
            return view(request)
        except Http404:
            raise
        except Exception as error:
            # A freshly issued key may be in local variables or template context.
            # Never let Django's default traceback reporter serialize that frame.
            request_id = 'r_' + uuid.uuid4().hex
            logger.error('Key page request %s failed (%s)', request_id, type(error).__name__)
            response = HttpResponse('Không xử lý được yêu cầu. Vui lòng tải lại trang.', status=500)
            response['X-Request-Id'] = request_id
            return response
    return wrapped


class KeyForm(forms.Form):
    name = forms.CharField(label='Tên gợi nhớ', max_length=100)
    scopes = forms.MultipleChoiceField(label='Scope', choices=[(scope, scope) for scope in ACTIVE_SCOPES],
                                       widget=forms.CheckboxSelectMultiple, initial=['read'])
    organizations = forms.ModelMultipleChoiceField(label='Giới hạn lớp (bỏ trống để dùng mọi lớp đang quản trị)',
                                                   queryset=None, required=False)
    days = forms.IntegerField(label='Hạn dùng (ngày)', min_value=1, max_value=180, initial=30)
    totp = forms.RegexField(label='Mã TOTP', regex=r'^\d{6}$', widget=forms.PasswordInput,
                            error_messages={'invalid': 'Nhập mã TOTP gồm 6 chữ số.'})

    def __init__(self, user, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['organizations'].queryset = managed_classes(user).order_by('slug')


class RenewForm(forms.Form):
    days = forms.IntegerField(label='Hạn mới (ngày)', min_value=1, max_value=180, initial=30)
    totp = forms.RegexField(label='Mã TOTP', regex=r'^\d{6}$', widget=forms.PasswordInput)


def log_web(request, action, key=None, count=None):
    summary = {'action': action}
    if count is not None:
        summary['count'] = count
    ApiLog.objects.create(key=key, user=request.user, ip=client_ip(request), method='POST',
                          path=request.path, status=200, object_type='api_key', object_id=str(key.pk) if key else '',
                          summary=summary, request_id='r_' + uuid.uuid4().hex)


@never_cache
@csrf_protect
@require_http_methods(['GET', 'POST'])
@sensitive_post_parameters('totp')
@safe_key_errors
def keys_page(request):
    current_mode = mode()
    if current_mode not in ('on', 'staff') and not request.user.is_superuser:
        raise Http404
    if current_mode == 'staff' and not request.user.is_staff:
        raise Http404
    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    allowed = eligible(request.user) and request.user.profile.is_totp_enabled
    reason = ''
    if not eligible(request.user):
        reason = 'Bạn cần là nhân viên hoặc đang quản trị ít nhất một lớp để tạo khóa API.'
    elif not request.user.profile.is_totp_enabled:
        reason = 'Bạn cần bật xác thực hai bước bằng TOTP trước khi tạo khóa API.'
    action = request.POST.get('action') if request.method == 'POST' else None
    create_form = KeyForm(request.user, request.POST if action == 'create' and allowed else None)
    renew_form = RenewForm(request.POST if action == 'renew' and allowed else None)
    full_key, error = None, ''
    key_id = request.POST.get('key_id', '')
    if action in ('renew', 'revoke') and not key_id.isdecimal():
        raise Http404
    if request.method == 'POST' and not allowed:
        error = reason
    elif request.method == 'POST':
        # Lock profile to prevent concurrent reuse of a TOTP timecode. The same
        # replay-resistant check_totp_code is used by vnoj's login form.
        with transaction.atomic():
            profile = Profile.objects.select_for_update().get(user=request.user)
            owned_keys = ApiKey.objects.filter(user=request.user)
            if action in ('create', 'renew'):
                form = create_form if action == 'create' else renew_form
                key = get_object_or_404(owned_keys, pk=key_id) if action == 'renew' else None
                if key and key.revoked_at:
                    error = 'Khóa đã thu hồi không thể gia hạn.'
                elif form.is_valid():
                    if (not profile.is_totp_enabled or not profile.totp_key or
                            not profile.check_totp_code(form.cleaned_data['totp'])):
                        form.add_error('totp', 'Mã TOTP không hợp lệ hoặc đã được dùng.')
                    elif action == 'create':
                        data = form.cleaned_data
                        key, full_key = ApiKey.issue(request.user, data['name'], data['scopes'], data['days'],
                                                     organizations=data['organizations'])
                        log_web(request, 'create', key)
                        create_form = KeyForm(request.user)
                    else:
                        key.expires_at = timezone.now() + timedelta(days=form.cleaned_data['days'])
                        key.save(update_fields=['expires_at'])
                        log_web(request, 'renew', key)
                        return redirect('hcmus_api_keys')
            elif action == 'revoke':
                key = get_object_or_404(owned_keys, pk=key_id)
                owned_keys.filter(pk=key.pk, revoked_at__isnull=True).update(revoked_at=timezone.now())
                log_web(request, 'revoke', key)
                return redirect('hcmus_api_keys')
            elif action == 'revoke_all':
                count = owned_keys.filter(revoked_at__isnull=True).update(revoked_at=timezone.now())
                log_web(request, 'revoke_all', count=count)
                return redirect('hcmus_api_keys')
            else:
                error = 'Thao tác không hợp lệ.'
    response = render(request, 'hcmus/api-keys.html', {
        'title': 'Kết nối API', 'allowed': allowed, 'reason': reason, 'error': error,
        'api_off': current_mode not in ('on', 'staff'), 'full_key': full_key,
        'create_form': create_form, 'renew_form': renew_form, 'csrf_token': get_token(request),
        'keys': ApiKey.objects.filter(user=request.user).prefetch_related('organizations').order_by('-created_at'),
        'logs': ApiLog.objects.filter(user=request.user).select_related('key').order_by('-pk')[:50],
    })
    response['Referrer-Policy'] = 'no-referrer'
    return response
