"""Endpoint chỉ đọc; kiểm toàn bộ đối tượng trước khi kiểm scope."""
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

from django.contrib.sites.shortcuts import get_current_site
from django.db.models import Count, F, Max, Q, Sum, Window
from django.db.models.functions import Rank
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import get_language

from hcmus.api.core import APIError, json_response, page, page_items, require_scope
from hcmus.api.exports import table_response
from hcmus.api.models import ApiLog
from hcmus.api.registry import openapi_document
from hcmus.services.api_access import has_exam
from hcmus.services.api_data import (contest_info, gradebook, live_results, person, progress, score,
                                     submission_info, timestamp)
from judge.middleware import MiscConfigDict
from judge.models import ContestProblem, Judge, ProblemTestCase, Submission
from judge.models.problem import ProblemTestcaseResultAccess

# Synchronous phase 1 has no jobs endpoint. Bound work before constructing tables.
LARGE_EXPORT_CELLS = 10000
MAX_EXPORT_CELLS = 200000


def resolve_objects(request, path):
    access, params = request.api_access, request.api_params
    objects = {}
    if 'slug' in path:
        objects['class'] = access.class_(path['slug'])
    if 'username' in path:
        objects['student'] = access.student(objects['class'], path['username'])
    if 'key' in path:
        objects['contest'] = access.contest(path['key'])
        if request.api_endpoint.name == 'results' and not objects['contest'].can_see_full_scoreboard(request.user):
            raise Http404
    if 'code' in path:
        objects['problem'] = access.problem(path['code'])
    if 'id' in path:
        objects['submission'] = access.submission(path['id'])
        if request.api_endpoint.name == 'source':
            from judge.views.submission import hcmus_khoa_xem_source
            request.misc_config = MiscConfigDict(language=get_language(), domain=get_current_site(request).domain)
            if hcmus_khoa_xem_source(request) or not objects['submission'].can_see_detail(request.user):
                raise Http404
    for field in ('class', 'used_in_class'):
        if field in params:
            organization = access.class_(params[field])
            if 'class' in objects and objects['class'].pk != organization.pk:
                raise Http404
            objects['filter_class'] = organization
    if 'contest' in params:
        queryset = access.contests([objects['class']]) if 'class' in objects else access.contests()
        if 'filter_class' in objects:
            queryset = queryset.filter(organization=objects['filter_class'])
        objects['filter_contest'] = get_object_or_404(queryset, key=params['contest'])
    if 'problem' in params:
        objects['filter_problem'] = access.problem(params['problem'])
    if 'user' in params:
        classes = [objects['class']] if 'class' in objects else (
            [objects['filter_class']] if 'filter_class' in objects else None)
        objects['filter_user'] = get_object_or_404(access.students(classes), user__username=params['user'])
        if 'student' in objects and objects['student'].pk != objects['filter_user'].pk:
            raise Http404
    if request.api_endpoint.name == 'gradebook':
        organizations = {objects['class'].pk: objects['class']}
        for slug in params.get('also', '').split(','):
            if slug:
                organization = access.class_(slug)
                organizations[organization.pk] = organization
        objects['organizations'] = list(organizations.values())
        if 'contests' in params:
            keys = set(params['contests'].split(','))
            contests = list(access.contests().filter(key__in=keys).select_related('organization')
                            .order_by('start_time', 'pk'))
            if len(contests) != len(keys):
                raise Http404
        else:
            contests = list(access.contests(objects['organizations']).select_related('organization')
                            .order_by('start_time', 'pk'))
        omitted = [contest.key for contest in contests if not contest.can_see_full_scoreboard(request.user)]
        if 'contests' in params and omitted:
            raise Http404
        objects['omitted_contests'] = omitted
        objects['contests'] = [contest for contest in contests if contest.key not in omitted]
    return objects


