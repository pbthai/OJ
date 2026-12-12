from django.contrib import admin

from hcmus.api.models import ApiKey, ApiLog


class ReadOnlySuperuserAdmin(admin.ModelAdmin):
    actions = None

    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        return queryset if self.has_module_permission(request) else queryset.none()

    def get_readonly_fields(self, request, obj=None):
        return self.fields


@admin.register(ApiKey)
class ApiKeyAdmin(ReadOnlySuperuserAdmin):
    fields = ('user', 'name', 'prefix', 'scopes', 'class_limited', 'organizations', 'created_at', 'expires_at',
              'last_used_at', 'last_used_ip', 'revoked_at')
    list_display = ('name', 'prefix', 'user', 'expires_at', 'last_used_at', 'revoked_at')


@admin.register(ApiLog)
class ApiLogAdmin(ReadOnlySuperuserAdmin):
    fields = ('key', 'user', 'created_at', 'ip', 'method', 'path', 'status', 'object_type', 'object_id',
              'summary', 'request_id')
    list_display = ('created_at', 'user', 'method', 'path', 'status', 'request_id')
