"""Mô hình của tính năng Đấu trường. Nạp từ cuối hcmus/models.py, app_label 'hcmus'.

Ba bảng:
  Arena    một bộ trò chơi đã cài (thư mục trên máy chủ) và ai được vào
  Strategy   một lần nộp mã của sinh viên, hoặc một bot của giảng viên (author rỗng)
  Match         một loạt hai ván giữa hai chiến thuật, kèm nhật ký nén
"""
from django.db import models
from django.urls import reverse
from django.utils import timezone

from judge.models import Organization, Profile


class Arena(models.Model):
    """Một đấu trường. Tạo và cập nhật bằng lệnh dk_cai_dau_truong, không thêm tay.

    Ai vào được: superuser, người trong members hoặc managers, hoặc thành viên của
    một tổ chức trong organizations. Quyền use_doikhang chỉ để hiện mục menu; nó đến từ nhóm
    "Đấu trường (tự đồng bộ)" mà hcmus/doikhang/quyen.py tự giữ khớp.
    """
    slug = models.SlugField(max_length=64, unique=True, verbose_name='mã',
                            help_text='Lấy từ arena.json lúc cài, trùng tên thư mục trên máy chủ.')
    name = models.CharField(max_length=100, verbose_name='tên')
    directory = models.CharField(max_length=255, blank=True, verbose_name='thư mục bộ đã cài',
                               help_text='Do lệnh dk_cai_dau_truong ghi.')
    is_open = models.BooleanField(default=True, verbose_name='đang mở',
                                  help_text='Tắt thì sinh viên chỉ xem lại được, không nộp bài '
                                            'và không chạy trận mới.')
    members = models.ManyToManyField(Profile, blank=True, related_name='dk_member_arenas',
                                        verbose_name='thành viên')
    organizations = models.ManyToManyField(Organization, blank=True, related_name='dk_arenas',
                                     verbose_name='tổ chức',
                                     help_text='Mọi thành viên của các tổ chức này đều vào được.')
    managers = models.ManyToManyField(Profile, blank=True, related_name='dk_managed_arenas',
                                     verbose_name='giảng viên quản lý',
                                     help_text='Chọn được hai bên bất kỳ khi chạy trận, xem được '
                                               'mã và nhật ký của mọi sinh viên.')
    max_strategies = models.PositiveIntegerField(
        default=30, verbose_name='số chiến thuật tối đa',
        help_text='Mỗi sinh viên, chỉ tính chiến thuật chưa ẩn.')
    max_matches_per_hour = models.PositiveIntegerField(
        default=60, verbose_name='số trận tối đa mỗi giờ', help_text='Mỗi sinh viên.')
    order = models.IntegerField(default=0, verbose_name='thứ tự')

    class Meta:
        app_label = 'hcmus'
        verbose_name = 'đấu trường'
        verbose_name_plural = 'đấu trường'
        ordering = ['order', 'name']
        permissions = [('use_doikhang', 'Thấy mục Đấu trường')]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse('hcmus_dk_dau_truong', args=[self.slug])


class Strategy(models.Model):
    """Một lần nộp mã (author là sinh viên) hoặc một bot (author rỗng, có bot_slug).

    payload là JSON {đường dẫn: nội dung}. digest là sha256 của phiên bản đấu trường cộng các
    tệp đã sắp xếp: cùng băm thì dùng lại chương trình đã dịch ở bo-nho-dem/<slug>/<digest>.
    Không xoá cứng chiến thuật đã đấu: Match giữ khoá ngoại RESTRICT, ẩn bằng cờ hidden.
    """
    PENDING = 'cho'
    RUNNING = 'dang'
    OK = 'ok'
    ERROR = 'loi'
    STATUS_CHOICES = (
        (PENDING, 'chờ dịch'),
        (RUNNING, 'đang dịch'),
        (OK, 'dịch được'),
        (ERROR, 'dịch lỗi'),
    )

    arena = models.ForeignKey(Arena, on_delete=models.CASCADE, related_name='strategies',
                                   verbose_name='đấu trường')
    author = models.ForeignKey(Profile, on_delete=models.CASCADE, null=True, blank=True,
                                related_name='dk_strategies', verbose_name='tác giả',
                                help_text='Để trống là bot của giảng viên.')
    bot_slug = models.CharField(max_length=40, blank=True, verbose_name='mã bot')
    name = models.CharField(max_length=60, verbose_name='nhãn')
    payload = models.TextField(blank=True, default='{}', verbose_name='tệp')
    digest = models.CharField(max_length=64, blank=True, db_index=True, verbose_name='băm')
    status = models.CharField(max_length=4, choices=STATUS_CHOICES, default=PENDING,
                                  verbose_name='trạng thái')
    compile_log = models.TextField(blank=True, verbose_name='nhật ký dịch')
    created_at = models.DateTimeField(default=timezone.now, verbose_name='nộp lúc')
    hidden = models.BooleanField(default=False, verbose_name='đã ẩn')

    class Meta:
        app_label = 'hcmus'
        verbose_name = 'chiến thuật'
        verbose_name_plural = 'chiến thuật'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['arena', 'author', 'hidden'], name='dk_strategy_arena_author_idx')]

    def __str__(self):
        return self.display_name

    @property
    def is_bot(self):
        return self.author_id is None

    @property
    def display_name(self):
        """Tên gửi cho trọng tài và hiện trên trang: "<tên hiển thị> · <nhãn>", bot thì
        "<tên bot> (bot)". Cần select_related('author__user') để khỏi tốn truy vấn."""
        if self.is_bot:
            return '%s (bot)' % self.name
        return '%s · %s' % (self.author.display_name, self.name)

    def get_absolute_url(self):
        return reverse('hcmus_dk_chien_thuat', args=[self.arena.slug, self.id])