def export_guard(request, cells):
    if cells > LARGE_EXPORT_CELLS and has_exam():
        request.api_retry_after = 60
        raise APIError(503, 'EXAM_RUNNING', 'Đang có ca thi. Hãy xuất bảng nhỏ hơn hoặc thử lại sau.')
    if cells > MAX_EXPORT_CELLS:
        raise APIError(422, 'EXPORT_TOO_LARGE', 'Bảng vượt 200.000 ô. Hãy chia nhỏ lớp hoặc chọn ít contest hơn.')


def class_info(organization, detail=False):
    row = {'slug': organization.slug, 'name': organization.name, 'member_count': organization.members.count(),
           'contest_count': organization.contest_set.count()}
    if detail:
        row['description'] = organization.about
        row['admins'] = [person(profile) for profile in
                         organization.admins.select_related('user').order_by('user__username')]
    return row


def problem_info(problem, detail=False, user=None):
    row = {'code': problem.code, 'name': problem.name, 'points': problem.points, 'group': problem.group.name,
           'types': [type_.name for type_ in problem.types.all()], 'is_public': problem.is_public}
    if detail:
        row.update({'time_limit': problem.time_limit, 'memory_limit': problem.memory_limit,
                    'test_count': ProblemTestCase.objects.filter(dataset=problem).filter(type='C').count(),
                    'description': None if problem.statement_hidden_for(user) else problem.description,
                    'statement_hidden': problem.statement_hidden_for(user)})
    return row


def submission_list(request, objects):
    organization = objects.get('class') or objects.get('filter_class')
    queryset = request.api_access.submissions([organization] if organization else None)
    for source, target in (('student', 'user'), ('filter_user', 'user'), ('filter_problem', 'problem')):
        if source in objects:
            queryset = queryset.filter(**{target: objects[source]})
    if 'filter_contest' in objects:
        contest = objects['filter_contest']
        queryset = queryset.filter(Q(contest_object=contest) | Q(contest__participation__contest=contest))
    for parameter, lookup in (('result', 'result'), ('since', 'date__gte'), ('until', 'date__lte')):
        if parameter in request.api_params:
            queryset = queryset.filter(**{lookup: request.api_params[parameter]})
    return queryset.select_related('user__user', 'problem', 'language', 'contest_object',
                                   'contest__participation__contest').order_by('-pk')


def results_queryset(contest):
    # SQL computes global ranks before LIMIT/OFFSET, including ties across pages.
    order = [F('is_disqualified').asc(), F('score').desc(), F('cumtime').asc(), F('tiebreaker').asc()]
    return (live_results([contest]).select_related('user__user')
            .annotate(api_rank=Window(expression=Rank(), order_by=order))
            .order_by('is_disqualified', '-score', 'cumtime', 'tiebreaker', 'pk'))


def result_row(contest, participation, problems):
    return {**person(participation.user), 'rank': None if participation.is_disqualified else participation.api_rank,
            'score': score(participation), 'is_disqualified': participation.is_disqualified,
            'cumtime': participation.cumtime, 'problems': {
                cp.problem.code: (contest.format.get_format_data_for_api(
                    (participation.format_data or {}).get(str(cp.pk)), cp.points, frozen=False) or {}).get('points')
                for cp in problems}}


