"""Khóa cá nhân và nhật ký API, không lưu khóa đầy đủ."""
import hashlib
import secrets
import string
from datetime import timedelta

from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone

SCOPES = ('read', 'read:source', 'export', 'write:class', 'write:contest', 'write:problem', 'heavy')
ACTIVE_SCOPES = SCOPES[:3]


class ApiKey(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='hcmus_api_keys')
    name = models.CharField(max_length=100)
    prefix = models.CharField(max_length=8, unique=True, validators=[RegexValidator(r'^[a-z0-9]{8}$')])
    secret_hash = models.CharField(max_length=64, editable=False)
    scopes = models.JSONField(default=list)
    class_limited = models.BooleanField(default=False)
    organizations = models.ManyToManyField('judge.Organization', blank=True, related_name='hcmus_api_keys')
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    last_used_at = models.DateTimeField(null=True, blank=True)
    last_used_ip = models.GenericIPAddressField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def issue(cls, user, name, scopes, days=30, *, organizations=()):
        if not 1 <= days <= 180 or not set(scopes) <= set(ACTIVE_SCOPES):
            raise ValueError('Hạn hoặc scope không hợp lệ.')
        organizations = list(organizations)
        secret = secrets.token_urlsafe(32)
        while True:
            prefix = ''.join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(8))
            if not cls.objects.filter(prefix=prefix).exists():
                break
        key = cls.objects.create(user=user, name=name, prefix=prefix, scopes=list(scopes),
                                 class_limited=bool(organizations),
                                 secret_hash=hashlib.sha256(secret.encode('ascii')).hexdigest(),
                                 expires_at=timezone.now() + timedelta(days=days))
        key.organizations.set(organizations)
        return key, f'ojk_{prefix}.{secret}'

    @property
    def state(self):
        if self.revoked_at:
            return 'Đã thu hồi'
        return 'Đã hết hạn' if self.expires_at <= timezone.now() else 'Còn hiệu lực'

    def __str__(self):
        return f'{self.name} ({self.prefix})'


class ApiLog(models.Model):
    key = models.ForeignKey(ApiKey, null=True, blank=True, on_delete=models.SET_NULL, related_name='logs')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='hcmus_api_logs')
    created_at = models.DateTimeField(auto_now_add=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    method = models.CharField(max_length=16)
    path = models.CharField(max_length=512)
    status = models.PositiveSmallIntegerField()
    object_type = models.CharField(max_length=40, blank=True)
    object_id = models.CharField(max_length=150, blank=True)
    summary = models.JSONField(default=dict)
    request_id = models.CharField(max_length=40)

    class Meta:
        ordering = ('-id',)
        indexes = [models.Index(fields=['user', '-id'], name='hcmus_api_log_user_idx')]