class Match(models.Model):
    """Một loạt hai ván đổi bên trên cùng bản đồ (mục 2 hợp đồng, phần Loạt đấu).

    winner: 0 là A thắng loạt, 1 là B thắng, -1 là hoà, rỗng khi chưa xong.
    gold_a, gold_b: tổng vàng hai ván theo bên. log: JSONL mục 6, nén zlib.
    """
    PENDING = 'cho'
    RUNNING = 'dang'
    DONE = 'xong'
    ERROR = 'loi'
    STATUS_CHOICES = (
        (PENDING, 'đang chờ'),
        (RUNNING, 'đang chạy'),
        (DONE, 'xong'),
        (ERROR, 'lỗi'),
    )

    arena = models.ForeignKey(Arena, on_delete=models.CASCADE, related_name='matches',
                                   verbose_name='đấu trường')
    # RESTRICT chứ không PROTECT: vẫn chặn xoá một chiến thuật đã đấu, nhưng cho xoá cả
    # đấu trường (trận và chiến thuật cùng bị xoá theo dây chuyền). PROTECT chặn cả
    # trường hợp đó.
    side_a = models.ForeignKey(Strategy, on_delete=models.RESTRICT, related_name='matches_as_a',
                              verbose_name='bên A')
    side_b = models.ForeignKey(Strategy, on_delete=models.RESTRICT, related_name='matches_as_b',
                              verbose_name='bên B')
    map_index = models.PositiveSmallIntegerField(verbose_name='bản đồ')
    creator = models.ForeignKey(Profile, on_delete=models.CASCADE, null=True, blank=True,
                                  related_name='dk_matches', verbose_name='người tạo')
    status = models.CharField(max_length=4, choices=STATUS_CHOICES, default=PENDING, db_index=True,
                                  verbose_name='trạng thái')
    created_at = models.DateTimeField(default=timezone.now, verbose_name='tạo lúc')
    started_at = models.DateTimeField(null=True, blank=True, verbose_name='bắt đầu lúc')
    finished_at = models.DateTimeField(null=True, blank=True, verbose_name='xong lúc')
    gold_a = models.IntegerField(null=True, blank=True, verbose_name='vàng A')
    gold_b = models.IntegerField(null=True, blank=True, verbose_name='vàng B')
    winner = models.SmallIntegerField(null=True, blank=True, verbose_name='bên thắng',
                                     help_text='0 là A, 1 là B, -1 là hoà.')
    summary = models.CharField(max_length=300, blank=True, verbose_name='tóm tắt')
    log = models.BinaryField(null=True, blank=True, verbose_name='nhật ký (zlib)')
    stderr_a = models.TextField(blank=True, verbose_name='stderr bên A')
    stderr_b = models.TextField(blank=True, verbose_name='stderr bên B')
    error = models.TextField(blank=True, verbose_name='lỗi hệ thống')

    class Meta:
        app_label = 'hcmus'
        verbose_name = 'trận'
        verbose_name_plural = 'trận'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['arena', 'creator', 'created_at'], name='dk_match_arena_creator_idx')]

    def __str__(self):
        return 'Trận #%d' % self.id if self.id else 'Trận mới'

    @property
    def is_pending(self):
        return self.status in (self.PENDING, self.RUNNING)

    def get_absolute_url(self):
        return reverse('hcmus_dk_tran', args=[self.arena.slug, self.id])
