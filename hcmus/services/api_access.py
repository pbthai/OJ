"""R1–R4: mọi đối tượng được lấy từ queryset đã giới hạn quyền hiện tại."""
from datetime import timedelta

from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone

from judge.models import Contest, ContestParticipation, Organization, Problem, Profile, Submission


def managed_classes(user):
    if user.is_superuser:
        return Organization.objects.all()
    return Organization.objects.filter(admins__user=user)


def eligible(user):
    return user.is_active and (user.is_staff or managed_classes(user).exists())


class Access:
    def __init__(self, key):
        self.key = key
        self.user = key.user
        self.classes = managed_classes(self.user)
        self.restricted = key.organizations.exists()
        if self.restricted:
            self.classes = self.classes.filter(pk__in=key.organizations.values('pk'))

    def students(self, classes=None):
        return Profile.objects.filter(organizations__in=self.classes if classes is None else classes).distinct()

    def class_(self, slug):
        return get_object_or_404(self.classes, slug=slug)

    def student(self, organization, username):
        return get_object_or_404(self.students([organization]), user__username=username)

    def editable_contests(self):
        # Exact queryset equivalent of Contest.is_editable_by, including edit_own_contest.
        if self.user.has_perm('judge.edit_all_contest'):
            return Contest.objects.all()
        if not self.user.has_perm('judge.edit_own_contest'):
            return Contest.objects.none()
        return Contest.objects.filter(Q(authors=self.user.profile) | Q(curators=self.user.profile)).distinct()

    def contests(self, classes=None):
        if classes is not None:
            return Contest.objects.filter(organization__in=classes)
        condition = Q(organization__in=self.classes)
        if not self.restricted:
            condition |= Q(pk__in=self.editable_contests().values('pk'))
        return Contest.objects.filter(condition).distinct()

    def contest(self, key):
        return get_object_or_404(self.contests(), key=key)

    def submissions(self, classes=None):
        contests = self.contests(classes)
        # Both references must agree with the scope. Null contest_object on old data is
        # allowed only when the canonical ContestSubmission relation belongs to scope.
        in_contest = Q(contest__participation__contest__in=contests) & (
            Q(contest_object__isnull=True) | Q(contest_object__in=contests))
        in_contest |= Q(contest__isnull=True, contest_object__in=contests)
        practice = Q(contest__isnull=True, contest_object__isnull=True, user__in=self.students(classes))
        return Submission.objects.filter(in_contest | practice).distinct()

    def submission(self, id):
        return get_object_or_404(self.submissions(), pk=id)

    def problems(self):
        return Problem.get_visible_problems(self.user).distinct()

    def problem(self, code):
        # get_visible_problems includes contest staff in this fork. Keep the same
        # visibility gate as the web, including its hidden-statement protection.
        problem = get_object_or_404(self.problems(), code=code)
        if not problem.is_accessible_by(self.user):
            from django.http import Http404
            raise Http404
        return problem


def has_exam(now=None):
    """Cùng tiêu chí dang_co_ky_thi.py; không lộ tên kỳ thi ngoài phạm vi."""
    now = now or timezone.now()
    for contest in Contest.objects.filter(start_time__lte=now + timedelta(minutes=30), end_time__gte=now):
        if contest.end_time - contest.start_time <= timedelta(days=1):
            return True
        if contest.time_limit and contest.start_time <= now and ContestParticipation.objects.filter(
                contest=contest, virtual=ContestParticipation.LIVE,
                real_start__gt=now - contest.time_limit, real_start__lte=now).exists():
            return True
    return False
