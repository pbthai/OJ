"""Trang Đấu trường: luật chơi, nộp chiến thuật, chạy trận, xem trận.

Mọi trang kiểm quyền ở phía máy chủ (quyen.can_access, quyen.is_manager); mục menu
chỉ là lớp ngoài. Sinh viên chỉ được đưa chiến thuật CỦA MÌNH làm bên A và BOT làm
bên B; giảng viên chọn được mọi cặp.

Chuỗi trên trang viết thẳng tiếng Việt, không qua _(), như các trang khác của hcmus.
"""
import logging
import os
import random
import re
import unicodedata
import zlib
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Max, Q
from django.http import FileResponse, Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from hcmus.doikhang import bo_dau_truong, kiem_tep, quyen, runner, tasks
from hcmus.doikhang.models import Strategy, Arena, Match
from judge.models import Profile

logger = logging.getLogger('hcmus')

MAX_DESCRIPTION = 256 * 1024
MAX_PENDING_MATCHES = 3
# Nộp bài: tính cả bản đã ẩn, vì ẩn không huỷ việc dịch. Không có mức này thì nộp rồi
# ẩn liên tục là chiếm hết chỗ dịch của cả lớp mà vẫn dưới mức chiến thuật chưa ẩn.
MAX_SUBMISSIONS_PER_HOUR = 30
MAX_PENDING_COMPILATIONS = 3
RECENT_MATCHES = 50
MAX_STUDENT_ROWS = 500
STRATEGIES_PER_STUDENT = 10
MATCH_LABELS = {
    Match.PENDING: 'Đang chờ chỗ chạy',
    Match.RUNNING: 'Đang chạy',
    Match.DONE: 'Xong',
    Match.ERROR: 'Lỗi',
}


class UserError(Exception):
    """Yêu cầu bị từ chối, thông điệp hiện cho người dùng."""


# ------------------------------------------------------------------ đọc bộ đã cài

_CACHE = {}


def _read_cached(key, path, read):
    """Đọc tệp qua hàm doc, nhớ theo mtime để khỏi đọc đĩa mỗi lần mở trang."""
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        return None
    hit = _CACHE.get(key)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    value = read()
    _CACHE[key] = (mtime, value)
    return value


def _directory(arena_record):
    try:
        return tasks.package_directory(arena_record)
    except (runner.RunnerError, ValueError) as e:
        logger.warning('Đấu trường %s: %s', arena_record.slug, e)
        return None


def _arena(arena_record):
    """arena.json của bộ đã cài (đã kiểm), hoặc None nếu chưa cài hay hỏng."""
    directory = _directory(arena_record)
    if directory is None:
        return None

    def read():
        try:
            return bo_dau_truong.read_arena(directory)
        except bo_dau_truong.PackageError as e:
            logger.warning('arena.json của %s hỏng: %s', arena_record.slug, e)
            return None
    return _read_cached(('arena', directory), os.path.join(directory, 'arena.json'), read)


def _description(arena_record):
    directory = _directory(arena_record)
    if directory is None:
        return ''
    p = os.path.join(directory, 'MO-TA.md')

    def read():
        with open(p, 'rb') as f:
            return f.read(MAX_DESCRIPTION).decode('utf-8', 'replace')
    try:
        return _read_cached(('description', directory), p, read) or ''
    except OSError:
        return ''


# ------------------------------------------------------------------ quyền

def _get_arena(request, slug):
    """Đấu trường theo slug, 404 nếu người này không vào được (khỏi lộ là nó có tồn tại)."""
    arena_record = get_object_or_404(Arena, slug=slug)
    if not quyen.can_access(request.user, arena_record):
        raise Http404()
    return arena_record


def _can_view_match(profile, manager, t):
    return manager or profile.id in (t.side_a.author_id, t.side_b.author_id)


def _lock_profile(profile):
    """Khoá dòng Profile trong giao dịch, để hai yêu cầu gửi cùng lúc của một người
    không cùng đọc được số đếm cũ rồi cùng lọt qua giới hạn."""
    Profile.objects.select_for_update().filter(id=profile.id).values_list('id').first()


# ------------------------------------------------------------------ dọn việc kẹt