def matrix(request, organization):
    access = request.api_access
    columns_query = (ContestProblem.objects.filter(contest__in=access.result_contests([organization]))
                     .select_related('contest', 'problem').order_by('contest__start_time', 'contest_id', 'order', 'pk'))
    students_query = (access.students([organization]).exclude(admin_of=organization)
                      .select_related('user').order_by('user__username', 'pk'))
    students, next_cursor = page_items(request, students_query)
    export_guard(request, max(1, len(students)) * columns_query.count())
    columns = list(columns_query)
    submissions = defaultdict(list)
    queryset = (access.submissions([organization], results_only=True)
                .filter(user_id__in=[student.pk for student in students],
                        problem_id__in={column.problem_id for column in columns})
                .select_related('contest__participation'))
    for submission in queryset:
        contest_id = submission.contest_object_id
        if contest_id is None and hasattr(submission, 'contest'):
            contest_id = submission.contest.participation.contest_id
        submissions[submission.user_id, submission.problem_id, contest_id].append(submission)
    rows = []
    for student in students:
        states = []
        for column in columns:
            attempts = (submissions[student.pk, column.problem_id, column.contest_id] +
                        submissions[student.pk, column.problem_id, None])
            on_time = [s for s in attempts if column.contest.start_time <= s.date <= column.contest.end_time]
            late = any(s.date > column.contest.end_time for s in attempts)
            state = 'ac' if any(s.result == 'AC' for s in on_time) else (
                'late' if late else ('in_progress' if on_time else 'not_submitted'))
            states.append({'contest': column.contest.key, 'problem': column.problem.code, 'state': state})
        rows.append({**person(student), 'problems': states})
    return json_response({'items': rows, 'next_cursor': next_cursor,
                          'columns': [{'contest': c.contest.key, 'problem': c.problem.code} for c in columns]})


