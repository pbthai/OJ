"""Dữ liệu đọc và sổ điểm, không phụ thuộc HTTP hay định dạng tệp."""
from collections import Counter, defaultdict
from datetime import timedelta
from statistics import median
from zoneinfo import ZoneInfo

from django.db.models import Sum
from django.utils import timezone

from judge.models import ContestParticipation, Profile

LOCAL_TZ = ZoneInfo('Asia/Ho_Chi_Minh')


def timestamp(value):
    return value.astimezone(LOCAL_TZ).isoformat() if value else None


def person(profile):
    return {'username': profile.user.username, 'full_name': profile.user.get_full_name(), 'email': profile.user.email}


def contest_info(contest):
    return {'key': contest.key, 'name': contest.name,
            'class': contest.organization.slug if contest.organization else None,
            'start_time': timestamp(contest.start_time), 'end_time': timestamp(contest.end_time),
            'max_score': contest.contest_problems.aggregate(total=Sum('points'))['total'] or 0}


def live_results(contests):
    return ContestParticipation.objects.filter(contest__in=contests, virtual=ContestParticipation.LIVE)


def score(participation, dq='mark', absent='blank'):
    if participation is None:
        return 0 if absent in ('zero', '0') else None
    if participation.is_disqualified:
        return {'mark': 'DQ', 'blank': None, 'zero': 0}[dq]
    return participation.score


def gradebook(access, organizations, contests, *, include_nonmembers=False, dq='mark', absent='blank'):
    students = access.students(organizations)
    administrators = Profile.objects.filter(admin_of__in=organizations).values('pk')
    participations = live_results(contests).select_related('user__user')
    if include_nonmembers:
        from django.db.models import Q
        students = Profile.objects.filter(Q(pk__in=students.values('pk')) |
                                          Q(pk__in=participations.values('user_id'))).distinct()
    students = students.exclude(pk__in=administrators).select_related('user').prefetch_related('organizations')
    by_student = defaultdict(dict)
    for participation in participations.order_by('pk'):
        # The schema permits duplicate LIVE rows; latest row wins deterministically.
        by_student[participation.user_id][participation.contest_id] = participation
    organization_ids = {organization.pk for organization in organizations}
    rows = []
    for student in students.order_by('user__username', 'pk'):
        row = person(student)
        row['class'] = ','.join(sorted(org.slug for org in student.organizations.all() if org.pk in organization_ids))
        row['scores'] = {contest.key: score(by_student[student.pk].get(contest.pk), dq, absent) for contest in contests}
        rows.append(row)
    return {'as_of': timestamp(timezone.now()),
            'contests': [contest_info(contest) for contest in contests], 'items': rows}


def submission_info(submission):
    return {'id': submission.pk, 'username': submission.user.user.username, 'problem': submission.problem.code,
            'contest': submission.contest_object.key if submission.contest_object else (
                submission.contest.participation.contest.key if hasattr(submission, 'contest') else None),
            'date': timestamp(submission.date), 'result': submission.result, 'status': submission.status,
            'points': submission.points, 'time': submission.time, 'memory': submission.memory,
            'language': submission.language.key}


def progress(access, organization, student):
    contests = list(access.contests([organization]).select_related('organization').order_by('start_time', 'pk'))
    participations = list(live_results(contests).select_related('user__user').order_by('pk'))
    mine = {part.contest_id: part for part in participations if part.user_id == student.pk}
    classmates = set(access.students([organization]).exclude(admin_of=organization).values_list('pk', flat=True))
    totals = {pk: 0 for pk in classmates}
    per_contest = defaultdict(dict)
    for part in participations:
        per_contest[part.contest_id][part.user_id] = part
    for parts in per_contest.values():
        for pk, part in parts.items():
            if pk in totals and not part.is_disqualified:
                totals[pk] += part.score
    submissions = list(access.submissions([organization]).filter(user=student)
                       .select_related('problem').order_by('date', 'pk'))
    solved = set()
    latest = {}
    weekly = Counter()
    for submission in submissions:
        latest[submission.problem.code] = submission.result
        if submission.result == 'AC':
            solved.add(submission.problem.code)
        date = submission.date.astimezone(LOCAL_TZ).date()
        weekly[(date - timedelta(days=date.weekday())).isoformat()] += 1
    contest_rows = []
    for contest in contests:
        part = mine.get(contest.pk)
        rank = None
        if part and not part.is_disqualified:
            rank = 1 + sum(not other.is_disqualified and
                           (-other.score, other.cumtime, other.tiebreaker) <
                           (-part.score, part.cumtime, part.tiebreaker)
                           for other in per_contest[contest.pk].values())
        contest_rows.append({**contest_info(contest), 'participated': part is not None,
                             'score': score(part), 'rank': rank,
                             'is_disqualified': bool(part and part.is_disqualified)})
    total = sum(part.score for part in mine.values() if not part.is_disqualified)
    middle = median(totals.values()) if totals else None
    return {**person(student), 'contests': contest_rows, 'solved': sorted(solved),
            'attempted_not_ac': [{'code': code, 'last_result': latest[code]}
                                 for code in sorted(latest) if code not in solved],
            'submissions_by_week': [{'week': week, 'count': count} for week, count in sorted(weekly.items())],
            'last_activity': timestamp(submissions[-1].date) if submissions else None,
            'total_score': total, 'class_median_score': middle,
            'difference_from_median': total - middle if middle is not None else None}
