"""Tính năng tuỳ biến của FIT-HCMUS (xem docs/07-lo-trinh-tinh-nang.md §4).

ICPC Resolver: diễn hoạt "mở băng" bảng xếp hạng sau contest.
Phần FINAL luôn đọc sống từ format_data của vnoj nên khớp bảng chính thức, kể cả
sau khi rejudge. Không tự tính lại thứ hạng như các resolver bên ngoài.

Trạng thái ĐÓNG BĂNG (pending + frozen_*) bị vnoj ghi đè khi contest mở băng
(frozen_last_minutes=0) rồi recompute -> mất. Nên view lưu snapshot phần băng khi
contest CÒN băng, và về sau chỉ phủ phần băng đó lên bảng sống (final vẫn sống).
Nhờ vậy Resolver không bao giờ đông cứng phần final theo một lần rejudge nào.
"""
import json
import os
import re
import secrets

from django import forms
from django.conf import settings
from django.core.cache import cache
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q, Sum
from django.http import (FileResponse, Http404, HttpResponse,
                         HttpResponseBadRequest, HttpResponseForbidden,
                         HttpResponseRedirect, JsonResponse)
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from hcmus import statement_pdf
from hcmus.health import snapshot as health_snapshot
from hcmus.models import (JudgeSwitch, LandingPage, PublicScoreboard, Ranking,
                          TeammatePost)
from hcmus.ranking import compute as compute_ranking
from hcmus.tasks import build_contest_statement, run_accounts_batch
from judge.models import Contest, ContestParticipation
from judge.utils.celery import redirect_to_task_status

BASE = os.path.dirname(os.path.abspath(__file__))
SNAPSHOT_DIR = getattr(settings, 'HCMUS_SNAPSHOT_DIR', os.path.join(BASE, 'snapshots'))

staff_only = user_passes_test(lambda u: u.is_authenticated and u.is_staff)


def _label(contest, index):
    try:
        return contest.get_label_for_problem(index)
    except Exception:
        return chr(65 + index) if index < 26 else str(index + 1)


def _penalty_per_wrong(contest):
    try:
        return int(contest.format.config.get('penalty', 20))
    except Exception:
        return 20