def handle(request, **path):
    endpoint, access, params = request.api_endpoint, request.api_access, request.api_params
    objects = resolve_objects(request, path)
    request.api_object_id = next(iter(path.values()), '')
    # All path and query references (including also/contests) were scoped above.
    require_scope(request, endpoint.scope)
    format_ = params.get('format', 'json')
    exporting = format_ in ('csv', 'xlsx')
    if exporting:
        require_scope(request, 'export')
        request.api_audit = {'format': format_}
    name = endpoint.name
    if name == 'openapi':
        return json_response(openapi_document())
    if name == 'guide':
        return HttpResponse(Path(__file__).with_name('guide.md').read_text(encoding='utf-8'),
                            content_type='text/markdown; charset=utf-8')
    if name == 'me':
        return json_response({**person(request.profile), 'scopes': request.api_key.scopes,
                              'expires_at': timestamp(request.api_key.expires_at),
                              'class_limits': list(request.api_key.organizations.values_list('slug', flat=True)),
                              'class_limited': request.api_key.class_limited,
                              'classes': list(access.classes.order_by('slug').values_list('slug', flat=True)),
                              'rate_limit': request.api_rate, 'has_exam': has_exam()})
    if name == 'status':
        return json_response({'queue': Submission.objects.filter(status__in=('QU', 'P', 'G')).count(),
                              'online_judges': Judge.objects.filter(online=True, is_blocked=False).count(),
                              'has_exam': has_exam()})
    if name == 'logs':
        def serialize_log(log):
            return {'id': log.pk, 'key_prefix': log.key.prefix if log.key else None,
                    'created_at': timestamp(log.created_at), 'ip': log.ip, 'method': log.method,
                    'path': log.path, 'status': log.status, 'object_type': log.object_type,
                    'object_id': log.object_id, 'summary': log.summary, 'request_id': log.request_id}
        return page(request, ApiLog.objects.filter(user=request.user).select_related('key').order_by('-pk'),
                    serializer=serialize_log)
    if name == 'classes':
        return page(request, access.classes.order_by('slug'), serializer=class_info)
    if name == 'class_detail':
        return json_response(class_info(objects['class'], detail=True))
    if name == 'members':
        members = access.students([objects['class']]).select_related('user').order_by('user__username')
        if exporting:
            export_guard(request, members.count() * 4)
        # vnoj's membership M2M has no joined timestamp. Do not invent one.

        def serialize_member(member):
            return {**person(member), 'joined_at': None}
        if not exporting:
            return page(request, members, serializer=serialize_member)
        rows = [serialize_member(member) for member in members]
        if exporting:
            header = ['username', 'full_name', 'email', 'joined_at']
            return table_response(format_, objects['class'].slug + '-thanh-vien', header,
                                  [[row[field] for field in header] for row in rows])
        return page(request, rows)
    if name == 'student':
        return json_response(progress(access, objects['class'], objects['student']))
    if name in ('submissions', 'student_submissions'):
        return page(request, submission_list(request, objects), serializer=submission_info)
    if name == 'matrix':
        return matrix(request, objects['class'])
    if name == 'attention':
        organization = objects['class']
        now, rows = timezone.now(), []
        students = access.students([organization]).exclude(admin_of=organization).select_related('user')
        contests = access.result_contests([organization])
        ended_count = contests.filter(end_time__lt=now).count()
        last_activity = dict(access.submissions([organization], results_only=True).filter(user__in=students)
                             .values('user_id').annotate(latest=Max('date')).values_list('user_id', 'latest'))
        # Deduplicate historical LIVE rows consistently with the gradebook.
        latest_parts = live_results(contests).filter(user__in=students).order_by().values('user_id', 'contest_id')
        latest_parts = latest_parts.annotate(last_id=Max('id')).values('last_id')
        totals = {row['user_id']: row for row in live_results(contests).filter(pk__in=latest_parts)
                  .values('user_id').annotate(
                      total=Sum('score', filter=Q(is_disqualified=False)),
                      attended=Count('contest_id', filter=Q(contest__end_time__lt=now), distinct=True))}
        for student in students:
            latest = last_activity.get(student.pk)
            total = totals.get(student.pk, {}).get('total') or 0
            missed = ended_count - totals.get(student.pk, {}).get('attended', 0)
            reasons = []
            if latest is None or latest <= now - timedelta(days=params['inactive_days']):
                reasons.append('inactive')
            if missed >= params['missed_contests']:
                reasons.append('missed_contests')
            if total < params['score_below']:
                reasons.append('score_below')
            if reasons:
                rows.append({**person(student), 'reasons': reasons, 'missed_contests': missed,
                             'total_score': total, 'last_activity': timestamp(latest)})
        return page(request, sorted(rows, key=lambda row: row['username']))
    if name == 'problems':
        queryset = access.problems()
        if 'q' in params:
            queryset = queryset.filter(Q(name__icontains=params['q']) | Q(code__icontains=params['q']))
        for parameter, lookup in (('group', 'group__name'), ('type', 'types__name'),
                                  ('points_min', 'points__gte'), ('points_max', 'points__lte')):
            if parameter in params:
                queryset = queryset.filter(**{lookup: params[parameter]})
        if 'filter_class' in objects:
            queryset = queryset.filter(contests__contest__organization=objects['filter_class'])
        return page(request, queryset.select_related('group').prefetch_related('types').distinct().order_by('code'),
                    serializer=problem_info)
    if name == 'problem':
        return json_response(problem_info(objects['problem'], detail=True, user=request.user))
    if name == 'problem_stats':
        organization = objects.get('filter_class')
        submissions = list(access.submissions([organization] if organization else None)
                           .filter(problem=objects['problem']).select_related('language').order_by('date', 'pk'))
        counts, attempts, first_ac = Counter(), Counter(), {}
        languages = Counter()
        for submission in submissions:
            counts[submission.result or submission.status] += 1
            languages[submission.language.key] += 1
            if submission.user_id not in first_ac:
                attempts[submission.user_id] += 1
                if submission.result == 'AC':
                    first_ac[submission.user_id] = attempts[submission.user_id] - 1
        return json_response({'submissions': len(submissions), 'ac_count': counts['AC'],
                              'ac_rate': counts['AC'] / len(submissions) if submissions else 0,
                              'attempts_before_ac': dict(Counter(first_ac.values())),
                              'results': dict(counts), 'languages': dict(languages)})
    if name == 'contests':
        queryset = access.contests()
        if 'filter_class' in objects:
            queryset = queryset.filter(organization=objects['filter_class'])
        if params.get('mine'):
            queryset = queryset.filter(pk__in=access.editable_contests().values('pk'))
        now = timezone.now()
        if params.get('status') == 'upcoming':
            queryset = queryset.filter(start_time__gt=now)
        elif params.get('status') == 'running':
            queryset = queryset.filter(start_time__lte=now, end_time__gte=now)
        elif params.get('status') == 'ended':
            queryset = queryset.filter(end_time__lt=now)
        return page(request, queryset.select_related('organization').order_by('start_time', 'pk'),
                    serializer=contest_info)
    if name == 'contest':
        contest = objects['contest']
        data = contest_info(contest)
        data.update({'format': contest.format_name, 'is_visible': contest.is_visible,
                     'is_private': contest.is_private, 'is_organization_private': contest.is_organization_private,
                     'hide_problem_statements': contest.hide_problem_statements,
                     'scoreboard_visibility': contest.scoreboard_visibility,
                     'time_limit_seconds': contest.time_limit.total_seconds() if contest.time_limit else None,
                     'problems': [{'code': cp.problem.code, 'name': cp.problem.name, 'points': cp.points,
                                   'partial': cp.partial, 'order': cp.order}
                                  for cp in contest.contest_problems.select_related('problem')
                                  .order_by('order', 'pk')]})
        return json_response(data)
    if name == 'results':
        contest = objects['contest']
        problems_query = contest.contest_problems.select_related('problem').order_by('order', 'pk')
        queryset = results_queryset(contest)
        if exporting:
            export_guard(request, queryset.count() * (5 + problems_query.count()))
            participations, next_cursor = queryset, None
        else:
            participations, next_cursor = page_items(request, queryset)
            export_guard(request, max(1, len(participations)) * (5 + problems_query.count()))
        problems = list(problems_query)
        rows = [result_row(contest, participation, problems) for participation in participations]
        if exporting:
            header = ['username', 'full_name', 'email', 'rank', 'score'] + [cp.problem.code for cp in problems]
            second = ['', '', '', '', f'{contest.name} ({sum(cp.points for cp in problems)})'] + [
                f'{cp.problem.name} ({cp.points})' for cp in problems]
            return table_response(format_, contest.key + '-ket-qua', header,
                                  [[row[field] for field in header[:5]] +
                                   [row['problems'].get(cp.problem.code) for cp in problems] for row in rows], second)
        return json_response({'items': rows, 'next_cursor': next_cursor, 'contest': contest_info(contest)})
    if name == 'submission':
        submission = objects['submission']
        data = submission_info(submission)
        if (submission.can_see_detail(request.user) and
                (request.user.is_superuser or
                 submission.problem.testcase_result_visibility_mode == ProblemTestcaseResultAccess.ALL_TEST_CASE)):
            data['tests'] = list(submission.test_cases.order_by('case').values(
                'case', 'status', 'time', 'memory', 'points', 'total', 'batch'))
        return json_response(data)
    if name == 'source':
        request.api_audit = {'action': 'read_source'}
        submission = objects['submission']
        return json_response({'id': submission.pk, 'language': submission.language.key,
                              'source': submission.source.source if hasattr(submission, 'source') else None})
    if name == 'gradebook':
        organizations, contests = objects['organizations'], objects['contests']
        row_count = access.students(organizations).count()
        if params['include_nonmembers']:
            row_count += live_results(contests).count()
        export_guard(request, row_count * (4 + len(contests)))
        data = gradebook(access, organizations, contests, include_nonmembers=params['include_nonmembers'],
                         dq=params['dq'], absent=params['absent'])
        if exporting:
            header = ['username', 'full_name', 'email', 'class'] + [contest.key for contest in contests]
            second = ['', '', '', ''] + [f'{contest["name"]} ({contest["max_score"]})' for contest in data['contests']]
            return table_response(format_, objects['class'].slug + '-so-diem', header,
                                  [[row[field] for field in header[:4]] + list(row['scores'].values())
                                   for row in data['items']], second)
        return page(request, data['items'], {'as_of': data['as_of'], 'contests': data['contests'],
                                             'omitted_contests': objects['omitted_contests']})
    raise Http404