def _expire_stale_matches(arena_record):
    """Trận đang chạy quá 10 phút hoặc đang chờ quá 30 phút là đã mất (worker khởi
    động lại giữa chừng). Đánh lỗi để không chiếm suất "đang chờ" của người ta mãi."""
    now = timezone.now()
    Match.objects.filter(arena=arena_record, status=Match.RUNNING,
                        started_at__lt=now - timedelta(minutes=10)).update(
        status=Match.ERROR, finished_at=now,
        summary='Trận bị gián đoạn (máy chủ khởi động lại?). Chạy lại trận này.')
    Match.objects.filter(arena=arena_record, status=Match.PENDING,
                        created_at__lt=now - timedelta(minutes=30)).update(
        status=Match.ERROR, finished_at=now,
        summary='Trận chờ quá lâu mà chưa chạy được. Chạy lại trận này.')


def _retry_stale_compilations(strategies):
    """Chiến thuật chờ dịch quá 30 phút là việc dịch đã mất: gửi lại, mỗi lần mở trang
    tối đa ba cái, và mỗi cái tối đa một lần trong 10 phút."""
    cutoff = timezone.now() - timedelta(minutes=30)
    enqueue = 0
    for strategy_record in strategies:
        if enqueue >= 3:
            break
        if strategy_record.status in (Strategy.PENDING, Strategy.RUNNING) and strategy_record.created_at < cutoff:
            if cache.add('hcmus-dk-dich-lai-%d' % strategy_record.id, 1, 600):
                Strategy.objects.filter(id=strategy_record.id, status__in=(
                    Strategy.PENDING, Strategy.RUNNING)).update(status=Strategy.PENDING)
                tasks.enqueue_compile(strategy_record)
                enqueue += 1


# ------------------------------------------------------------------ tệp nộp