def build_payload(contest):
    cps = list(contest.contest_problems.select_related('problem').order_by('order'))
    problems = [{'id': str(cp.id), 'label': _label(contest, i), 'code': cp.problem.code}
                for i, cp in enumerate(cps)]

    teams = []
    parts = (contest.users.filter(virtual=ContestParticipation.LIVE, is_disqualified=False)
             .select_related('user__user'))
    for part in parts:
        fd = part.format_data or {}
        cells = []
        for p in problems:
            d = fd.get(p['id']) or {}
            final_solved = float(d.get('points') or 0) > 0
            cells.append({
                'label': p['label'],
                'pending': bool(d.get('is_frozen')),
                'frozen': {
                    'solved': float(d.get('frozen_points') or 0) > 0,
                    'tries': int(d.get('frozen_tries') or 0),
                },
                'final': {
                    'solved': final_solved,
                    'tries': int(d.get('tries') or 0),
                    'minutes': int(float(d.get('time') or 0) // 60) if final_solved else None,
                    # Giây để so ai giải trước: nhiều đội cùng giải trong một phút
                    # thì so theo phút sẽ ra vài "giải đầu tiên" cùng lúc.
                    'seconds': float(d.get('time') or 0) if final_solved else None,
                },
            })
        u = part.user
        _org = u.organizations.first()
        teams.append({
            'username': u.user.username,
            'name': (u.username_display_override or u.user.first_name or u.user.username),
            'org': (_org.short_name if _org else ''),
            'school': (_org.name if _org else ''),
            'frozen': {'solved': int(part.frozen_score or 0), 'penalty': int(part.frozen_cumtime or 0)},
            'final': {'solved': int(part.score or 0), 'penalty': int(part.cumtime or 0)},
            'cells': cells,
        })

    return {
        'contest': {
            'key': contest.key,
            'name': contest.name,
            'frozen_minutes': contest.frozen_last_minutes,
            'penalty_per_wrong': _penalty_per_wrong(contest),
            'problems': problems,
        },
        'teams': teams,
    }


def _snapshot_path(key):
    return os.path.join(SNAPSHOT_DIR, f'{key}.json')


def _save_snapshot(path, payload):
    """Ghi snapshot nguyên tử (tránh hỏng file nếu bị ngắt giữa chừng)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f'{path}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, path)


def _overlay_frozen(live, snap):
    """Nền là bảng SỐNG (final khớp bảng chính thức, phản ánh mọi rejudge); phủ lại
    trạng thái băng (pending + frozen) từ snapshot đã lưu hồi contest còn đóng băng,
    khớp theo (username, nhãn bài) nên không phụ thuộc thứ tự.
    Đội bị loại (DQ) sau đó không có trong bảng sống -> tự động biến mất khỏi resolver."""
    snap_team = {t['username']: t for t in snap['teams']}
    snap_cell = {(t['username'], c['label']): c
                 for t in snap['teams'] for c in t['cells']}
    for t in live['teams']:
        for c in t['cells']:
            sc = snap_cell.get((t['username'], c['label']))
            if sc is not None:
                c['pending'] = sc['pending']
                c['frozen'] = sc['frozen']
        st = snap_team.get(t['username'])
        if st is not None:
            t['frozen'] = st['frozen']
    return live


def get_payload(contest, refresh=False):
    """FINAL luôn lấy từ bảng sống để khớp bảng chính thức (kể cả sau rejudge);
    snapshot chỉ dùng phục hồi trạng thái ĐÓNG BĂNG khi contest đã mở băng."""
    live = build_payload(contest)
    live_has_pending = any(c['pending'] for t in live['teams'] for c in t['cells'])
    path = _snapshot_path(contest.key)

    if live_has_pending:
        # Contest còn đóng băng: format_data sống đang giữ cả frozen lẫn final đúng.
        # Cập nhật snapshot để trạng thái mở-băng sống sót khi sau này mở băng thật.
        _save_snapshot(path, live)
        return live

    # Không còn ô băng nào: hoặc chưa từng băng, hoặc đã mở băng (frozen bị xoá).
    # Phủ frozen từ snapshot nhưng GIỮ final sống -> khớp bảng chính thức.
    if not refresh and os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            snap = json.load(f)
        return _overlay_frozen(live, snap)

    return live


# =========================================================================
# PHÂN QUYỀN DÙNG CHUNG cho các trang quản trị của hcmus.
#
# LUẬT (chép lại ở docs/10-phan-quyen-hcmus.md, sửa thì sửa cả hai chỗ):
#
#   R1. `is_staff` chỉ mở CỬA VÀO trang, KHÔNG quyết định người đó thấy kỳ thi
#       nào. Mọi danh sách kỳ thi phải đi qua _contests_for(user, ...).
#   R2. Trang chi tiết / tải file phải lấy kỳ thi TỪ CHÍNH queryset đã lọc
#       (_contest_or_404), không phải Contest.objects.get rồi mới kiểm.
#   R3. Không có quyền thì trả 404 chứ không 403: kỳ thi chưa công bố thì ngay
#       cả việc nó TỒN TẠI cũng không nên lộ.
#   R4. Nới quyền thì phải hỏi "người này đã đọc được nội dung đó trên web
#       chưa?". Nếu chưa thì không được mở qua cửa sau (PDF, JSON, resolver).
#
# Ai được xem gì:
#   - superuser / judge.edit_all_contest : mọi kỳ thi.
#   - author, curator của kỳ thi         : kỳ thi đó.
#   - tester của kỳ thi                  : kỳ thi đó, CHỈ với đề bài (họ được
#       mời đọc đề để thử), KHÔNG với resolver.
#   - còn lại: chỉ kỳ thi đã kết thúc + công khai hoàn toàn + không ẩn đề —
#       lúc đó đề đã đọc được trên web nên xuất PDF không lộ thêm gì.


def _is_contest_admin(user):
    return user.is_superuser or user.has_perm('judge.edit_all_contest')


def _contests_for(user, *, include_testers=False, public_ended_ok=False):
    """Queryset kỳ thi mà `user` được phép thao tác trong các trang hcmus."""
    if _is_contest_admin(user):
        return Contest.objects.all()

    profile = user.profile
    cond = Q(authors=profile) | Q(curators=profile)
    if include_testers:
        cond |= Q(testers=profile)
    if public_ended_ok:
        cond |= Q(end_time__lt=timezone.now(), is_visible=True, is_private=False,
                  is_organization_private=False, hide_problem_statements=False)
    return Contest.objects.filter(cond).distinct()


def _contest_or_404(user, key, **kwargs):
    """Lấy kỳ thi theo key NHƯNG chỉ trong phạm vi user được phép (xem R2, R3)."""
    return get_object_or_404(_contests_for(user, **kwargs), key=key)


@staff_only
def resolver_index(request):
    rows = []
    for c in _contests_for(request.user).order_by('-end_time')[:30]:
        rows.append(
            f'<li><a href="/resolver/{c.key}/">{c.name}</a> '
            f'<span style="color:#888">({c.key}, freeze {c.frozen_last_minutes}′'
            f'{", có snapshot" if os.path.exists(_snapshot_path(c.key)) else ""})</span></li>')
    html = ('<meta charset="utf-8"><title>ICPC Resolver</title>'
            '<body style="font:16px system-ui;max-width:760px;margin:40px auto">'
            '<h1>ICPC Resolver</h1><p>Chọn kỳ thi để diễn hoạt mở băng bảng xếp hạng:</p>'
            f'<ul style="line-height:1.9">{"".join(rows)}</ul>'
            '<p style="color:#888">Mẹo: diễn resolver TRƯỚC khi mở băng contest. '
            'Lần mở đầu tiên hệ thống tự lưu snapshot nên vẫn diễn lại được về sau.</p></body>')
    return HttpResponse(html)


@staff_only
def resolver_data(request, contest_key):
    contest = _contest_or_404(request.user, contest_key)
    return JsonResponse(get_payload(contest, refresh=request.GET.get('refresh') == '1'))


@staff_only
def resolver(request, contest_key):
    contest = _contest_or_404(request.user, contest_key)
    payload = get_payload(contest, refresh=request.GET.get('refresh') == '1')
    with open(os.path.join(BASE, 'resolver.html'), encoding='utf-8') as f:
        html = f.read()
    return HttpResponse(html.replace('__RESOLVER_DATA__', json.dumps(payload, ensure_ascii=False)))


# ==========================================================================
# Nạp đề bài từ file .tex (định dạng olymp/ptnk)
# ==========================================================================

MAX_TEX_SIZE = 2 * 1024 * 1024


def _editable_problem(user, code):
    """Bài mà `user` được sửa. Dùng chính is_editable_by của site chứ không tự
    chế luật riêng, để trang này không rộng hơn nút 'Sửa bài' sẵn có."""
    from judge.models import Problem
    problem = Problem.objects.filter(code=code).first()
    if problem is None:
        raise Http404()
    if not problem.is_editable_by(user):
        raise PermissionDenied()
    return problem


@login_required
def problem_tex(request):
    """Nạp đề từ file .tex, ghi đè đề đang có.

    Hai bước, cố ý không gộp: bước một đọc file rồi hiện Markdown sinh ra để
    người dùng soi và sửa tay; bước hai mới ghi đè. Ghi đè đề bài là việc không
    lùi lại được, không nên xảy ra ngay khi vừa bấm chọn file.
    """
    from hcmus import tex_import
    code = (request.GET.get('problem') or request.POST.get('code') or '').strip()
    ctx = {'title': 'Nạp đề bài từ file .tex', 'code': code}

    if request.method != 'POST':
        if code:
            ctx['problem'] = _editable_problem(request.user, code)
        return render(request, 'hcmus/problem-tex.html', ctx)

    problem = _editable_problem(request.user, code)
    ctx['problem'] = problem

    # Bước 2: đã xem Markdown, bấm ghi đè.
    if request.POST.get('confirm') == '1':
        md = request.POST.get('markdown', '')
        if not md.strip():
            ctx['error'] = 'Nội dung rỗng, không ghi đè.'
            return render(request, 'hcmus/problem-tex.html', ctx)
        # Ghi qua reversion như trang sửa bài của site, để đề cũ còn xem lại được
        # ở Admin -> Bài tập -> Lịch sử. Gọi thẳng problem.save() thì đề cũ mất hẳn.
        from reversion import revisions
        with revisions.create_revision(atomic=True):
            problem.description = md
            problem.save(update_fields=['description'])
            revisions.set_user(request.user)
            revisions.set_comment('Nạp đề từ file .tex')
        ctx['saved'] = True
        ctx['markdown'] = md
        return render(request, 'hcmus/problem-tex.html', ctx)

    # Bước 1: đọc file. Lần chọn bài (POST thứ hai) không còn file nữa nên nội
    # dung được mang theo trong ô ẩn 'tex'.
    upload = request.FILES.get('file')
    if upload is not None:
        if upload.size > MAX_TEX_SIZE:
            ctx['error'] = f'File lớn hơn {MAX_TEX_SIZE // 1024 // 1024} MB.'
            return render(request, 'hcmus/problem-tex.html', ctx)
        try:
            text = upload.read().decode('utf-8')
        except UnicodeDecodeError:
            ctx['error'] = 'File không phải UTF-8. Lưu lại bằng mã hoá UTF-8 rồi tải lên.'
            return render(request, 'hcmus/problem-tex.html', ctx)
    else:
        text = request.POST.get('tex', '')
        if not text.strip():
            ctx['error'] = 'Chưa chọn file .tex.'
            return render(request, 'hcmus/problem-tex.html', ctx)

    try:
        found = tex_import.parse_problems(text)
    except tex_import.TexImportError as e:
        ctx['error'] = str(e)
        return render(request, 'hcmus/problem-tex.html', ctx)

    if not found:
        ctx['error'] = (r'Không thấy \begin{problem} nào trong file. Nếu đây là file bọc '
                        r'cả kỳ thi (chỉ gồm các dòng \input) thì hãy tải lên đúng file đề '
                        'của một bài.')
        return render(request, 'hcmus/problem-tex.html', ctx)

    # Nhiều bài trong một file: ưu tiên bài có tên trùng mã bài đang sửa, không
    # thì để người dùng chọn.
    chon = request.POST.get('which')
    if chon is None and len(found) > 1:
        khop = [i for i, p in enumerate(found) if p['title'].strip().lower() == code.lower()]
        chon = str(khop[0]) if len(khop) == 1 else None
    if chon is None and len(found) == 1:
        chon = '0'
    if chon is None:
        ctx['choices'] = [(i, p['title'] or f'(bài thứ {i + 1})') for i, p in enumerate(found)]
        ctx['tex'] = text
        return render(request, 'hcmus/problem-tex.html', ctx)

    p = found[int(chon)]
    try:
        ctx['markdown'] = tex_import.build_description(p)
    except FileNotFoundError:
        ctx['error'] = 'Server thiếu pandoc, không dịch được LaTeX. Báo quản trị viên.'
        return render(request, 'hcmus/problem-tex.html', ctx)
    except Exception as e:  # noqa: BLE001  pandoc lỗi thì báo, đừng để 500
        ctx['error'] = f'pandoc không dịch được file này: {e}'
        return render(request, 'hcmus/problem-tex.html', ctx)
    ctx['parsed'] = p
    return render(request, 'hcmus/problem-tex.html', ctx)


# ==========================================================================
# Tải PDF đề bài trọn bộ của một contest
# ==========================================================================

@staff_only
def statement_index(request):
    """Form chọn contest + style. GET hiện form, POST đẩy việc sang celery."""
    if request.method == 'POST':
        return _statement_build(request)

    rows = []
    for c in _statement_contests(request.user).order_by('-start_time')[:40]:
        n = c.contest_problems.count()
        rows.append({
            'key': c.key,
            'name': c.name,
            'date': timezone.localtime(c.start_time).strftime('%d/%m/%Y'),
            'count': n,
            'cached': os.path.exists(os.path.join(_pdf_cache(), f'{c.key}.pdf')),
        })

    # Mặc định tick sẵn: ở máy thi (contest-mode) ưu tiên kiểu vòng miền Nam; máy
    # học (đề lớp) giữ icpcHCMUS để khỏi dính logo ICPC + dòng bản quyền.
    default_sty = statement_pdf.DEFAULT_STY
    if getattr(request, 'official_contest_mode', False) \
            and 'icpcMienNam.sty' in statement_pdf.BUNDLED_STY:
        default_sty = 'icpcMienNam.sty'
    payload = {
        'contests': rows,
        'styles': [{'name': k, 'desc': v} for k, v in statement_pdf.BUNDLED_STY.items()],
        'saved_styles': statement_pdf.saved_assets('sty'),
        'logos': {'bundled': statement_pdf._anh_di_kem(),
                  'saved': statement_pdf.saved_assets('logo')},
        'default_sty': default_sty,
        'can_delete': bool(request.user.is_superuser),
        'asset_dl_url': reverse('hcmus_statement_asset_download', args=['KIND', 'NAME']),
        'asset_del_url': reverse('hcmus_statement_asset_delete', args=['KIND', 'NAME']),
    }
    with open(os.path.join(BASE, 'statement.html'), encoding='utf-8') as f:
        html = f.read()
    # Trang này không đi qua template engine (xem ghi chú resolver.html) nên phải
    # tự tiêm CSRF token, không có {% csrf_token %} để dùng.
    html = html.replace('__CSRF_TOKEN__', get_token(request))
    return HttpResponse(html.replace('__STATEMENT_DATA__',
                                     json.dumps(payload, ensure_ascii=False)))


def _statement_contests(user):
    """Kỳ thi mà `user` được xuất/tải đề bài (xem luật ở đầu mục phân quyền)."""
    return _contests_for(user, include_testers=True, public_ended_ok=True)


def _pdf_cache():
    from hcmus.tasks import cache_dir
    return cache_dir()


def _statement_build(request):
    contest_key = (request.POST.get('contest') or '').strip()
    # Kiểm ngay ở đây chứ không chỉ ở lúc tải về: build ghi PDF vào cache dùng
    # chung, để người không có quyền kích hoạt được là đã sai.
    if not _statement_contests(request.user).filter(key=contest_key).exists():
        return HttpResponseBadRequest('contest không tồn tại hoặc bạn không có quyền')

    cache = _pdf_cache()
    sty_name = request.POST.get('sty') or statement_pdf.DEFAULT_STY
    sty_path = None
    extra_assets = []     # [tên, đường_dẫn] logo cần chép vào chỗ biên dịch
    temp_files = []       # file tạm cần xoá sau khi build

    # --- style: bundled / đã lưu / tải lên ---
    # Celery worker là tiến trình khác, không thấy file tạm của request, nên mọi .sty
    # KHÔNG phải bundled đều ghi ra đĩa rồi truyền đường dẫn. basename() chặn ../.
    upload = request.FILES.get('sty_file')
    sty_content = None
    if upload:
        sty_content = upload.read()
        try:
            statement_pdf.validate_sty(upload.name, sty_content)
        except statement_pdf.StatementError as e:
            return HttpResponseBadRequest(str(e))
        sty_name = os.path.basename(upload.name)
        if request.POST.get('sty_save'):
            statement_pdf.save_asset('sty', sty_name, sty_content)
    elif sty_name in statement_pdf.saved_assets('sty'):
        p = statement_pdf.asset_path('sty', sty_name)
        sty_content = open(p, 'rb').read() if p else None
    elif sty_name not in statement_pdf.BUNDLED_STY:
        return HttpResponseBadRequest(f'không có style "{sty_name}"')
    if sty_content is not None:
        # Chép ra BẢN TẠM rồi truyền: task sẽ xoá bản tạm sau khi build, nên kiểu đã
        # lưu trong assets/sty/ không bị đụng tới.
        updir = os.path.join(cache, 'sty')
        os.makedirs(updir, exist_ok=True)
        sty_path = os.path.join(updir, os.path.basename(sty_name))
        with open(sty_path, 'wb') as f:
            f.write(sty_content)

    # --- logo trái / phải / bìa ---
    def _resolve_logo(field):
        val = (request.POST.get(field) or '').strip()
        fup = request.FILES.get(field + '_file')
        if val == 'upload' and fup:
            content = fup.read()
            name = os.path.basename(fup.name)
            if not name.lower().endswith(statement_pdf.ANH_DUOI):
                raise statement_pdf.StatementError('logo phải là ảnh (png/jpg/pdf/eps)')
            if len(content) > (8 << 20):
                raise statement_pdf.StatementError('logo lớn hơn 8MB')
            tmpd = os.path.join(cache, 'logo-tmp')
            os.makedirs(tmpd, exist_ok=True)
            tp = os.path.join(tmpd, name)
            with open(tp, 'wb') as f:
                f.write(content)
            extra_assets.append([name, tp])
            temp_files.append(tp)
            if request.POST.get(field + '_save'):
                statement_pdf.save_asset('logo', name, content)
            return name
        if not val or val == 'upload':
            return None                      # dùng logo mặc định của style
        if val in statement_pdf.saved_assets('logo'):
            extra_assets.append([val, statement_pdf.asset_path('logo', val)])
        return val                           # tex/ bundled thì engine tự chép

    try:
        logo_left = _resolve_logo('logo_left')
        logo_right = _resolve_logo('logo_right')
        logo_cover = _resolve_logo('logo_cover')
    except statement_pdf.StatementError as e:
        return HttpResponseBadRequest(str(e))

    # Có cờ opts_v nghĩa là form mới gửi lên; khi đó mới đọc các tùy chọn, không thì
    # giữ mặc định an toàn (hiện cả hai limit, không đụng chân trang).
    has_opts = bool(request.POST.get('opts_v'))
    fl = (request.POST.get('footer_left') or '').strip()
    fr = (request.POST.get('footer_right') or '').strip()
    opts = {
        'header_text': (request.POST.get('header_text') or '').strip(),
        'footer_left': fl or None,
        'footer_right': fr or None,
        'show_time': (not has_opts) or bool(request.POST.get('show_time')),
        'show_memory': (not has_opts) or bool(request.POST.get('show_memory')),
        'logo_left': logo_left,
        'logo_right': logo_right,
        'logo_cover': logo_cover,
        'extra_assets': extra_assets,
        'temp_files': temp_files,
    }

    result = build_contest_statement.delay(contest_key, sty_name, sty_path, opts=opts)
    return redirect_to_task_status(
        result,
        message=f'Đang biên dịch đề bài "{contest_key}"...',
        redirect=reverse('hcmus_statement_download', args=[contest_key]))


@staff_only
def statement_asset_download(request, kind, name):
    """Tải về một sty/logo đã lưu, để sửa rồi tải lại."""
    p = statement_pdf.asset_path(kind, name)
    if not p:
        raise Http404('không có asset này')
    resp = FileResponse(open(p, 'rb'))
    resp['Content-Disposition'] = f'attachment; filename="{os.path.basename(p)}"'
    return resp


@staff_only
@require_POST
def statement_asset_delete(request, kind, name):
    """Xoá một sty/logo đã lưu. Chỉ superuser (super-super) được xoá."""
    if not request.user.is_superuser:
        return HttpResponseForbidden('chỉ superuser được xoá asset đã lưu')
    statement_pdf.delete_asset(kind, name)
    return redirect('hcmus_statement_index')


@staff_only
def statement_download(request, contest_key):
    # Lấy qua queryset đã lọc (R2): file PDF nằm trong cache dùng chung nên nếu
    # chỉ kiểm "contest có tồn tại không" thì ai cũng tải được đề của người khác.
    _contest_or_404(request.user, contest_key, include_testers=True, public_ended_ok=True)
    # basename() để key kỳ quái không leo ra khỏi thư mục cache
    path = os.path.join(_pdf_cache(), os.path.basename(f'{contest_key}.pdf'))
    if not os.path.exists(path):
        raise Http404('chưa có PDF cho contest này, hãy bấm tạo lại')
    resp = FileResponse(open(path, 'rb'), content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="{contest_key}.pdf"'
    return resp


# ==========================================================================
# Bảng xếp hạng team tổng hợp nhiều contest
# ==========================================================================

def ranking_list(request):
    rankings = (Ranking.visible_to(request.user)
                .select_related('creator__user')
                .prefetch_related('contests__contest'))
    return render(request, 'hcmus/ranking-list.html', {
        'title': _('Team rankings'),
        'rankings': rankings,
        'can_create': request.user.is_authenticated and request.user.is_staff,
    })


def ranking_detail(request, slug):
    obj = get_object_or_404(Ranking, slug=slug)
    if not obj.is_accessible_by(request.user):
        # 404 chứ không 403: bảng riêng tư thì sự TỒN TẠI của nó cũng không nên lộ
        raise Http404()
    rows, rcs = compute_ranking(obj)

    # Lọc org, phân quyền theo NGƯỜI XEM. Trang này render từng request (khác
    # scoreboard contest dùng cache chung), nên hiện được đúng org mỗi người thấy:
    # org công khai HOẶC org họ là thành viên. Superuser / người sửa bảng xem hết.
    # Giấu tên org private khỏi người không thấy được, cả ở dòng lẫn ở dropdown.
    from judge.models import Organization
    user = request.user
    if user.is_superuser or obj.is_editable_by(user):
        visible = None
    else:
        visible = set(Organization.objects.filter(is_unlisted=False)
                      .values_list('short_name', flat=True))
        if user.is_authenticated:
            visible |= set(user.profile.organizations.values_list('short_name', flat=True))
    if visible is not None:
        for r in rows:
            if r['org'] and r['org'] not in visible:
                r['org'] = ''

    return render(request, 'hcmus/ranking-detail.html', {
        'title': obj.name,
        'ranking': obj,
        'rows': rows,
        'ranking_contests': rcs,
        'can_edit': obj.is_editable_by(request.user),
        'mixed_units': obj.mixed_penalty_units,
        # Org có mặt để dựng nút lọc, đã lọc theo quyền người xem ở trên.
        'filter_orgs': sorted({r['org'] for r in rows if r.get('org')}),
    })


# ==========================================================================
# Sức khoẻ hệ thống
# ==========================================================================

@staff_only
def health_page(request):
    return render(request, 'hcmus/health.html', {
        'title': _('System health'),
        'data': health_snapshot(),
        'can_toggle': request.user.has_perm('hcmus.control_judges'),
    })


@staff_only
def health_data(request):
    """Endpoint cho trang tự làm mới. Trả JSON, không render lại cả trang."""
    return JsonResponse(health_snapshot())


@staff_only
@require_POST
def health_judge_toggle(request, name):
    """Bật/tắt một máy chấm. Web chỉ ghi ý muốn; tiến trình root thi hành."""
    if not request.user.has_perm('hcmus.control_judges'):
        raise PermissionDenied()
    sw = get_object_or_404(JudgeSwitch, name=name)
    sw.enabled = request.POST.get('on') == '1'
    sw.changed_by = request.profile if hasattr(request, 'profile') else None
    sw.save()   # signal tự ghi spool
    return JsonResponse({'name': sw.name, 'enabled': sw.enabled})


# ==========================================================================
# Lịch: trang xem (lọc theo user) + feed .ics công khai
# ==========================================================================

def calendar_ical(request):
    """Feed .ics công khai. KHÔNG đăng nhập, chỉ phần công khai: công cụ lịch bên
    thứ ba fetch feed không mang phiên đăng nhập nên không phân quyền theo người
    ở tầng này được. Lịch riêng chỉ hiện trên web (calendar_page)."""
    from hcmus import calendar as cal
    resp = HttpResponse(cal.public_ical(request), content_type='text/calendar; charset=utf-8')
    resp['Content-Disposition'] = 'inline; filename="fit-hcmus-oj.ics"'
    return resp


def calendar_page(request):
    """Lịch dạng lưới, lọc theo đúng người đang xem. Contest tự vào theo quyền của
    họ, cộng các sự kiện tay họ được xem. Ẩn danh chỉ thấy phần công khai.

    Hiện 12 tháng liên tiếp từ tháng hiện tại, xếp dọc để cuộn — không bấm next."""
    from hcmus import calendar as cal
    return render(request, 'hcmus/calendar.html', {
        'title': _('Calendar'),
        'months': cal.months_grids(request.user, 12),
        'ical_url': request.build_absolute_uri(reverse('hcmus_calendar_ical')),
    })


# ---------------------------------------------------------------------------
# Cấp / đổi mật khẩu tài khoản hàng loạt qua web. Gói lõi ở hcmus/accounts.py
# (tạo/đổi) và hcmus/slips.py (PDF). Xem docs/06 §2.7.
# ---------------------------------------------------------------------------

def _may_manage_accounts(user):
    """Được VÀO trang cấp tài khoản: mọi nhân viên. Việc tạo tài khoản mới, in
    phiếu và cấp quyền vào kỳ thi là việc chung của ban tổ chức."""
    return user.is_active and user.is_staff


def _may_edit_accounts(user):
    """Được SỬA tài khoản đã tồn tại, và xem được thông tin tài khoản người khác.

    KHÔNG gác cờ 'nhân viên': nhân viên cấp cờ nhân viên là ngang cấp, xem
    _may_manage_accounts.

    Được SỬA tài khoản đã tồn tại: đổi tên đăng nhập, ghi đè email, đổi mật
    khẩu, đổi họ tên/tổ chức/quyền của người khác — và cấp cờ 'nhân viên'.

    Nhân viên thường chỉ tạo mới được. Sửa thông tin tài khoản người khác là việc
    của người có quyền quản trị tài khoản, vì sửa được thì cũng chiếm được: đổi
    email của một tài khoản sang email mình rồi bấm quên mật khẩu là vào được.
    """
    return user.is_active and (user.is_superuser or
                               user.has_perm('hcmus.manage_accounts') or
                               user.has_perm('auth.change_user'))


def _grantable_groups(user):
    """Các nhóm quyền mà `user` được phép gán cho tài khoản mới.

    Luật: KHÔNG ai cấp được thứ mình không có. Superuser thấy hết; người khác chỉ
    thấy đúng những nhóm chính họ đang thuộc. Nếu không giới hạn, một giảng viên
    có quyền tạo tài khoản sẽ tự tạo được một tài khoản khác rồi cấp cho nó nhóm
    cao hơn mình — đường vòng để leo quyền.
    """
    from django.contrib.auth.models import Group
    if user.is_superuser:
        return list(Group.objects.order_by('name'))
    return list(user.groups.order_by('name'))


def _grantable_orgs(user):
    """Các tổ chức mà `user` được phép gắn cho tài khoản khác.

    Cùng luật với _grantable_groups: không ai cấp được thứ mình không có. Thành
    viên tổ chức trên DMOJ thấy được contest/bài đặt riêng tư theo tổ chức, nên
    tự nhét người vào tổ chức bất kỳ là một đường vòng để mở nội dung riêng tư.
    """
    from judge.models import Organization
    if user.is_superuser:
        return list(Organization.objects.all())
    qs = Organization.objects.filter(Q(admins=user.profile) | Q(member=user.profile))
    return list(qs.distinct())


def _eligible_contests(user):
    """Contest để tích chọn cấp quyền vào: sắp mở / đang chạy / vừa xong, và người
    dùng có quyền sửa. Trả về list dict cho template."""
    import datetime

    from judge.models import Contest
    now = timezone.now()
    qs = (Contest.objects.filter(end_time__gte=now - datetime.timedelta(days=14),
                                 start_time__lte=now + datetime.timedelta(days=30))
          .order_by('start_time'))
    out = []
    for c in qs:
        if not (user.is_superuser or c.is_editable_by(user)):
            continue
        status = 'sắp mở' if now < c.start_time else ('đang chạy' if now <= c.end_time else 'vừa xong')
        out.append({'key': c.key, 'name': c.name, 'start': c.start_time,
                    'is_private': c.is_private, 'status': status})
    return out


def accounts_page(request):
    """Trang cấp tài khoản, chạy theo BA BƯỚC.

      1. Dán danh sách hoặc tải file lên, bấm "Tiếp theo".
      2. Trang hiện BẢNG TỔNG HỢP: từng dòng đọc được là ai, đã có tài khoản chưa,
         email nào, tổ chức nào. Kéo xuống mới tới các ô chọn việc — mặc định
         KHÔNG tích gì. Chọn xong bấm "Thực thi".
      3. Chạy thật, trả về ZIP gồm CSV kết quả (+ PDF nếu có tích in).

    Vì sao tách bước: trước đây dán xong bấm một nút là chạy luôn, người chạy chỉ
    biết mẻ vừa rồi đụng vào cái gì khi đọc cột trạng thái — lúc đó đã muộn. Bảng
    tổng hợp cho họ thấy trước, và vì mặc định không tích gì nên bấm nhầm thì
    không có gì xảy ra.

    Gác quyền: _may_manage_accounts (vào trang, tạo mới, in phiếu) và
    _may_edit_accounts (sửa/đổi mật khẩu tài khoản đã có). Lõi ở accounts.run_batch
    còn chặn cứng không đụng tài khoản quản trị. Hai cờ này phải bám đúng hai hàm
    đó; có thời chúng bám vào auth.add_user/auth.change_user, mà hai quyền Django
    này không cấp cho ai (xem docs/10), thành ra nhân viên vào trang chỉ thấy mỗi
    mục in phiếu.
    """
    from hcmus import accounts as acc

    if not _may_manage_accounts(request.user):
        raise PermissionDenied()

    may_edit = _may_edit_accounts(request.user)
    ctx = {
        'title': 'Cấp tài khoản',
        'buoc': 1,
        'default_url': request.build_absolute_uri('/').rstrip('/'),
        'contests': _eligible_contests(request.user),
        'grantable_groups': _grantable_groups(request.user),
        'may_edit_accounts': may_edit,
        # Cấp được cờ nhân viên: chính mình là nhân viên (ngang cấp).
        'is_staff_creator': request.user.is_staff,
        'mail_subject_default': acc.DEFAULT_MAIL_SUBJECT,
        'mail_body_default': acc.DEFAULT_MAIL_BODY,
    }

    if request.method != 'POST':
        return render(request, 'hcmus/accounts.html', ctx)

    # --- Nguồn dữ liệu: file tải lên, hoặc ô dán text, hoặc ô ẩn mang từ bước 1 ---
    text = ''
    # Giữ lại phần đã gõ TRƯỚC mọi đường thoát sớm, nếu không người dùng vừa dán
    # 700 dòng vừa chọn nhầm file to là mất sạch.
    ctx['keep_text'] = request.POST.get('text', '')
    ctx['email_domain'] = request.POST.get('email_domain', '').strip()
    upload = request.FILES.get('file')
    if upload is not None:
        if upload.size > 512 * 1024:
            ctx['error'] = _('Tệp lớn hơn 512 KB.')
            return render(request, 'hcmus/accounts.html', ctx)
        raw = upload.read()
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('latin-1')
    else:
        text = request.POST.get('text', '')

    if not text.strip():
        ctx['error'] = _('Chưa có dữ liệu: dán danh sách vào ô hoặc tải file lên.')
        return render(request, 'hcmus/accounts.html', ctx)

    ctx['keep_text'] = text
    email_domain = request.POST.get('email_domain', '').strip()
    ctx['email_domain'] = email_domain
    may_reveal = may_edit      # xem được thông tin tài khoản người khác hay không

    # Bấm "Quay lại sửa danh sách": về bước 1 nhưng GIỮ nguyên phần đã dán.
    if request.POST.get('buoc') == 'sua':
        return render(request, 'hcmus/accounts.html', ctx)

    # --- Bước 2: đọc thử rồi hiện bảng, KHÔNG ghi gì vào DB ---
    if request.POST.get('buoc') != 'chay':
        items = acc.preview_rows(text, email_domain, reveal=may_reveal)
        if not items:
            ctx['error'] = _('Không đọc được dòng hợp lệ nào (cần ít nhất cột username).')
            return render(request, 'hcmus/accounts.html', ctx)
        ctx.update(buoc=2, items=items, thong_ke=acc.thong_ke(items),
                   email_domain=email_domain, max_rows=acc.MAX_ROWS,
                   qua_dai=len(items) > acc.MAX_ROWS)
        return render(request, 'hcmus/accounts.html', ctx)

    # --- Bước 3: chạy thật ---
    do_create = request.POST.get('do_create') == 'on'
    do_update = request.POST.get('do_update') == 'on'
    do_reset = request.POST.get('do_reset') == 'on'
    want_slips = request.POST.get('want_slips') == 'on'
    contest_keys = request.POST.getlist('contests')

    # Không tin form: hai việc đụng tài khoản đã có luôn phải qua quyền thật.
    if (do_update or do_reset) and not may_edit:
        raise PermissionDenied()
    # Tuỳ chọn kèm theo chỉ có tác dụng khi đã chọn một VIỆC. Tích mỗi tuỳ chọn
    # rồi bấm thì phải báo đúng lý do, đừng nói "chưa tích gì" trong khi họ vừa tích.
    co_viec = do_create or do_update or do_reset or want_slips or contest_keys
    kem_theo = (request.POST.get('send_activation') == 'on'
                or request.POST.get('make_staff') == 'on'
                or request.POST.getlist('groups')
                or request.POST.get('org', '').strip())
    if not co_viec:
        loi = (_('Những ô bạn tích (gửi thư, nhóm quyền, tổ chức, cờ nhân viên) chỉ '
                 'chạy kèm một việc. Hãy tích thêm "tạo", "cập nhật", "đổi mật khẩu", '
                 '"in phiếu" hoặc một kỳ thi.') if kem_theo
               else _('Chưa chọn việc nào. Tích ít nhất một ô rồi bấm lại.'))
        ctx.update(buoc=2, items=acc.preview_rows(text, email_domain, reveal=may_edit),
                   email_domain=email_domain, error=loi, max_rows=acc.MAX_ROWS,
                   da_chon=request.POST)
        ctx['thong_ke'] = acc.thong_ke(ctx['items'])
        return render(request, 'hcmus/accounts.html', ctx)

    slip_opts = {
        'title': request.POST.get('slip_title', '').strip(),
        'contest': request.POST.get('slip_contest', '').strip(),
        'url': request.POST.get('slip_url', '').strip() or ctx['default_url'],
        'copies': _int_or(request.POST.get('badge_copies'), 3),
    }

    # --- Không đụng tài khoản: chỉ in phiếu / cấp quyền kỳ thi. Nhanh, chạy thẳng ---
    if not (do_create or do_update or do_reset):
        results = acc.parse_rows(text)
        for r in results:
            r['status'] = 'chỉ in phiếu / cấp quyền'
        ghi_chu = ''
        if kem_theo:
            ghi_chu = ('\n# Các ô "gửi thư / nhóm quyền / tổ chức / cờ nhân viên" KHÔNG '
                       'chạy: mẻ này không tạo và không cập nhật tài khoản nào.\n')
        note = _cap_quyen_contest(request.user, contest_keys, results)
        data = acc.build_zip(results, contest_note=note, want_slips=want_slips,
                             slip=slip_opts, ghi_chu=ghi_chu)
        resp = HttpResponse(data, content_type='application/zip')
        resp['Content-Disposition'] = 'attachment; filename="phieu-tk.zip"'
        return resp

    # --- Có ghi DB: sinh mật khẩu TRƯỚC, trao gói ngay, ghi DB ở chạy nền ---
    #
    # Băm mật khẩu tốn ~0,4 giây mỗi tài khoản nên mẻ vài trăm dòng chắc chắn vượt
    # trần 60 giây của nginx. Trước đây hậu quả là mất trắng gói mật khẩu trong khi
    # tài khoản vẫn được tạo. Nay mật khẩu được quyết ở đây và giao ngay cho người
    # chạy; celery chỉ việc ghi đúng bộ mật khẩu đó vào DB.
    try:
        rows = acc.kiem_truoc(text, email_domain,
                              send_activation=request.POST.get('send_activation') == 'on',
                              do_create=do_create)
    except ValueError as e:
        ctx.update(buoc=2, items=acc.preview_rows(text, email_domain, reveal=may_edit),
                   email_domain=email_domain, error=str(e), max_rows=acc.MAX_ROWS,
                   da_chon=request.POST)
        ctx['thong_ke'] = acc.thong_ke(ctx['items'])
        return render(request, 'hcmus/accounts.html', ctx)

    # Sinh theo MẺ, kiểm kho rò rỉ song song: gọi từng cái một thì 800 tài khoản
    # mất hơn ba phút và request chết ở ngưỡng cắt của nginx.
    _can = [r for r in rows if not r['password']]
    _moi = iter(acc.gen_passwords(len(_can)))
    _sinh = {r['username']: next(_moi) for r in _can}
    passwords = {r['username']: (r['password'] or _sinh[r['username']]) for r in rows}
    items = acc.preview_rows(text, email_domain, reveal=may_edit)
    du_doan = acc.du_doan(items, do_create, do_update, do_reset, passwords)

    # Chỉ nhận những nhóm mà CHÍNH người này được phép cấp — không tin POST.
    allowed = {g.name: g for g in _grantable_groups(request.user)}
    chosen = [n for n in request.POST.getlist('groups') if n in allowed]

    ghi_chu = '\n# Gói này dựng NGAY khi bấm, việc ghi vào hệ thống chạy nền.\n'
    ghi_chu += '# Cột trạng thái ở đây là DỰ KIẾN. Xem kết quả thật ở trang theo dõi.\n'
    if request.POST.get('make_staff') == 'on' and not do_create:
        ghi_chu += ('# Cờ "tình trạng nhân viên" chỉ áp cho tài khoản MỚI TẠO.\n')
    data = acc.build_zip(du_doan, want_slips=want_slips, slip=slip_opts, ghi_chu=ghi_chu)

    token = f'{request.user.id}-{secrets.token_urlsafe(18)}'
    _luu_goi(token, data)

    task = run_accounts_batch.delay(text, {
        'org': request.POST.get('org', '').strip(),
        'display_name': bool(request.POST.get('display_name')),
        'email_domain': email_domain,
        'send_activation': request.POST.get('send_activation') == 'on',
        'base_url': ctx['default_url'],
        'groups': chosen,
        # Nội dung thư đi từ tên miền của trường. Nhân viên thường chỉ được gửi
        # bản nháp mặc định; cho sửa tự do thì trang này thành công cụ gửi thư
        # giả mạo có kèm link thật của site.
        'mail_subject': request.POST.get('mail_subject', '').strip() if may_edit else '',
        'mail_body': request.POST.get('mail_body', '') if may_edit else '',
        'may_update': may_edit,
        'make_staff': request.POST.get('make_staff') == 'on',
        'do_create': do_create, 'do_update': do_update, 'do_reset': do_reset,
        'allowed_orgs': [o.pk for o in _grantable_orgs(request.user)],
        # Tạo tổ chức MỚI trên site là việc của quản trị, không phải của một trang
        # cấp tài khoản.
        'may_create_org': True,   # HCMUS: luôn lấy school làm tổ chức, tạo mới nếu chưa có
        'passwords': passwords,
        'contests': [c.key for c in _contest_objs(request.user, contest_keys)],
    })

    ctx.update(buoc=3, token=token, task_id=task.id, du_doan=du_doan,
               so_dong=len(rows), so_pass=sum(1 for r in du_doan if r['password']))
    return render(request, 'hcmus/accounts.html', ctx)


def _int_or(value, mac_dinh):
    try:
        return int(value)
    except (TypeError, ValueError):
        return mac_dinh


def _goi_dir():
    d = getattr(settings, 'HCMUS_ACCOUNT_CACHE',
                os.path.join(os.path.expanduser('~'), 'account-batches'))
    os.makedirs(d, exist_ok=True)
    return d


def _luu_goi(token, data):
    """Ghi gói ZIP xuống đĩa để tải lại được, và dọn gói cũ hơn 7 ngày."""
    import time
    d = _goi_dir()
    with open(os.path.join(d, f'{token}.zip'), 'wb') as f:
        f.write(data)
    han = time.time() - 7 * 86400
    for ten in os.listdir(d):
        duong = os.path.join(d, ten)
        if ten.endswith('.zip') and os.path.getmtime(duong) < han:
            os.remove(duong)


def _contest_objs(user, keys):
    if not keys:
        return []
    return [c for c in Contest.objects.filter(key__in=keys)
            if user.is_superuser or c.is_editable_by(user)]


def _cap_quyen_contest(user, keys, results):
    """Cấp quyền vào contest (private_contestants). Chỉ THÊM quyền, KHÔNG tạo lượt
    thi, KHÔNG đụng bảng xếp hạng."""
    from hcmus import accounts as acc
    contests = _contest_objs(user, keys)
    if not contests:
        return ''
    usernames = [r['username'] for r in results if r.get('username')]
    added = acc.add_users_to_contests(usernames, contests)
    lines = ['Cấp quyền vào contest (private_contestants, không tạo lượt thi):']
    for contest, n, note in added:
        lines.append(f'  {contest.key}: +{n} user' + (f'   [{note}]' if note else ''))
    return '\n'.join(lines) + '\n'


def accounts_download(request, token):
    """Tải lại gói mật khẩu đã dựng. Token gắn với người tạo ra nó."""
    if not _may_manage_accounts(request.user):
        raise PermissionDenied()
    if not re.fullmatch(r'\d+-[A-Za-z0-9_-]{10,64}', token or ''):
        raise Http404()
    if token.split('-', 1)[0] != str(request.user.id):
        raise PermissionDenied()
    duong = os.path.join(_goi_dir(), f'{token}.zip')
    if not os.path.exists(duong):
        raise Http404()
    return FileResponse(open(duong, 'rb'), as_attachment=True,
                        filename='tai-khoan.zip', content_type='application/zip')


def accounts_status(request, task_id):
    """Tiến độ + kết quả thật của mẻ đang chạy nền, cho trang kết quả gọi bằng JS."""
    if not _may_manage_accounts(request.user):
        raise PermissionDenied()
    from celery.result import AsyncResult
    res = AsyncResult(task_id)
    out = {'state': res.state}
    if res.state == 'PROGRESS' and isinstance(res.info, dict):
        out.update(done=res.info.get('done'), total=res.info.get('total'))
    elif res.state == 'SUCCESS':
        rows = res.result or []
        out['rows'] = [{'username': r.get('username'), 'status': r.get('status')}
                       for r in rows]
    elif res.state == 'FAILURE':
        out['error'] = str(res.info)
    return JsonResponse(out)


PENDING_LIMIT_DEFAULT = 3


def _co_quyen_giam_thi(user):
    return user.is_authenticated and user.has_perm('hcmus.view_print_queue')


def _xep_hang_in(profile, cp, code, language_name, pygments_name, problem_label,
                 submission=None):
    """Dựng PDF, đếm trang, chặn quá trần rồi xếp yêu cầu vào hàng đợi.

    Trả về (ok, thông_điệp). Không gửi máy in: giám thị tải PDF về rồi tự in.
    """
    from hcmus import printing
    from hcmus.models import ContestPrinter, PrintRequest, TeamRoom

    # cp=None nghĩa là nhân viên in ngoài kỳ thi (in tài liệu, thử hệ thống). Khi đó
    # không có kỳ thi để hỏi cờ cho phép, và cũng không áp hạn mức của đội nào.
    contest_id = cp.contest_id if cp is not None else None
    if contest_id is not None and not ContestPrinter.cho_phep_in(contest_id):
        return False, _('Kỳ thi này chưa bật in bài.')

    team = profile.display_name
    room = TeamRoom.room_of(profile.id)
    exam_site = TeamRoom.exam_site_of(profile.id)
    common = dict(profile=profile, submission=submission, contest_id=contest_id,
                  team=team, room=room, exam_site=exam_site, problem=(problem_label or '')[:100],
                  language=(language_name or '')[:40], pygments=(pygments_name or '')[:40],
                  source=code)

    try:
        _pdf, pages = printing.render_source_pdf(code, language_name, pygments_name,
                                                 team, room, problem_label)
    except Exception as e:  # noqa: BLE001
        return False, _('Không dựng được bản in: %s. Báo giám thị.') % e

    limit = getattr(settings, 'HCMUS_PRINT_PAGE_LIMIT', printing.PAGE_LIMIT_DEFAULT)
    if pages > limit:
        PrintRequest.objects.create(status=PrintRequest.REJECTED, pages=pages, **common)
        return False, _('Bài in dài %(p)d trang, vượt trần %(l)d trang nên KHÔNG in. '
                        'Hãy in gọn lại (bỏ phần thừa).') % {'p': pages, 'l': limit}

    # Hạn mức trang của cả kỳ thi, tính theo đội. Đếm cả yêu cầu đang chờ lẫn đã in,
    # nhưng KHÔNG đếm yêu cầu bị từ chối vì nó chưa tiêu tờ giấy nào.
    # Đếm rồi ghi phải nằm trong một transaction, và phải khoá một dòng để hai yêu cầu
    # gửi cùng lúc không cùng đọc được số cũ rồi cùng lọt qua hạn mức. Khoá đặt trên dòng
    # ContestPrinter của kỳ thi: mỗi kỳ thi một dòng nên rẻ, và nó cũng chính là dòng
    # giữ hạn mức. Ngoài kỳ thi (nhân viên) thì không có hạn mức nên không cần khoá.
    cho = getattr(settings, 'HCMUS_PRINT_PENDING_LIMIT', PENDING_LIMIT_DEFAULT)
    da_dung = 0
    with transaction.atomic():
        han = 0
        if contest_id is not None:
            khoa = (ContestPrinter.objects.select_for_update()
                    .filter(contest_id=contest_id).first())
            han = khoa.page_quota if khoa else 0
        if han:
            da_dung = (PrintRequest.objects
                       .filter(profile=profile, contest_id=contest_id)
                       .exclude(status=PrintRequest.REJECTED)
                       .aggregate(t=Sum('pages'))['t'] or 0)
            if da_dung + pages > han:
                return False, _('Đội bạn đã in %(d)d trang trong tổng hạn mức %(h)d trang '
                                'của kỳ thi. Bản này %(p)d trang nên vượt mức, hệ thống '
                                'không nhận. Còn lại %(c)d trang.') % {
                                    'd': da_dung, 'h': han, 'p': pages,
                                    'c': max(han - da_dung, 0)}

        # Chặn dội hàng đợi: mỗi đội chỉ được có vài yêu cầu chưa in cùng lúc, để giám
        # thị không phải bơi trong hàng đợi của một đội duy nhất.
        dang_cho = PrintRequest.objects.filter(profile=profile, contest_id=contest_id,
                                               status=PrintRequest.QUEUED).count()
        if dang_cho >= cho:
            return False, _('Bạn đang có %(n)d yêu cầu in chưa được in. Chờ giám thị mang '
                            'bản in tới rồi hãy gửi tiếp.') % {'n': dang_cho}

        # Nhãn tự sinh phải tính lại ở đây chứ không tin giá trị nhúng trong form: bấm
        # Back rồi gửi lại sẽ mang theo nhãn cũ và hai bản in trùng số.
        if re.fullmatch(r'%s-print\d+' % re.escape(profile.display_name),
                        common.get('problem') or ''):
            common['problem'] = _nhan_ban_in(profile, contest_id)[:100]

        PrintRequest.objects.create(status=PrintRequest.QUEUED, pages=pages, **common)
    if han:
        con = max(han - (da_dung + pages), 0)
        return True, _('Đã gửi yêu cầu in (%(p)d trang). Giám thị sẽ in và mang tới bàn của '
                       'bạn. Đội bạn còn %(c)d trang trong hạn mức.') % {'p': pages, 'c': con}
    return True, _('Đã gửi yêu cầu in (%(p)d trang). Giám thị sẽ in và mang tới bàn của bạn.') \
        % {'p': pages}


def _nhan_ban_in(profile, contest_id):
    """Nhãn gợi ý cho bản in kế tiếp: <tên đội>-printNN.

    NN đếm theo số bản in đội này đã gửi trong cùng phạm vi (một kỳ thi, hoặc ngoài
    kỳ thi với nhân viên). Bản bị từ chối không tính, cho khớp với cách tính hạn mức.
    Có số thứ tự thì giám thị xếp giấy theo đội dễ hơn hẳn, và thí sinh biết bản nào
    là bản nào khi cầm nhiều tờ.
    """
    from hcmus.models import PrintRequest
    da_co = (PrintRequest.objects
             .filter(profile=profile, contest_id=contest_id)
             .exclude(status=PrintRequest.REJECTED)
             .count())
    return '%s-print%02d' % (profile.display_name, da_co + 1)


def _ky_thi_dang_du(profile):
    """Lượt dự kỳ thi đang diễn ra của thí sinh, hoặc None."""
    cp = profile.current_contest
    if cp is None or cp.ended:
        return None
    return cp


@require_POST
def print_submission(request, submission):
    """Thí sinh bấm 'In bài' từ trang bài nộp của mình."""
    from judge.models import Submission

    if not request.user.is_authenticated:
        raise PermissionDenied()
    sub = get_object_or_404(
        Submission.objects.select_related('user__user', 'problem', 'language', 'source'),
        id=submission)
    profile = request.user.profile

    def result(ok, message):
        return render(request, 'hcmus/print-result.html',
                      {'title': _('In bài'), 'ok': ok, 'message': message, 'submission': sub})

    if sub.user_id != profile.id:
        raise PermissionDenied()
    cp = _ky_thi_dang_du(profile)
    if cp is None or sub.contest_object_id != cp.contest_id:
        # Nhân viên in được bài nộp của chính mình bất cứ lúc nào (thử hệ thống, in lại
        # tài liệu). Thí sinh thì chỉ in trong kỳ thi đang dự.
        if not (request.user.is_staff or _co_quyen_giam_thi(request.user)):
            return result(False, _('Chỉ in được bài bạn đã nộp trong kỳ thi đang diễn ra.'))
        cp = None

    ok, msg = _xep_hang_in(profile, cp, sub.source.source, sub.language.name,
                           sub.language.pygments, sub.problem.name, submission=sub)
    return result(ok, msg)


class PrintCodeForm(forms.Form):
    """Dán mã nguồn để in, dùng cho phần mã không nằm trong bài nộp nào."""
    problem = forms.CharField(label=_('Nhãn bản in'), max_length=100, required=False,
                              help_text=_('Để giám thị và bạn nhận ra bản in giữa một '
                                          'chồng giấy. Để nguyên cũng được.'))
    language = forms.ChoiceField(label=_('Ngôn ngữ'), required=False,
                                 help_text=_('Chỉ để tô màu cho dễ đọc, không ảnh hưởng '
                                             'nội dung in.'))
    code = forms.CharField(label=_('Mã nguồn'), widget=forms.Textarea(attrs={'rows': 18}))

    def __init__(self, *args, ten_ngon_ngu=(), nhan_mac_dinh='', **kwargs):
        super().__init__(*args, **kwargs)
        # Gõ tay tên ngôn ngữ thì rất dễ sai một ký tự rồi mất tô màu mà không biết
        # vì sao, nên cho chọn trong danh sách lấy thẳng từ bảng Language.
        self.fields['language'].choices = ([('', _('(không tô màu)'))]
                                           + [(t, t) for t in ten_ngon_ngu])
        mac_dinh = next((t for t in ten_ngon_ngu if t == 'C++20'), '')
        self.fields['language'].initial = mac_dinh
        if nhan_mac_dinh:
            self.fields['problem'].initial = nhan_mac_dinh

    def clean_code(self):
        code = self.cleaned_data['code']
        if not code.strip():
            raise forms.ValidationError(_('Chưa có mã nguồn để in.'))
        return code


@login_required
def print_page(request):
    """Trang in bài của thí sinh.

    Ba việc trên một trang, theo đúng thứ tự thí sinh nghĩ: chọn bài nộp muốn in,
    xem lại mã nguồn cho chắc, rồi bấm yêu cầu in. Phần dán mã tay để cuối, cho
    trường hợp muốn in thứ chưa nộp.
    """
    from judge.models import Language, Submission
    from hcmus.models import ContestPrinter, PrintRequest

    profile = request.user.profile
    cp = _ky_thi_dang_du(profile)
    ctx = {'title': _('In bài'), 'cp': cp}

    # Nhân viên in được cả khi không ở trong kỳ thi nào: họ cần in tài liệu điều hành
    # và cần thử đường in trước giờ thi. Lúc đó chỉ có ô dán mã, không có danh sách bài
    # nộp và không áp hạn mức của đội nào.
    # Người trực thi mới là người cần in tài liệu và cần thử đường in trước giờ thi,
    # mà giám thị thì cố ý KHÔNG phải staff (hàng đợi in gác theo quyền, không theo cờ).
    # Gác bằng is_staff là khoá đúng những người cần dùng nhất.
    nhan_vien = request.user.is_staff or _co_quyen_giam_thi(request.user)
    ctx['nhan_vien_ngoai_ky_thi'] = cp is None and nhan_vien
    if cp is None and not nhan_vien:
        ctx['loi'] = _('Bạn không ở trong kỳ thi nào đang diễn ra. Vào kỳ thi và bấm '
                       'Tham gia trước đã.')
        return render(request, 'hcmus/print-form.html', ctx)
    if cp is not None and not ContestPrinter.cho_phep_in(cp.contest_id):
        if not nhan_vien:
            ctx['loi'] = _('Kỳ thi này chưa bật in bài.')
            return render(request, 'hcmus/print-form.html', ctx)
        # Nhân viên vẫn in được, nhưng in với tư cách ngoài kỳ thi.
        cp = None
        ctx['cp'] = None
        ctx['nhan_vien_ngoai_ky_thi'] = True

    ngon_ngu = list(Language.objects.order_by('name').values_list('name', 'pygments'))
    ten_ngon_ngu = [n for n, _p in ngon_ngu]
    nhan = _nhan_ban_in(profile, cp.contest_id if cp else None)

    if request.method == 'POST':
        form = PrintCodeForm(request.POST, ten_ngon_ngu=ten_ngon_ngu, nhan_mac_dinh=nhan)
        if form.is_valid():
            ten = form.cleaned_data['language'].strip()
            ok, msg = _xep_hang_in(profile, cp, form.cleaned_data['code'], ten,
                                   dict(ngon_ngu).get(ten, ''),
                                   form.cleaned_data['problem'].strip() or nhan)
            return render(request, 'hcmus/print-result.html',
                          {'title': _('In bài'), 'ok': ok, 'message': msg, 'submission': None})
    else:
        form = PrintCodeForm(ten_ngon_ngu=ten_ngon_ngu, nhan_mac_dinh=nhan)
    ctx['form'] = form

    if cp is None:
        ctx['bai_nop'] = []
        ctx['da_gui'] = set()
        return render(request, 'hcmus/print-form.html', ctx)

    # Hạn mức trang của đội, để thí sinh thấy trước khi bấm chứ không phải bấm rồi mới biết.
    han = ContestPrinter.han_muc(cp.contest_id)
    if han:
        da_dung = (PrintRequest.objects
                   .filter(profile=profile, contest_id=cp.contest_id)
                   .exclude(status=PrintRequest.REJECTED)
                   .aggregate(t=Sum('pages'))['t'] or 0)
        ctx['han_muc'] = han
        ctx['da_dung'] = da_dung
        ctx['con_lai'] = max(han - da_dung, 0)

    # Bài nộp của chính mình trong kỳ thi này, mới nhất lên đầu.
    bai_nop = (Submission.objects
               .filter(user=profile, contest_object_id=cp.contest_id)
               .select_related('problem', 'language')
               .order_by('-id')[:60])
    ctx['bai_nop'] = bai_nop

    # Đã gửi in rồi thì đánh dấu, để thí sinh khỏi bấm hai lần cho cùng một bài.
    ctx['da_gui'] = set(PrintRequest.objects
                        .filter(profile=profile, contest_id=cp.contest_id)
                        .exclude(submission=None)
                        .values_list('submission_id', flat=True))
    ctx['dang_cho'] = PrintRequest.objects.filter(
        profile=profile, contest_id=cp.contest_id, status=PrintRequest.QUEUED).count()

    # Chọn một bài để xem lại mã nguồn trước khi in.
    chon = request.GET.get('sub')
    if chon and chon.isdigit():
        sub = Submission.objects.filter(id=int(chon), user=profile,
                                        contest_object_id=cp.contest_id).select_related(
                                            'problem', 'language', 'source').first()
        if sub is None:
            ctx['loi_chon'] = _('Không tìm thấy bài nộp đó trong kỳ thi này.')
        else:
            ctx['sub'] = sub
            ctx['ma_nguon'] = sub.source.source
    return render(request, 'hcmus/print-form.html', ctx)


def _co_quyen_truc_thi(user):
    return user.is_authenticated and user.has_perm('hcmus.use_war_room')


def _war_danh_sach(key, chi_viec):
    """Danh sách tin của phòng dã chiến, dùng chung cho trang và cho đường lấy lại khối.

    Một dòng chat phẳng, không tách theo luồng trả lời: trực thi cần đọc lướt theo thời
    gian chứ không cần cây hội thoại. Lấy 200 tin gần nhất rồi đảo lại để cũ ở trên, mới
    ở dưới, giống mọi khung chat.
    """
    from hcmus.models import WarMessage

    qs = (WarMessage.objects
          .select_related('author__user', 'done_by__user', 'contest', 'parent__author__user'))
    if key:
        qs = qs.filter(contest__key=key)
    if chi_viec:
        # retracted=False phòng cho các tin thu hồi từ trước lúc có luật "thu hồi là xong".
        qs = qs.filter(done=False, retracted=False, kind=WarMessage.BOT)
    return list(qs.order_by('-created')[:200])[::-1]


def _nguoi_truc_thi():
    """Những username có thể bị tag trong phòng dã chiến.

    Lấy đúng người có quyền vào phòng, gồm cả quyền cấp thẳng cho user, cấp qua nhóm,
    và superuser. Không lấy cả site: gợi ý tên 170 đội thì danh sách thành vô dụng.
    """
    from django.contrib.auth.models import User
    # is_active=True là bắt buộc: cổng vào phòng là has_perm, mà ModelBackend trả
    # False cho tài khoản đã khoá. Không lọc thì gợi ý ra tên người không vào được
    # phòng, tag họ xong ngồi chờ một người không bao giờ đọc.
    # .distinct() vì hai nhánh OR đi qua hai quan hệ nhiều-nhiều, mỗi user nở ra
    # nhiều dòng; set() ở ngoài vẫn đúng kết quả nhưng để CSDL làm việc thừa.
    q = (Q(user_permissions__codename='use_war_room') |
         Q(groups__permissions__codename='use_war_room') |
         Q(is_superuser=True))
    return sorted(set(User.objects.filter(q, is_active=True)
                      .values_list('username', flat=True).distinct()))


def _to_mau_tag(body, ten_hop_le, toi=None):
    """Đổi @username thành HTML đã tô, trả về chuỗi an toàn để nhúng thẳng.

    Thoát HTML TRƯỚC rồi mới chèn thẻ, không bao giờ ngược lại: nội dung do người
    dùng gõ, làm ngược là mở cửa cho chèn mã.

    Chỉ tô những tên có thật trong danh sách. Tô bừa mọi chuỗi sau @ thì địa chỉ thư
    và cú pháp mảng cũng sáng lên, nhìn một lúc là mắt bỏ qua hết, mà đúng lúc cần
    thấy thì không thấy.
    """
    from django.utils.html import escape
    from django.utils.safestring import mark_safe

    an_toan = escape(body)
    if not ten_hop_le:
        return mark_safe(an_toan)
    # Tên dài trước, để @abc không ăn mất phần đầu của @abcdef.
    mau = _mau_nhac(ten_hop_le)
    if mau is None:
        return mark_safe(an_toan)

    def thay(m):
        ten = m.group(1)
        lop = 'war-tag war-tag-toi' if toi and ten == toi else 'war-tag'
        return '<span class="%s">@%s</span>' % (lop, ten)

    return mark_safe(mau.sub(thay, an_toan))


def _mau_nhac(ten_hop_le):
    """Biểu thức nhận @tên. Dựng một lần, dùng cho CẢ tô màu lẫn cờ "có người gọi tôi".

    Trước đây cờ đó dùng phép tìm chuỗi con `('@' + toi) in body`, lệch hẳn với luật tô
    màu. Hai chỗ lệch nhau thì sinh ra đúng hai kiểu sai mà lookbehind và \b ở đây đã
    chặn: tin nhắc @thaily làm sáng vạch của người tên thai, và địa chỉ thư a@thai.com
    cũng tính là gọi tên. Giờ một luật, hai nơi dùng chung.
    """
    if not ten_hop_le:
        return None
    # (?<!...) để @ phải đứng đầu từ. Tên dài xếp trước, để @abc không ăn mất phần đầu
    # của @abcdef.
    return re.compile(r'(?<![A-Za-z0-9_.@-])@(' +
                      '|'.join(re.escape(t) for t in
                               sorted(ten_hop_le, key=len, reverse=True)) + r')\b')


def _gan_them_cho_tin(items, request, ten_hop_le):
    """Gắn vào mỗi tin: thân tin đã tô tag, số tim, mình đã thả tim chưa.

    Đếm tim bằng MỘT truy vấn gộp cho cả trang chứ không hỏi từng tin: 200 tin là 200
    truy vấn, mà khối này còn được dựng lại mỗi lần có người nhắn.
    """
    from django.db.models import Count
    from hcmus.models import WarTim

    toi = request.user.username if request.user.is_authenticated else None
    mau_toi = _mau_nhac([toi]) if toi else None
    ids = [m.id for m in items]
    dem = dict(WarTim.objects.filter(message_id__in=ids).values_list('message_id')
               .annotate(n=Count('id')))
    cua_toi = set()
    if request.user.is_authenticated:
        cua_toi = set(WarTim.objects.filter(message_id__in=ids, profile=request.profile)
                      .values_list('message_id', flat=True))
    for m in items:
        m.than_html = _to_mau_tag(m.body, ten_hop_le, toi)
        m.so_tim = dem.get(m.id, 0)
        m.toi_da_tim = m.id in cua_toi
        # Tin đã thu hồi thì nội dung bị thay bằng chữ "đã xoá", làm nổi bật một
        # dòng trống không giúp gì, chỉ gây chú ý nhầm.
        m.tag_toi = bool(mau_toi) and not m.retracted and bool(mau_toi.search(m.body))
    return items


def _duong_ve_phong(key, chi_viec):
    """Đường quay về phòng dã chiến, giữ nguyên bộ lọc đang xem.

    Phải dựng từ tên route chứ KHÔNG lấy request.get_full_path(). Khối tin được
    render ở hai nơi: lần tải trang thì request là /phong-da-chien/, nhưng mỗi lần
    máy chủ đẩy sự kiện thì nó render lại qua war_feed, lúc đó get_full_path() là
    /phong-da-chien/tin/. Ô next trong các form thao tác mà lấy đường đó thì bấm
    "Tích đã xong" xong người trực thi rơi vào khối HTML trần, không có giao diện.
    """
    tv = []
    if key:
        tv.append('contest=' + key)
    if chi_viec:
        tv.append('viec=1')
    return reverse('hcmus_war_room') + (('?' + '&'.join(tv)) if tv else '')


@user_passes_test(_co_quyen_truc_thi)
def war_feed(request):
    """Trả về RIÊNG khối tin, để trang thay tại chỗ khi máy chủ đẩy sự kiện xuống.

    Không trả cả trang vì ô soạn tin phải giữ nguyên chữ người dùng đang gõ.
    """
    key = (request.GET.get('contest') or '').strip()
    chi_viec = request.GET.get('viec') == '1'
    ten = _nguoi_truc_thi()
    return render(request, 'hcmus/war-chat.html', {
        'items': _gan_them_cho_tin(_war_danh_sach(key, chi_viec), request, ten),
        'contest': key,
        'chi_viec': chi_viec,
        'duong_ve': _duong_ve_phong(key, chi_viec),
    })


@user_passes_test(_co_quyen_truc_thi)
def war_room(request):
    """Phòng dã chiến: chat của trực thi cộng bảng tin của bot, chung một dòng thời gian.

    Hiển thị như một khung chat phẳng, cũ ở trên mới ở dưới. Trang tự làm mới trong
    giờ thi nên có một đoạn JS cuộn xuống đáy sau mỗi lần nạp; đổi lại, người đọc
    không phải đảo ngược thứ tự trong đầu khi theo dõi một cuộc trao đổi.
    """
    from hcmus.models import WarMessage
    from judge.models import Contest

    profile = request.user.profile
    key = (request.GET.get('contest') or '').strip()
    chi_viec = request.GET.get('viec') == '1'

    if request.method == 'POST':
        noi_dung = (request.POST.get('body') or '').strip()
        if noi_dung:
            ct = Contest.objects.filter(key=key).first() if key else None
            cha = None
            tra_loi = request.POST.get('parent')
            if tra_loi and tra_loi.isdigit():
                cha = WarMessage.objects.filter(pk=int(tra_loi)).first()
                if cha is not None:
                    # Trả lời của trả lời thì vẫn gắn vào tin gốc: một tầng là đủ
                    # cho trực thi, lồng sâu hơn thì đọc rối trong lúc gấp.
                    cha = cha.parent or cha
                    ct = cha.contest
            sua_id = (request.POST.get('sua') or '').strip()
            if sua_id.isdigit():
                # Chỉ sửa tin chat của chính mình, và không sửa tin bot: tin bot là bản
                # ghi việc đã xảy ra, sửa được thì mất tác dụng đối chiếu.
                cu_tin = WarMessage.objects.filter(pk=int(sua_id), author=profile,
                                                   kind=WarMessage.CHAT,
                                                   retracted=False).first()
                if cu_tin is not None:
                    cu_tin.body = noi_dung[:2000]
                    cu_tin.save(update_fields=['body'])
                    # Tim ở đây là biên nhận ĐÃ ĐỌC. Sửa xong mà giữ nguyên số tim thì
                    # con số khẳng định một điều sai: mọi người đã đọc đoạn chữ mới,
                    # trong khi họ chỉ đọc đoạn cũ. Gỡ hết, ai đọc lại thì thả lại.
                    cu_tin.tims.all().delete()
            else:
                WarMessage.objects.create(contest=ct, author=profile, parent=cha,
                                          kind=WarMessage.CHAT, body=noi_dung[:2000])
        return HttpResponseRedirect(request.get_full_path())

    ten_truc_thi = _nguoi_truc_thi()
    items = _gan_them_cho_tin(_war_danh_sach(key, chi_viec), request, ten_truc_thi)

    # .order_by() rỗng + set(): xem chú thích cùng kiểu ở print_queue. Contest hiện
    # không khai Meta.ordering nên chưa dính, nhưng chỉ cần upstream thêm một dòng
    # ordering là menu này cũng đổ ra hàng trăm mục trùng mà không ai sửa gì ở đây.
    cac_contest = sorted({k for k in Contest.objects.filter(war_messages__isnull=False)
                          .order_by().values_list('key', flat=True).distinct() if k})
    # Tin đang được trả lời, để ô soạn hiện rõ mình đang trả lời ai.
    tra_loi_id = (request.GET.get('tra_loi') or '').strip()
    tra_loi = (WarMessage.objects.select_related('author__user')
               .filter(pk=int(tra_loi_id)).first()) if tra_loi_id.isdigit() else None
    sua_id = (request.GET.get('sua') or '').strip()
    sua = (WarMessage.objects.filter(pk=int(sua_id), author=profile,
                                     kind=WarMessage.CHAT, retracted=False).first()
           if sua_id.isdigit() else None)
    # Đường để trang hỏi lại riêng khối tin, giữ nguyên bộ lọc đang xem.
    tv = []
    if key:
        tv.append('contest=' + key)
    if chi_viec:
        tv.append('viec=1')
    truy_van = ('?' + '&'.join(tv)) if tv else ''

    return render(request, 'hcmus/war-room.html', {
        'title': _('Phòng dã chiến'),
        'items': items,
        'tra_loi': tra_loi,
        'sua': sua,
        'truy_van': truy_van,
        'duong_ve': _duong_ve_phong(key, chi_viec),
        'cac_contest': cac_contest,
        'contest': key,
        'chi_viec': chi_viec,
        'ten_truc_thi': ten_truc_thi,
        # Loại tin thu hồi cho khớp bộ lọc 'chỉ việc chưa xong', nếu không thì con số
        # trên đầu trang và danh sách bên dưới nói hai điều khác nhau.
        'con_viec': WarMessage.objects.filter(done=False, retracted=False,
                                              kind=WarMessage.BOT).count(),
    })


@require_POST
@user_passes_test(_co_quyen_truc_thi)
def war_tim(request, pk):
    """Thả tim hoặc bỏ tim một tin. Bấm lại là gỡ, không cần nút riêng.

    Dùng get_or_create/delete chứ không đọc rồi ghi: hai tab cùng bấm thì cách đọc
    trước ghi sau tạo ra hai bản ghi, mà ràng buộc duy nhất ở CSDL sẽ ném lỗi 500 vào
    mặt người trực thi. IntegrityError ở đây nghĩa là người kia bấm trước, tức việc
    đã xong rồi, nên nuốt là đúng chứ không phải giấu lỗi.
    """
    from django.db import IntegrityError
    from django.http import JsonResponse
    from django.utils.http import url_has_allowed_host_and_scheme
    from hcmus.models import WarMessage, WarTim

    # Tin đã thu hồi thì giao diện đã ẩn nút, nhưng khối tin nằm trên màn hình tới 30
    # giây nên cú bấm cũ vẫn tới được. Chặn ở đây, không thì sinh ra dòng tim cho một
    # tin không còn chỗ nào gỡ lại được.
    m = get_object_or_404(WarMessage, pk=pk, retracted=False)
    try:
        doi, moi_tao = WarTim.objects.get_or_create(message=m, profile=request.profile)
        if not moi_tao:
            doi.delete()
    except IntegrityError:
        # Người kia bấm trước, tức việc đã xong. Nuốt là đúng chứ không phải giấu lỗi.
        moi_tao = True
    so = WarTim.objects.filter(message=m).count()

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'so': so, 'cua_toi': moi_tao})

    # Đường dự phòng khi không có JS. next phải là đường nội bộ: nhận thẳng giá trị
    # người gửi là mở sẵn một cú chuyển hướng ra site lạ.
    ve = request.POST.get('next') or ''
    if not url_has_allowed_host_and_scheme(ve, allowed_hosts={request.get_host()},
                                           require_https=request.is_secure()):
        ve = reverse('hcmus_war_room')
    return HttpResponseRedirect(ve)


@require_POST
@user_passes_test(_co_quyen_truc_thi)
def war_action(request, pk, hanh_dong):
    """Thu hồi, tích hoàn thành, hoặc bầu một tin."""
    from django.utils import timezone
    from hcmus.models import WarMessage

    m = get_object_or_404(WarMessage, pk=pk)
    profile = request.user.profile
    quay_ve = HttpResponseRedirect(request.POST.get('next') or reverse('hcmus_war_room'))

    if hanh_dong == 'thu-hoi':
        # Chỉ tác giả rút lời của mình; superuser gỡ được tin của bất kỳ ai.
        if m.author_id != profile.id and not request.user.is_superuser:
            raise PermissionDenied()
        m.retracted = True
        m.retracted_by = profile
        # Tin đã thu hồi thì không còn việc gì để làm với nó nữa, nên tính luôn là
        # xong. Không làm vậy thì nó nằm mãi trong bộ lọc "chỉ việc chưa xong" và
        # người trực thi cứ thấy một việc tồn mà mở ra thì trống.
        # Nếu trước đó đã có người tích xong thật thì giữ nguyên dấu vết của họ,
        # thu hồi chỉ bổ sung trạng thái chứ không xoá công của người khác.
        truong = ['retracted', 'retracted_by', 'done']
        if not m.done:
            m.done_by = profile
            m.done_at = timezone.now()
            truong += ['done_by', 'done_at']
        m.done = True
        m.save(update_fields=truong)
    elif hanh_dong == 'xong':
        m.done = not m.done
        m.done_by = profile if m.done else None
        m.done_at = timezone.now() if m.done else None
        m.save(update_fields=['done', 'done_by', 'done_at'])
    elif hanh_dong == 'noi-bat':
        m.noi_bat = not m.noi_bat
        m.save(update_fields=['noi_bat'])
    else:
        raise Http404()
    return quay_ve


@require_POST
def war_clear(request):
    """Superuser xoá sạch phòng dã chiến, CHỪA LẠI các tin đang ghim (noi_bat=True).

    Tin ghim là thứ cố ý giữ cho cả ca thấy (lời chào, hướng dẫn chung), nên nó là
    ranh giới tự nhiên của "xoá hết": muốn tin nào sống qua các lần dọn thì ghim nó
    lại trước. Chỉ superuser, vì đây là xoá vĩnh viễn cả một dòng thời gian mà trong
    giờ thi có thể phải truy lại.
    """
    from django.db import transaction
    from django.utils.http import url_has_allowed_host_and_scheme
    from hcmus.models import WarMessage

    # is_active cộng is_superuser: superuser đã bị khoá (is_active=False) mà token API
    # còn hiệu lực vẫn tới được đây vì token bỏ qua CSRF và không lọc is_active; has_perm
    # của các view lân cận vốn chặn tài khoản khoá, ở đây không qua has_perm nên tự kiểm.
    if not (request.user.is_active and request.user.is_superuser):
        raise PermissionDenied()
    # Xét noi_bat NGAY lúc xoá (không chụp danh sách id trước), để tin vừa được ghim giữa
    # chừng không bị xoá nhầm. Gỡ cha của MỌI tin ghim trước: tin ghim thành top-level nên
    # không còn đường CASCADE từ tin bị xoá tới nó (parent on_delete=CASCADE). Một giao dịch.
    with transaction.atomic():
        WarMessage.objects.filter(noi_bat=True, parent__isnull=False).update(parent=None)
        WarMessage.objects.filter(noi_bat=False).delete()
    ve = request.POST.get('next') or ''
    if not url_has_allowed_host_and_scheme(ve, allowed_hosts={request.get_host()},
                                           require_https=request.is_secure()):
        ve = reverse('hcmus_war_room')
    return HttpResponseRedirect(ve)


@user_passes_test(_co_quyen_giam_thi)
def print_queue(request):
    """Hàng đợi in cho giám thị: lọc theo phòng, tải PDF, đánh dấu đã in."""
    from hcmus.models import PrintRequest, TeamRoom

    # Giám thị in chỉ thấy yêu cầu từ ĐIỂM THI của chính mình. Superuser và người có
    # quyền view_all_print_sites (điều phối trung tâm) xem mọi điểm. Khớp không phân
    # biệt hoa thường để 'HCMUS' và 'hcmus' vẫn gộp; điểm thi để trống (thi một nơi)
    # khớp các yêu cầu cũng để trống, nên vẫn thấy hết như trước.
    xem_het = request.user.is_superuser or request.user.has_perm('hcmus.view_all_print_sites')
    diem_thi = None if xem_het else TeamRoom.exam_site_of(request.user.profile.id)

    def trong_diem(q):
        return q if diem_thi is None else q.filter(exam_site__iexact=diem_thi)

    qs = trong_diem(PrintRequest.objects.select_related('contest', 'profile__user', 'printed_by__user')
                    .order_by('status', 'created'))
    phong = (request.GET.get('phong') or '').strip()
    trang_thai = (request.GET.get('tt') or PrintRequest.QUEUED).strip()
    contest = (request.GET.get('contest') or '').strip()

    if phong:
        qs = qs.filter(room=phong)
    if trang_thai and trang_thai != 'tatca':
        qs = qs.filter(status=trang_thai)
    if contest:
        qs = qs.filter(contest__key=contest)

    # .order_by() rỗng là BẮT BUỘC, không phải thừa. PrintRequest.Meta.ordering là
    # ['-created'], mà Django thì thêm mọi cột trong order_by vào SELECT, nên
    # .distinct() hoá ra lọc trùng trên cặp (room, created) chứ không trên room.
    # Đã đo trên dữ liệu thật của kỳ thi: 177 mục đổ ra menu trong khi chỉ có 9 phòng
    # và 1 kỳ thi. set() ở ngoài là lớp chắn thứ hai, phòng khi sau này ai đó bỏ
    # .order_by() đi.
    tat_ca = trong_diem(PrintRequest.objects.all())
    cac_phong = sorted({p for p in tat_ca.order_by()
                        .values_list('room', flat=True).distinct() if p})
    cac_contest = sorted({k for k in tat_ca.exclude(contest=None).order_by()
                          .values_list('contest__key', flat=True).distinct() if k})
    return render(request, 'hcmus/print-queue.html', {
        'title': _('Hàng đợi in bài'),
        'items': qs[:300],
        'cac_phong': cac_phong,
        'cac_contest': cac_contest,
        'phong': phong,
        'tt': trang_thai,
        'contest': contest,
        'diem_thi': diem_thi,
        'xem_het': xem_het,
        'so_cho': trong_diem(PrintRequest.objects.filter(status=PrintRequest.QUEUED)).count(),
        'STATUS': PrintRequest.STATUS,
    })


def _pr_trong_tam(request, pk):
    """Lấy PrintRequest theo pk nhưng GÁC theo điểm thi của giám thị: người không
    xem-hết chỉ với tới yêu cầu cùng điểm thi của mình (khớp không phân biệt hoa
    thường; điểm trống khớp điểm trống). Ngoài phạm vi thì 404, không lộ là có tồn tại."""
    from hcmus.models import PrintRequest, TeamRoom
    qs = PrintRequest.objects.all()
    if not (request.user.is_superuser or request.user.has_perm('hcmus.view_all_print_sites')):
        qs = qs.filter(exam_site__iexact=TeamRoom.exam_site_of(request.user.profile.id))
    return get_object_or_404(qs, pk=pk)


@user_passes_test(_co_quyen_giam_thi)
def print_download(request, pk):
    """Tải PDF của một yêu cầu in. Dựng lại mỗi lần nên tải lại bao nhiêu cũng được."""
    from hcmus import printing
    from hcmus.models import PrintRequest

    pr = _pr_trong_tam(request, pk)
    # Trạng thái từ chối nay có hai nguồn: quá trần trang, và giám thị bấm "không in
    # được" (kẹt giấy, in hỏng). Khoá tải về theo trạng thái sẽ cướp mất bản in của
    # đúng tình huống thứ hai, nên cho tải về mọi trạng thái; in hay không là việc của
    # giám thị, bản PDF dựng lại từ mã nguồn đã lưu nên tải bao nhiêu lần cũng được.
    try:
        pdf, _pages = printing.render_request_pdf(pr)
    except Exception as e:  # noqa: BLE001
        return HttpResponse(_('Không dựng được bản in: %s') % e, status=500,
                            content_type='text/plain; charset=utf-8')
    ten = 'in-%s-%s-%d.pdf' % (re.sub(r'[^\w]+', '-', pr.room or 'khong-phong'),
                               re.sub(r'[^\w]+', '-', pr.team or 'doi'), pr.pk)
    resp = HttpResponse(pdf, content_type='application/pdf')
    resp['Content-Disposition'] = 'attachment; filename="%s"' % ten
    return resp


@require_POST
@user_passes_test(_co_quyen_giam_thi)
def print_mark(request, pk):
    """Đánh dấu một yêu cầu đã in xong."""
    from django.http import HttpResponseRedirect
    from hcmus.models import PrintRequest

    pr = _pr_trong_tam(request, pk)
    if pr.status == PrintRequest.QUEUED:
        pr.danh_dau_da_in(request.user.profile)
        _tat_tin_bot_cua_ban_in(pr, request.user.profile)
    return HttpResponseRedirect(request.POST.get('next') or reverse('hcmus_print_queue'))


def _tat_tin_bot_cua_ban_in(pr, profile):
    """Tích xong tin bot đã báo yêu cầu in này.

    Mỗi yêu cầu in sinh một tin bot trong phòng dã chiến với done=False. Xử lý xong bản
    in mà tin bot vẫn nằm đó thì bộ đếm "việc chưa xong" chỉ tăng chứ không bao giờ
    giảm, và tới trưa thì bộ lọc việc trở nên vô dụng đúng lúc cần nó nhất.
    """
    from django.utils import timezone
    from hcmus.models import WarMessage

    (WarMessage.objects
     .filter(kind=WarMessage.BOT, event='print#%d' % pr.id, done=False)
     .update(done=True, done_by=profile, done_at=timezone.now()))


@require_POST
@user_passes_test(_co_quyen_giam_thi)
def print_reject(request, pk):
    """Giám thị đánh dấu một yêu cầu là KHÔNG in được, và hoàn lại trang cho đội.

    Cần cái này vì hạn mức là đường một chiều: yêu cầu vừa vào hàng đợi đã trừ trang
    ngay, mà đội bấm nhầm thì không ai gỡ hộ được ngoài superuser. Trạng thái REJECTED
    vốn đã nằm ngoài phép tính hạn mức nên chuyển sang đó là hoàn trang, đồng thời vẫn
    giữ lại dòng ghi để biết đã có chuyện gì.
    """
    from django.http import HttpResponseRedirect
    from hcmus.models import PrintRequest

    pr = _pr_trong_tam(request, pk)
    if pr.status == PrintRequest.QUEUED:
        pr.status = PrintRequest.REJECTED
        pr.printed_by = request.user.profile
        pr.printed_at = timezone.now()
        ly_do = (request.POST.get('ly_do') or '').strip()
        pr.error = (ly_do or _('Giám thị huỷ, đã hoàn trang cho đội'))[:300]
        pr.save(update_fields=['status', 'printed_by', 'printed_at', 'error'])
        _tat_tin_bot_cua_ban_in(pr, request.user.profile)
    return HttpResponseRedirect(request.POST.get('next') or reverse('hcmus_print_queue'))


@require_POST
def print_queue_clear(request):
    """Superuser xoá sạch hàng đợi in (cả phần đã in, mọi điểm thi).

    PrintRequest vừa là hàng đợi vừa là nhật ký, nên đây là xoá luôn log đã in. Dùng
    để dọn giữa hai kỳ thi. Chỉ superuser; giám thị thường chỉ thao tác từng mục.
    """
    from django.utils.http import url_has_allowed_host_and_scheme
    from hcmus.models import PrintRequest

    if not (request.user.is_active and request.user.is_superuser):
        raise PermissionDenied()
    PrintRequest.objects.all().delete()
    ve = request.POST.get('next') or ''
    if not url_has_allowed_host_and_scheme(ve, allowed_hosts={request.get_host()},
                                           require_https=request.is_secure()):
        ve = reverse('hcmus_print_queue')
    return HttpResponseRedirect(ve)


# ---------------------------------------------------------------- tìm teammate

class TeammatePostForm(forms.ModelForm):
    """Form đăng/sửa mẩu tin tìm teammate.

    KHÔNG có field `status`: trạng thái đổi bằng nút riêng (teammate_status) để
    một cú bấm là xong, không phải mở form sửa rồi lưu lại.
    """
    class Meta:
        model = TeammatePost
        fields = ['display_name', 'cohort', 'strengths', 'achievements',
                  'contact', 'note', 'team_name']
        widgets = {
            'achievements': forms.Textarea(attrs={'rows': 3}),
            'note': forms.Textarea(attrs={'rows': 3}),
        }


def teammate_board(request):
    """Bảng tin tìm teammate: ai cũng đọc được, đăng nhập mới đăng được.

    Mỗi người một mẩu tin nên form vừa dùng để tạo vừa dùng để sửa (instance là
    mẩu tin sẵn có nếu đã đăng).
    """
    mine = None
    if request.user.is_authenticated:
        mine = TeammatePost.objects.filter(profile=request.user.profile).first()

    if request.method == 'POST':
        if not request.user.is_authenticated:
            raise PermissionDenied()
        form = TeammatePostForm(request.POST, instance=mine)
        if form.is_valid():
            post = form.save(commit=False)
            post.profile = request.user.profile
            post.save()
            return HttpResponseRedirect(reverse('hcmus_teammate') + '#cua-toi')
    else:
        initial = {}
        if mine is None and request.user.is_authenticated:
            profile = request.user.profile
            initial['display_name'] = (profile.username_display_override
                                       or request.user.first_name or request.user.username)
        form = TeammatePostForm(instance=mine, initial=initial)

    posts = TeammatePost.board()
    only_looking = request.GET.get('loc') == 'dang-tim'
    if only_looking:
        posts = posts.filter(status=TeammatePost.LOOKING)
    posts = list(posts)

    return render(request, 'hcmus/teammate.html', {
        'title': 'Tìm teammate',
        'posts': posts,
        'mine': mine,
        'form': form,
        'only_looking': only_looking,
        'looking_count': TeammatePost.objects.filter(status=TeammatePost.LOOKING).count(),
        'total_count': TeammatePost.objects.count(),
    })


@login_required
@require_POST
def teammate_status(request):
    """Người đăng tự bật/tắt "đã khớp" cho mẩu tin của mình."""
    post = get_object_or_404(TeammatePost, profile=request.user.profile)
    post.status = TeammatePost.LOOKING if post.is_matched else TeammatePost.MATCHED
    if not post.is_matched:
        # Quay lại tìm tiếp thì tên đội cũ không còn đúng nữa.
        post.team_name = ''
    post.save(update_fields=['status', 'team_name', 'modified'])
    return HttpResponseRedirect(reverse('hcmus_teammate') + '#cua-toi')


@login_required
@require_POST
def teammate_delete(request, pk):
    """Xoá mẩu tin. Chủ mẩu tin xoá của mình; staff dọn được mẩu tin rác."""
    post = get_object_or_404(TeammatePost, pk=pk)
    if post.profile_id != request.user.profile.id and not request.user.is_staff:
        raise PermissionDenied()
    post.delete()
    return HttpResponseRedirect(reverse('hcmus_teammate'))


# ------------------------------------------------- bảng xếp hạng công khai

def _public_rows(contest):
    """Dựng bảng xếp hạng để hiện công khai, từ đúng dữ liệu vnoj đã tính.

    Dùng lại build_payload của resolver nên số liệu khớp bảng chính thức. Nếu kỳ
    thi đang ĐÓNG BĂNG thì trang công khai cũng hiện bản đóng băng — công bố sớm
    hơn bảng trong site là hỏng luật ICPC.
    """
    payload = build_payload(contest)
    frozen = contest.is_frozen

    # Ô "giải đầu tiên" của mỗi bài: mốc giây nhỏ nhất trong các ô ĐANG HIỆN.
    # Lúc bảng còn đóng băng thì chỉ xét những ô đã công bố — nếu người giải sớm
    # nhất nằm trong giờ băng thì chưa được lộ ra qua màu.
    first_at = {}
    for team in payload['teams']:
        for idx, cell in enumerate(team['cells']):
            if frozen and cell['pending']:
                continue
            visible_solved = cell['frozen']['solved'] if frozen else cell['final']['solved']
            sec = cell['final']['seconds']
            if visible_solved and sec is not None:
                if idx not in first_at or sec < first_at[idx]:
                    first_at[idx] = sec

    rows = []
    for team in payload['teams']:
        totals = team['frozen'] if frozen else team['final']
        cells = []
        for idx, cell in enumerate(team['cells']):
            if frozen and cell['pending']:
                cells.append({'state': 'pending', 'top': '?',
                              'bottom': cell['final']['tries'] or ''})
            elif (frozen and cell['frozen']['solved']) or (not frozen and cell['final']['solved']):
                tries = cell['frozen']['tries'] if frozen else cell['final']['tries']
                sec = cell['final']['seconds']
                is_first = sec is not None and first_at.get(idx) == sec
                cells.append({'state': 'first' if is_first else 'ac',
                              'top': cell['final']['minutes'],
                              'bottom': f'{tries} lần' if tries else ''})
            else:
                tries = cell['frozen']['tries'] if frozen else cell['final']['tries']
                cells.append({'state': 'wa' if tries else 'none',
                              'top': f'{tries} lần' if tries else '', 'bottom': ''})
        rows.append({'name': team['name'], 'org': team.get('school') or team['org'],
                     'solved': totals['solved'], 'penalty': totals['penalty'], 'cells': cells})

    # Xếp hạng: nhiều bài hơn đứng trên, bằng bài thì ít phạt hơn đứng trên.
    rows.sort(key=lambda r: (-r['solved'], r['penalty'], r['name'].lower()))
    rank = 0
    for i, r in enumerate(rows):
        # Cùng số bài và cùng phạt thì cùng hạng (kiểu xếp hạng thi đấu).
        if i and (rows[i - 1]['solved'], rows[i - 1]['penalty']) == (r['solved'], r['penalty']):
            r['rank'] = rank
        else:
            rank = i + 1
            r['rank'] = rank
    return {'problems': payload['contest']['problems'], 'rows': rows, 'frozen': frozen}


def public_scoreboard(request, token):
    """Trang chỉ-đọc, KHÔNG cần đăng nhập, cho kỳ thi riêng tư (xem PublicScoreboard).

    Chỉ có tên đội + kết quả. Không có đề bài, bài nộp, mã nguồn — mở link này
    không mở kỳ thi.
    """
    board = get_object_or_404(PublicScoreboard.objects.select_related('contest'),
                              token=token, is_enabled=True)
    contest = board.contest

    # Cache ngắn: link công khai có thể bị F5 liên tục lúc đang thi, mà dựng bảng
    # phải quét toàn bộ lượt dự thi.
    cache_key = f'hcmus_public_scoreboard_{token}'
    data = cache.get(cache_key)
    if data is None:
        data = _public_rows(contest)
        cache.set(cache_key, data, 20)

    now = timezone.now()
    # Danh sách trường (từ tổ chức của mỗi đội) để lọc; rỗng nếu chưa đội nào gắn trường.
    schools = sorted({r['org'] for r in data['rows'] if r.get('org')}, key=str.lower)
    return render(request, 'hcmus/public-scoreboard.html', {
        'title': f'Bảng xếp hạng — {contest.name}',
        'contest': contest,
        'board': board,
        'problems': data['problems'],
        'rows': data['rows'],
        'frozen': data['frozen'],
        'schools': schools,
        'running': contest.start_time <= now < contest.end_time,
    })


# ------------------------------------------------- trang giới thiệu tĩnh

def landing_page(request, slug):
    """Trang HTML do biên tập viên soạn (xem model LandingPage).

    Đặt CUỐI danh sách URL của hcmus, mà hcmus lại được nối cuối urlpatterns gốc,
    nên chỉ bắt những đường dẫn không khớp trang nào khác — không che mất URL sẵn có.
    """
    page = get_object_or_404(LandingPage, slug=slug, is_visible=True)
    if page.login_required and not request.user.is_authenticated:
        return HttpResponseRedirect(f"{reverse('auth_login')}?next={page.get_absolute_url()}")
    if page.is_full_document:
        # File trọn vẹn tải lên: trả nguyên văn, không nhét vào khung site.
        return HttpResponse(page.html)
    return render(request, 'hcmus/landing.html', {'title': page.title, 'page': page})


# ---------------------------------------------------------------- nhập bảng xếp hạng ngoài

def _doc_bang_ngoai(noi_dung):
    """Đọc file bảng xếp hạng nhập vào. Trả về (meta, danh sách dòng, lỗi).

    Định dạng CSV, cho phép khối chú thích mở đầu bằng dấu thăng để file tự mô tả
    chính nó:

        # ten=ICPC - VNUHCM University of Science contest
        # diem_toi_da=12
        # don_vi_penalty=phut
        ten_doi,diem,penalty
        HCMUS-sadthu,7,834

    Khối chú thích là tuỳ chọn; thiếu thì người nhập tự điền trên form. Có nó thì đỡ
    phải nhớ số bài của một kỳ thi diễn ra ở máy khác.
    """
    import csv as _csv
    import io as _io

    meta, than = {}, []
    for dong in noi_dung.splitlines():
        if dong.startswith('#'):
            if '=' in dong:
                k, v = dong[1:].split('=', 1)
                meta[k.strip()] = v.strip()
            continue
        than.append(dong)
    if not than:
        return meta, [], ['File rỗng, không có dòng dữ liệu nào.']

    doc = _csv.DictReader(_io.StringIO('\n'.join(than)))
    truong = {(c or '').strip().lower() for c in (doc.fieldnames or [])}
    thieu = {'ten_doi', 'diem'} - truong
    if thieu:
        return meta, [], [f'Thiếu cột bắt buộc: {", ".join(sorted(thieu))}. '
                          f'Cột đang có: {", ".join(sorted(truong)) or "(không có)"}']

    ra, loi = [], []
    for i, d in enumerate(doc, 2):
        d = {(k or '').strip().lower(): (v or '').strip() for k, v in d.items()}
        ten = d.get('ten_doi', '')
        if not ten:
            continue
        try:
            diem = float(d.get('diem') or 0)
        except ValueError:
            loi.append(f'Dòng {i}: điểm "{d.get("diem")}" không phải số.')
            continue
        try:
            pen = int(float(d.get('penalty') or 0))
        except ValueError:
            loi.append(f'Dòng {i}: penalty "{d.get("penalty")}" không phải số.')
            continue
        ra.append({'ten_doi': ten, 'diem': diem, 'penalty': pen})
    return meta, ra, loi


def _chuan_hoa_ten(t):
    """Khoá so khớp tên đội: bỏ dấu, bỏ hoa thường, gộp khoảng trắng.

    Bỏ dấu là cần, không phải tiện: tên đội gõ tay ở hai máy khác nhau nên cùng một
    đội ra `LHP-ThePokédex` ở máy này và `LHP-ThePokedex` ở máy kia. Đã gặp thật.
    Chỉ chuẩn hoá tới đây thôi, không so khớp mờ: đoán sai một đội là cộng điểm của
    đội này cho đội khác, mà bảng vàng thì không ai soát lại từng dòng.
    """
    import unicodedata
    t = unicodedata.normalize('NFD', t or '')
    t = ''.join(c for c in t if unicodedata.category(c) != 'Mn')
    return ' '.join(t.split()).lower()


def _ghep_doi(ranking, dong, thu_cong=None):
    """Ghép tên đội trong file với các đội ĐANG CÓ trên bảng vàng.

    `thu_cong` là {profile_id: tên trong file} do người nhập chọn tay ở bước xem
    trước, cho những đội lệch tên quá mức chuẩn hoá tự lo được. Ghép tay được ưu
    tiên tuyệt đối: người nhìn hai cái tên rồi quyết thì chắc hơn mọi luật tự động.

    Đội trên bảng vàng mà file không có thì nằm trong `thieu` — phần tính điểm tự
    coi là vắng mặt, đúng như với contest nội bộ.
    """
    import difflib

    doi = list(ranking.teams.select_related('user'))
    bang, trung = {}, set()
    for p in doi:
        k = _chuan_hoa_ten(p.user.first_name or p.user.username)
        if k in bang:
            trung.add(k)
        bang[k] = p

    thu_cong = thu_cong or {}
    theo_ten = {}
    for d in dong:
        theo_ten.setdefault(_chuan_hoa_ten(d['ten_doi']), d)

    khop, khong_khop = [], []
    da_dung, da_lay = set(), set()

    for pid, ten in thu_cong.items():
        d = theo_ten.get(_chuan_hoa_ten(ten))
        p = next((x for x in doi if x.id == pid), None)
        if d is None or p is None or p.id in da_dung:
            continue
        da_dung.add(p.id)
        da_lay.add(_chuan_hoa_ten(d['ten_doi']))
        khop.append(dict(d, profile=p, ghep_tay=True))

    for d in dong:
        k = _chuan_hoa_ten(d['ten_doi'])
        if k in da_lay:
            continue
        p = bang.get(k)
        if p is None or k in trung:
            khong_khop.append(dict(d, ly_do='tên trùng nhau trên bảng vàng' if k in trung
                                   else 'không có đội này trên bảng vàng'))
            continue
        if p.id in da_dung:
            khong_khop.append(dict(d, ly_do='file có hai dòng cùng một đội'))
            continue
        da_dung.add(p.id)
        khop.append(dict(d, profile=p, ghep_tay=False))

    con_lai = [d['ten_doi'] for d in khong_khop]
    thieu = []
    for p in doi:
        if p.id in da_dung:
            continue
        ten = p.user.first_name or p.user.username
        thieu.append({'profile': p, 'ten': ten,
                      'goi_y': difflib.get_close_matches(ten, con_lai, n=3, cutoff=0.7)})
    return khop, khong_khop, thieu


def _co_quyen_sua_bang(user, ranking):
    return user.is_superuser or (user.has_perm('hcmus.change_ranking')
                                 and (ranking.creator_id is None
                                      or ranking.creator_id == user.profile.id))


@login_required
def ranking_import(request, slug):
    """Nhập một bảng xếp hạng từ máy khác vào bảng vàng, có bước xem trước.

    Xem trước là bắt buộc chứ không phải cho đẹp: ghép theo TÊN ĐỘI gõ tay ở hai máy
    khác nhau, nên luôn có đội lệch tên. Ghi thẳng rồi mới phát hiện thì bảng vàng đã
    sai mất một vòng, mà không ai soát lại từng dòng.
    """
    from django.contrib import messages
    from django.db import transaction
    from hcmus.models import Ranking, RankingContest, RankingDongNgoai

    ranking = get_object_or_404(Ranking, slug=slug)
    if not _co_quyen_sua_bang(request.user, ranking):
        raise PermissionDenied()

    ctx = {'title': _('Nhập bảng xếp hạng từ ngoài'), 'ranking': ranking}
    if request.method != 'POST':
        return render(request, 'hcmus/ranking-import.html', ctx)

    noi_dung = ''
    if request.FILES.get('file'):
        noi_dung = request.FILES['file'].read().decode('utf-8-sig', 'replace')
    else:
        noi_dung = request.POST.get('noi_dung') or ''
    meta, dong, loi = _doc_bang_ngoai(noi_dung)

    ten = (request.POST.get('ten') or meta.get('ten') or '').strip()
    try:
        trong_so = float(request.POST.get('trong_so') or meta.get('trong_so') or 1)
    except ValueError:
        trong_so = 1.0
        loi.append('Trọng số không phải số, tạm lấy 1.')
    try:
        diem_toi_da = float(request.POST.get('diem_toi_da') or meta.get('diem_toi_da') or 0)
    except ValueError:
        diem_toi_da = 0.0
        loi.append('Điểm tối đa không phải số, tạm lấy 0.')
    don_vi = (request.POST.get('don_vi') or meta.get('don_vi_penalty')
              or RankingContest.PHUT).strip()
    if don_vi not in (RankingContest.PHUT, RankingContest.GIAY):
        don_vi = RankingContest.PHUT

    # Ghép tay người nhập chọn ở lượt xem trước trước đó, gửi lại qua form.
    thu_cong = {}
    for k, v in request.POST.items():
        if k.startswith('ghep_') and v.strip():
            try:
                thu_cong[int(k[5:])] = v.strip()
            except ValueError:
                pass
    khop, khong_khop, thieu = (_ghep_doi(ranking, dong, thu_cong) if dong else ([], [], []))
    ctx.update(noi_dung=noi_dung, ten=ten, trong_so=trong_so, diem_toi_da=diem_toi_da,
               don_vi=don_vi, loi=loi, khop=khop, khong_khop=khong_khop, thieu=thieu,
               da_doc=True)

    if request.POST.get('that_su_nhap') != '1':
        return render(request, 'hcmus/ranking-import.html', ctx)

    if not ten:
        ctx['loi'] = loi + ['Phải đặt tên cho cột này.']
        return render(request, 'hcmus/ranking-import.html', ctx)
    if not khop:
        ctx['loi'] = loi + ['Không ghép được đội nào, chưa ghi gì cả.']
        return render(request, 'hcmus/ranking-import.html', ctx)

    with transaction.atomic():
        rc, moi = RankingContest.objects.get_or_create(
            ranking=ranking, contest=None, ten_ngoai=ten,
            defaults={'weight': trong_so, 'diem_toi_da_ngoai': diem_toi_da,
                      'don_vi_penalty': don_vi,
                      'order': (ranking.contests.count() + 1) * 10})
        if not moi:
            # Nhập lại cùng một tên là THAY, không phải cộng dồn: nhập lại thường là
            # vì file trước sai, mà cộng dồn thì điểm nhân đôi lặng lẽ.
            rc.weight = trong_so
            rc.diem_toi_da_ngoai = diem_toi_da
            rc.don_vi_penalty = don_vi
            rc.save(update_fields=['weight', 'diem_toi_da_ngoai', 'don_vi_penalty'])
            rc.dong_ngoai.all().delete()
        RankingDongNgoai.objects.bulk_create([
            RankingDongNgoai(rc=rc, ten_doi=d['ten_doi'], profile=d['profile'],
                             diem=d['diem'], penalty=d['penalty'])
            for d in khop], batch_size=200)

    messages.success(request, f'Đã nhập {len(khop)} đội vào cột "{ten}" (×{trong_so:g}). '
                              f'Bỏ qua {len(khong_khop)} dòng không khớp, '
                              f'{len(thieu)} đội trên bảng vàng không có trong file.')
    return HttpResponseRedirect(reverse('hcmus_ranking_detail', args=[ranking.slug]))
