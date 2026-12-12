"""Admin của Đấu trường. Nạp từ cuối hcmus/admin.py.

Arena: tạo bằng lệnh dk_cai_dau_truong, ở đây chỉ sửa người và giới hạn. Danh sách
Profile rất dài nên dùng ô tìm kiếm (autocomplete), không dùng filter_horizontal: nạp
cả vài nghìn tài khoản vào một ô chọn là treo trang. Tổ chức dùng ô tìm có sẵn của
DMOJ (organization_select2) vì OrganizationAdmin của judge không khai search_fields,
mà autocomplete_fields bắt buộc phải có (admin.E040).

Strategy và Match chỉ để xem: chúng do sinh viên và celery tạo ra.
"""
from django.contrib import admin
from django.forms import ModelForm
from django.urls import reverse
from django.utils.html import format_html

from hcmus.doikhang.models import Strategy, Arena, Match
from judge.widgets import AdminHeavySelect2MultipleWidget


class ArenaForm(ModelForm):
    class Meta:
        widgets = {
            'organizations': AdminHeavySelect2MultipleWidget(data_view='organization_select2'),
        }


@admin.register(Arena)
class ArenaAdmin(admin.ModelAdmin):
    form = ArenaForm
    list_display = ('name', 'slug', 'is_open', 'member_count', 'strategy_count', 'match_count',
                    'order', 'view_link')
    list_editable = ('is_open', 'order')
    search_fields = ('name', 'slug')
    autocomplete_fields = ('members', 'managers')
    readonly_fields = ('slug', 'directory')
    fieldsets = (
        (None, {'fields': ('name', 'slug', 'directory', 'is_open', 'order')}),
        ('Ai được vào', {
            'fields': ('members', 'organizations', 'managers'),
            'description': 'Lưu xong thì nhóm "Đấu trường (tự đồng bộ)" tự cập nhật theo, '
                           'mục menu hiện đúng cho những người này.'}),
        ('Giới hạn mỗi sinh viên', {'fields': ('max_strategies', 'max_matches_per_hour')}),
    )

    # Đếm từng dòng bằng truy vấn riêng chứ không annotate ba Count một lúc: ghép ba
    # bảng nhiều-nhiều trong một câu là nhân chéo thành viên x chiến thuật x trận.
    # Đấu trường chỉ có vài cái nên vài truy vấn mỗi dòng là rẻ.
    @admin.display(description='thành viên')
    def member_count(self, obj):
        return obj.members.count()

    @admin.display(description='chiến thuật')
    def strategy_count(self, obj):
        return obj.strategies.filter(author__isnull=False).count()

    @admin.display(description='trận')
    def match_count(self, obj):
        return obj.matches.count()

    @admin.display(description='')
    def view_link(self, obj):
        return format_html('<a href="{}">xem trên site</a>', obj.get_absolute_url())

    def has_add_permission(self, request):
        # Đấu trường phải có bộ đã cài trên máy chủ: tạo bằng
        # `manage.py dk_cai_dau_truong <thư mục bộ>`.
        return False


class _ReadOnly:
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Strategy)
class StrategyAdmin(_ReadOnly, admin.ModelAdmin):
    list_display = ('display_name', 'arena', 'status', 'created_at', 'hidden', 'view_link')
    list_filter = ('arena', 'status', 'hidden')
    search_fields = ('name', 'bot_slug', 'author__user__username')
    list_select_related = ('arena', 'author__user')
    date_hierarchy = 'created_at'
    # Không hiện cột tep: tới 256 KB mã nguồn, xem trên site cho dễ đọc.
    fields = ('arena', 'author', 'bot_slug', 'name', 'digest', 'status', 'compile_log',
              'created_at', 'hidden', 'view_link')
    readonly_fields = ('view_link',)

    def get_queryset(self, request):
        return super().get_queryset(request).defer('payload')

    @admin.display(description='')
    def view_link(self, obj):
        return format_html('<a href="{}">xem trên site</a>',
                           reverse('hcmus_dk_chien_thuat', args=[obj.arena.slug, obj.id]))


@admin.register(Match)
class MatchAdmin(_ReadOnly, admin.ModelAdmin):
    list_display = ('id', 'arena', 'side_a', 'side_b', 'map_index', 'status', 'summary',
                    'created_at', 'view_link')
    list_filter = ('arena', 'status')
    search_fields = ('summary', 'side_a__name', 'side_b__name', 'side_a__author__user__username',
                     'side_b__author__user__username')
    list_select_related = ('arena', 'side_a__author__user', 'side_b__author__user')
    date_hierarchy = 'created_at'
    fields = ('arena', 'side_a', 'side_b', 'map_index', 'creator', 'status', 'created_at',
              'started_at', 'finished_at', 'gold_a', 'gold_b', 'winner', 'summary', 'stderr_a',
              'stderr_b', 'error', 'view_link')
    readonly_fields = ('view_link',)

    def get_queryset(self, request):
        return (super().get_queryset(request)
                .select_related('arena', 'side_a__author__user', 'side_b__author__user')
                .defer('log', 'side_a__payload', 'side_b__payload'))

    @admin.display(description='')
    def view_link(self, obj):
        return format_html('<a href="{}">xem trên site</a>',
                           reverse('hcmus_dk_tran', args=[obj.arena.slug, obj.id]))