def _read_uploads(request):
    """Tệp tải lên -> {đường dẫn: str} đã kiểm. Hoặc nhiều tệp .h/.hpp/.cpp (trình duyệt
    chỉ gửi tên, không gửi thư mục), hoặc đúng một tệp .zip giữ cấu trúc thư mục."""
    entries = request.FILES.getlist('payload')
    if not entries:
        raise kiem_tep.FileError('Chưa chọn tệp nào.')
    if any(f.name.lower().endswith('.zip') for f in entries):
        if len(entries) != 1:
            raise kiem_tep.FileError('Nộp một tệp .zip, hoặc nhiều tệp .h/.hpp/.cpp, đừng trộn '
                                  'hai kiểu.')
        f = entries[0]
        if f.size > kiem_tep.MAX_ZIP_SIZE:
            raise kiem_tep.FileError('Tệp zip lớn quá %d KB.' % (kiem_tep.MAX_ZIP_SIZE // 1024))
        return kiem_tep.validate_files(kiem_tep.read_zip(f.read(kiem_tep.MAX_ZIP_SIZE + 1)))
    if len(entries) > kiem_tep.MAX_FILES:
        raise kiem_tep.FileError('Nộp %d tệp, quá mức %d tệp.' % (len(entries), kiem_tep.MAX_FILES))
    payload = {}
    for f in entries:
        name = os.path.basename(f.name.replace('\\', '/'))
        if name in payload:
            raise kiem_tep.FileError('Chọn hai tệp cùng tên "%s".' % name)
        if f.size > kiem_tep.MAX_FILE_SIZE:
            raise kiem_tep.FileError('Tệp "%s" lớn quá %d KB.' % (name, kiem_tep.MAX_FILE_SIZE // 1024))
        payload[name] = f.read(kiem_tep.MAX_FILE_SIZE + 1)
    return kiem_tep.validate_files(payload)


def _normalize_label(text):
    cleaned = ''.join(c for c in (text or '') if not unicodedata.category(c).startswith('C'))
    return ' '.join(cleaned.split())[:60]


def _create_strategy(arena_record, profile, label, payload, arena, manager):
    """Tạo chiến thuật mới và gửi đi dịch. Gọi trong giao dịch đã khoá người nộp."""
    if not manager:
        user_strategies = Strategy.objects.filter(arena=arena_record, author=profile)
        count = user_strategies.filter(hidden=False).count()
        if count >= arena_record.max_strategies:
            raise UserError('Em đang có %d chiến thuật chưa ẩn, tối đa %d. Ẩn bớt bản cũ '
                               'rồi nộp lại.' % (count, arena_record.max_strategies))
        now = timezone.now()
        hourly_count = user_strategies.filter(created_at__gte=now - timedelta(hours=1)).count()
        if hourly_count >= MAX_SUBMISSIONS_PER_HOUR:
            raise UserError('Trong một giờ qua em đã nộp %d bản (kể cả bản đã ẩn), tối đa '
                               '%d bản mỗi giờ.' % (hourly_count, MAX_SUBMISSIONS_PER_HOUR))
        pending_compilations = user_strategies.filter(status__in=(Strategy.PENDING, Strategy.RUNNING),
                                    created_at__gte=now - timedelta(minutes=30)).count()
        if pending_compilations >= MAX_PENDING_COMPILATIONS:
            raise UserError('Em đang có %d bản chờ dịch. Đợi chúng dịch xong rồi nộp tiếp.'
                               % pending_compilations)
    label = _normalize_label(label)
    if not label:
        label = 'Bản %d' % (Strategy.objects.filter(arena=arena_record, author=profile).count() + 1)
    strategy_record = Strategy.objects.create(
        arena=arena_record, author=profile, name=label, payload=kiem_tep.to_json(payload),
        digest=kiem_tep.compute_digest(arena['version'], payload), status=Strategy.PENDING)
    tasks.enqueue_compile(strategy_record)
    return strategy_record


def _check_limits(arena_record, profile, new_matches):
    """Giới hạn của sinh viên. Đang chờ: tối đa max(3, số trận xin chạy một lượt), nên
    "đấu với tất cả bot" vẫn chạy được, nhưng chỉ khi không còn trận nào đang chờ."""
    is_pending = Match.objects.filter(creator=profile, status__in=(Match.PENDING, Match.RUNNING)).count()
    match = max(MAX_PENDING_MATCHES, new_matches)
    if is_pending + new_matches > match:
        raise UserError('Em đang có %d trận chưa xong, mỗi lúc chỉ được %d trận chờ. Đợi '
                           'các trận đó xong rồi chạy tiếp.' % (is_pending, match))
    hourly_count = Match.objects.filter(arena=arena_record, creator=profile,
                                    created_at__gte=timezone.now() - timedelta(hours=1)).count()
    if hourly_count + new_matches > arena_record.max_matches_per_hour:
        raise UserError('Trong một giờ qua em đã chạy %d trận, tối đa %d trận mỗi giờ. '
                           'Nghỉ tay một chút rồi chạy tiếp.'
                           % (hourly_count, arena_record.max_matches_per_hour))


# ------------------------------------------------------------------ truy vấn dùng chung

def _bots(arena_record, arena):
    """Bot đang dùng, theo thứ tự khai trong arena.json (yếu tới mạnh)."""
    bots = list(Strategy.objects.filter(arena=arena_record, author__isnull=True, hidden=False))
    order = {b['slug']: i for i, b in enumerate((arena or {}).get('bots', []))}
    description = {b['slug']: b for b in (arena or {}).get('bots', [])}
    bots.sort(key=lambda b: (order.get(b.bot_slug, 999), b.id))
    for b in bots:
        b.description = description.get(b.bot_slug, {}).get('description', '')
        b.level = description.get(b.bot_slug, {}).get('level')
    return bots


# Danh sách trận không cần các cột to: nhật ký, stderr, và mã nguồn của hai bên (tối đa
# 256 KB mỗi bên, 50 trận là cả chục MB nếu quên).
_LARGE_COLUMNS = ('log', 'stderr_a', 'stderr_b', 'error', 'side_a__payload', 'side_b__payload',
           'side_a__compile_log', 'side_b__compile_log')


def _match_queryset(arena_record):
    return (Match.objects.filter(arena=arena_record)
            .select_related('side_a__author__user', 'side_b__author__user').defer(*_LARGE_COLUMNS))


def _map_names(arena):
    return {b['index']: b['name'] for b in (arena or {}).get('maps', [])}


# ------------------------------------------------------------------ trang

@login_required
def arena_list(request):
    """Danh sách đấu trường vào được. Chỉ có một thì vào thẳng."""
    records = list(quyen.accessible_arenas(request.user))
    if len(records) == 1:
        return HttpResponseRedirect(records[0].get_absolute_url())
    return render(request, 'hcmus/doikhang/danh-sach.html', {
        'title': 'Đấu trường',
        'records': records,
    })


@login_required
def arena(request, slug):
    arena_record = _get_arena(request, slug)
    profile = request.profile
    manager = quyen.is_manager(request.user, arena_record)
    arena = _arena(arena_record)
    _expire_stale_matches(arena_record)

    my_strategies = list(Strategy.objects.filter(arena=arena_record, author=profile, hidden=False)
                  .defer('payload').select_related('author__user'))
    _retry_stale_compilations(my_strategies)
    bots = _bots(arena_record, arena)
    map_name = _map_names(arena)
    my_matches = list(_match_queryset(arena_record).filter(Q(side_a__author=profile) | Q(side_b__author=profile)
                                           | Q(creator=profile))[:RECENT_MATCHES])
    for t in my_matches:
        t.map_name = map_name.get(t.map_index, str(t.map_index))

    ctx = {
        'title': arena_record.name,
        'arena_record': arena_record,
        'manager': manager,
        'arena': arena,
        'description': _description(arena_record),
        'my_strategies': my_strategies,
        'runnable_strategies': [c for c in my_strategies if c.status != Strategy.ERROR],
        'bots': bots,
        'map_index': (arena or {}).get('maps', []),
        'my_matches': my_matches,
        'can_submit': arena_record.is_open or manager,
        'limits': {'payload': kiem_tep.MAX_FILES, 'per_file': kiem_tep.MAX_FILE_SIZE // 1024,
                     'total': kiem_tep.MAX_TOTAL_SIZE // 1024},
        'strategy_count': len(my_strategies),
    }
    if manager:
        ctx.update(_manager_context(arena_record, map_name))
    return render(request, 'hcmus/doikhang/dau-truong.html', ctx)


def _manager_context(arena_record, map_name):
    """Dữ liệu riêng của giảng viên: chiến thuật mọi sinh viên nhóm theo người, bảng
    sinh viên, các trận gần đây."""
    strategies = list(Strategy.objects.filter(arena=arena_record, author__isnull=False, hidden=False)
                  .exclude(status=Strategy.ERROR).defer('payload', 'compile_log')
                  .select_related('author__user').order_by('author_id', '-created_at'))
    by_author = {}
    for strategy_record in strategies:
        records = by_author.setdefault(strategy_record.author_id, (strategy_record.author, []))[1]
        # Ô chọn chỉ cần vài bản mới nhất mỗi người; cả lớp 30 bản mỗi người là vài
        # nghìn dòng <option> trong hai ô chọn.
        if len(records) < STRATEGIES_PER_STUDENT:
            records.append(strategy_record)
    group = sorted(by_author.values(), key=lambda x: x[0].display_name.lower())

    # Bảng sinh viên: thành viên trực tiếp, thành viên các tổ chức, và ai đã nộp.
    ids = set(arena_record.members.values_list('id', flat=True))
    organizations = list(arena_record.organizations.values_list('id', flat=True))
    if organizations:
        ids |= set(Profile.objects.filter(organizations__in=organizations)
                   .values_list('id', flat=True)[:2000])
    counts = {r['author']: r for r in Strategy.objects.filter(arena=arena_record, author__isnull=False)
           .values('author').order_by()
           .annotate(count=Count('id', filter=Q(hidden=False)),
                     compiled_count=Count('id', filter=Q(hidden=False, status=Strategy.OK)),
                     last=Max('created_at'))}
    ids |= set(counts)
    ids -= set(arena_record.managers.values_list('id', flat=True)) - set(counts)
    match_count = dict(Match.objects.filter(arena=arena_record, creator__isnull=False)
                   .values('creator').order_by().annotate(n=Count('id'))
                   .values_list('creator', 'n'))
    people = sorted(Profile.objects.filter(id__in=ids).select_related('user'),
                   key=lambda p: p.display_name.lower())
    rows = []
    for p in people[:MAX_STUDENT_ROWS]:
        d = counts.get(p.id, {})
        rows.append({'p': p, 'count': d.get('count', 0), 'compiled_count': d.get('compiled_count', 0),
                     'last': d.get('last'), 'match_count': match_count.get(p.id, 0)})

    recent = list(_match_queryset(arena_record).select_related('creator__user')[:RECENT_MATCHES])
    for t in recent:
        t.map_name = map_name.get(t.map_index, str(t.map_index))
    return {'student_groups': group, 'student_rows': rows, 'student_rows_truncated': len(people) > len(rows),
            'student_count': len(people), 'recent_matches': recent}


@login_required
@require_POST
def submit(request, slug):
    arena_record = _get_arena(request, slug)
    profile = request.profile
    manager = quyen.is_manager(request.user, arena_record)
    redirect_url = reverse('hcmus_dk_dau_truong', args=[arena_record.slug]) + '#chien-thuat'
    try:
        if not arena_record.is_open and not manager:
            raise UserError('Đấu trường đang đóng, chưa nộp được.')
        arena = _arena(arena_record)
        if arena is None:
            raise UserError('Đấu trường chưa cài xong. Báo giảng viên.')
        payload = _read_uploads(request)
        with transaction.atomic():
            _lock_profile(profile)
            strategy_record = _create_strategy(arena_record, profile, request.POST.get('name'), payload, arena, manager)
    except (kiem_tep.FileError, UserError) as e:
        messages.error(request, str(e))
        return HttpResponseRedirect(redirect_url)
    messages.success(request, 'Đã nhận chiến thuật "%s". Hệ thống đang dịch, trang tự tải lại '
                              'khi xong.' % strategy_record.name)
    return HttpResponseRedirect(reverse('hcmus_dk_chien_thuat', args=[arena_record.slug, strategy_record.id]))


def _get_strategy(arena_record, value, **select):
    try:
        strategy_record_id = int(value)
    except (TypeError, ValueError):
        return None
    return (Strategy.objects.filter(arena=arena_record, id=strategy_record_id, **select)
            .select_related('author__user').first())


@login_required
@require_POST
def run(request, slug):
    arena_record = _get_arena(request, slug)
    profile = request.profile
    manager = quyen.is_manager(request.user, arena_record)
    redirect_url = reverse('hcmus_dk_dau_truong', args=[arena_record.slug])
    try:
        arena = _arena(arena_record)
        if arena is None:
            raise UserError('Đấu trường chưa cài xong. Báo giảng viên.')
        if not arena_record.is_open and not manager:
            raise UserError('Đấu trường đang đóng, chưa chạy trận mới được.')
        valid = [b['index'] for b in arena['maps']]
        map_entry = request.POST.get('map_index', 'random')
        if map_entry == 'random':
            map_index = random.choice(valid)
        elif re.fullmatch(r'\d{1,4}', map_entry or '') and int(map_entry) in valid:
            map_index = int(map_entry)
        else:
            raise UserError('Bản đồ không hợp lệ.')

        payload = None
        if manager and request.POST.get('mode') == 'manager':
            redirect_url += '#giang-vien'
            a = _get_strategy(arena_record, request.POST.get('side_a'))
            b = _get_strategy(arena_record, request.POST.get('side_b'))
            if a is None or b is None:
                raise UserError('Chọn đủ hai bên.')
            for strategy_record in (a, b):
                if strategy_record.status == Strategy.ERROR:
                    raise UserError('"%s" dịch lỗi, không đấu được.' % strategy_record.display_name)
            opponents = [b]
        else:
            redirect_url += '#chay'
            if request.FILES.getlist('payload'):
                payload = _read_uploads(request)
                a = None
            else:
                a = _get_strategy(arena_record, request.POST.get('strategy'), author=profile, hidden=False)
                if a is None:
                    raise UserError('Chọn một chiến thuật của em, hoặc chọn tệp để nộp mới.')
                if a.status == Strategy.ERROR:
                    raise UserError('Chiến thuật "%s" dịch lỗi. Sửa rồi nộp lại.' % a.name)
            bots = _bots(arena_record, arena)
            if request.POST.get('opponents') == 'all':
                opponents = bots
            else:
                opponents = [x for x in bots if str(x.id) == request.POST.get('opponents')]
            if not opponents:
                raise UserError('Chọn bot làm đối thủ.')

        with transaction.atomic():
            _lock_profile(profile)
            if not manager:
                _expire_stale_matches(arena_record)
                _check_limits(arena_record, profile, len(opponents))
            if payload is not None:
                a = _create_strategy(arena_record, profile, request.POST.get('name'), payload, arena, manager)
            matches = [Match.objects.create(arena=arena_record, side_a=a, side_b=b, map_index=map_index,
                                            creator=profile) for b in opponents]
            for t in matches:
                tasks.enqueue_match(t)
    except (kiem_tep.FileError, UserError) as e:
        messages.error(request, str(e))
        return HttpResponseRedirect(redirect_url)

    if len(matches) == 1:
        return HttpResponseRedirect(reverse('hcmus_dk_tran', args=[arena_record.slug, matches[0].id]))
    messages.success(request, 'Đã xếp %d trận vào hàng đợi, bản đồ %s.'
                     % (len(matches), _map_names(arena).get(map_index, map_index)))
    return HttpResponseRedirect(reverse('hcmus_dk_dau_truong', args=[arena_record.slug]) + '#tran-cua-em')


@login_required
def strategy(request, slug, ct_id):
    arena_record = _get_arena(request, slug)
    profile = request.profile
    manager = quyen.is_manager(request.user, arena_record)
    strategy_record = get_object_or_404(Strategy.objects.select_related('author__user'),
                           id=ct_id, arena=arena_record)
    if not manager and (strategy_record.is_bot or strategy_record.author_id != profile.id):
        raise Http404()
    if strategy_record.author_id == profile.id:
        _retry_stale_compilations([strategy_record])
    payload = sorted(kiem_tep.from_json(strategy_record.payload).items())
    matches = list(_match_queryset(arena_record).filter(Q(side_a=strategy_record) | Q(side_b=strategy_record))[:RECENT_MATCHES])
    map_name = _map_names(_arena(arena_record))
    for t in matches:
        t.map_name = map_name.get(t.map_index, str(t.map_index))
    return render(request, 'hcmus/doikhang/chien-thuat.html', {
        'title': strategy_record.display_name,
        'arena_record': arena_record,
        'manager': manager,
        'strategy_record': strategy_record,
        'payload': payload,
        'matches': matches,
        'is_compiling': strategy_record.status in (Strategy.PENDING, Strategy.RUNNING),
        'is_mine': strategy_record.author_id == profile.id,
    })


@login_required
@require_POST
def hide_strategy(request, slug, ct_id):
    """Ẩn hoặc hiện lại một chiến thuật. Ẩn mềm: trận cũ vẫn xem lại được."""
    arena_record = _get_arena(request, slug)
    profile = request.profile
    manager = quyen.is_manager(request.user, arena_record)
    strategy_record = get_object_or_404(Strategy, id=ct_id, arena=arena_record, author__isnull=False)
    if not manager and strategy_record.author_id != profile.id:
        raise Http404()
    page = reverse('hcmus_dk_chien_thuat', args=[arena_record.slug, strategy_record.id])
    if strategy_record.hidden:
        with transaction.atomic():
            _lock_profile(strategy_record.author)
            count = Strategy.objects.filter(arena=arena_record, author_id=strategy_record.author_id, hidden=False).count()
            if not manager and count >= arena_record.max_strategies:
                messages.error(request, 'Em đang có %d chiến thuật chưa ẩn, tối đa %d. Ẩn bớt '
                                        'bản khác trước.' % (count, arena_record.max_strategies))
                return HttpResponseRedirect(page)
            Strategy.objects.filter(id=strategy_record.id).update(hidden=False)
        messages.success(request, 'Đã hiện lại "%s".' % strategy_record.name)
        return HttpResponseRedirect(page)
    Strategy.objects.filter(id=strategy_record.id).update(hidden=True)
    messages.success(request, 'Đã ẩn "%s". Trận cũ vẫn xem lại được.' % strategy_record.name)
    return HttpResponseRedirect(reverse('hcmus_dk_dau_truong', args=[arena_record.slug]) + '#chien-thuat')


def _get_match(request, slug, tran_id):
    arena_record = _get_arena(request, slug)
    profile = request.profile
    manager = quyen.is_manager(request.user, arena_record)
    t = get_object_or_404(Match.objects.select_related(
        'side_a__author__user', 'side_b__author__user', 'creator__user').defer(
        'log', 'side_a__payload', 'side_b__payload'), id=tran_id, arena=arena_record)
    if not _can_view_match(profile, manager, t):
        raise Http404()
    return arena_record, profile, manager, t


@login_required
def match(request, slug, tran_id):
    arena_record, profile, manager, t = _get_match(request, slug, tran_id)
    if t.is_pending:
        _expire_stale_matches(arena_record)
        t.refresh_from_db(fields=['status', 'summary', 'finished_at'])
    is_a = profile.id == t.side_a.author_id
    is_b = profile.id == t.side_b.author_id
    my_side = 0 if is_a and not is_b else 1 if is_b and not is_a else None
    can_view_a, can_view_b = manager or is_a, manager or is_b
    map_name = _map_names(_arena(arena_record))
    return render(request, 'hcmus/doikhang/tran.html', {
        'title': 'Trận #%d' % t.id,
        'arena_record': arena_record,
        'manager': manager,
        't': t,
        'label': MATCH_LABELS.get(t.status, t.status),
        'map_name': map_name.get(t.map_index, str(t.map_index)),
        'my_side': my_side,
        'can_view_a': can_view_a,
        'can_view_b': can_view_b,
        'compile_log_a': t.side_a.compile_log if can_view_a and t.side_a.status == Strategy.ERROR else '',
        'compile_log_b': t.side_b.compile_log if can_view_b and t.side_b.status == Strategy.ERROR else '',
    })


def _is_stale_match(t):
    now = timezone.now()
    return ((t.status == Match.RUNNING and t.started_at is not None
             and t.started_at < now - timedelta(minutes=10))
            or (t.status == Match.PENDING and t.created_at < now - timedelta(minutes=30)))


@login_required
def status(request, slug, tran_id):
    arena_record, profile, manager, t = _get_match(request, slug, tran_id)
    # Trang trận đang mở hỏi ở đây mỗi 1,5 giây: trận kẹt thì phải đánh lỗi ngay tại
    # đây, không thì trang chờ mãi. Kiểm trong Python trước để khỏi ghi vào cơ sở dữ
    # liệu ở mỗi lần hỏi.
    if _is_stale_match(t):
        _expire_stale_matches(arena_record)
        t.refresh_from_db(fields=['status', 'summary'])
    ahead = 0
    if t.status == Match.PENDING:
        # Hàng đợi dùng chung mọi đấu trường, vì chỗ chạy dùng chung.
        ahead = Match.objects.filter(status=Match.PENDING, created_at__lt=t.created_at).count()
    resp = JsonResponse({'status': t.status, 'label': MATCH_LABELS.get(t.status, ''),
                         'summary': t.summary, 'ahead': ahead})
    resp['Cache-Control'] = 'no-store'
    return resp


@login_required
def log(request, slug, tran_id):
    arena_record, profile, manager, t = _get_match(request, slug, tran_id)
    if t.status != Match.DONE:
        raise Http404()
    packed = Match.objects.filter(id=t.id).values_list('log', flat=True).first()
    if not packed:
        raise Http404()
    try:
        data = zlib.decompress(bytes(packed))
    except zlib.error:
        logger.exception('Nhật ký trận %d hỏng', t.id)
        raise Http404() from None
    resp = HttpResponse(data, content_type='application/x-ndjson; charset=utf-8')
    resp['Cache-Control'] = 'private, max-age=3600'
    resp['X-Content-Type-Options'] = 'nosniff'
    if request.GET.get('tai'):
        resp['Content-Disposition'] = 'attachment; filename="tran-%d.jsonl"' % t.id
    return resp


@login_required
def starter_kit(request, slug):
    """Bộ khởi đầu dựng từ thư mục đã cài theo danh sách starterKit của arena.json,
    nhớ đệm theo phiên bản. Thư mục đã cài không có bots/, và hàm dựng còn chặn thêm."""
    arena_record = _get_arena(request, slug)
    arena = _arena(arena_record)
    if arena is None:
        raise Http404()
    layout = tasks.get_layout()
    p = layout.starter_zip(arena_record.slug, arena['version'])
    if not os.path.isfile(p):
        bo_dau_truong.build_starter_zip(tasks.package_directory(arena_record, layout), arena, p)
    return FileResponse(open(p, 'rb'), as_attachment=True, content_type='application/zip',
                        filename='%s-bo-khoi-dau-%s.zip' % (arena_record.slug, arena['version']))
