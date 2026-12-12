"""R1–R4: mọi đối tượng được lấy từ queryset đã giới hạn quyền hiện tại."""
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q, Sum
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
        self.restricted = key.class_limited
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
        condition = Q(organization__in=self.classes)
        memberships = Profile.organizations.through.objects.filter(organization__in=self.classes)
        if classes is not None:
            condition &= Q(organization__in=classes)
            memberships = memberships.filter(organization__in=classes)
        # Exclude administrators of each membership's own class, not of the
        # whole union: an admin of A can still be a student of B.
        administrators = Organization.admins.through.objects.filter(
            organization_id=OuterRef('organization_id'), profile_id=OuterRef('profile_id'))
        students = memberships.exclude(Exists(administrators)).order_by().values('profile_id')
        private_contests = Contest.private_contestants.through.objects.filter(
            profile_id__in=students).order_by().values('contest_id')
        live_contests = ContestParticipation.objects.filter(
            user_id__in=students, virtual=ContestParticipation.LIVE).order_by().values('contest_id')
        # Keep membership matching in SQL; UNION avoids multiplying problem
        # points when several students or LIVE rows link the same contest.
        condition |= (Q(pk__in=self.editable_contests().values('pk')) &
                      Q(pk__in=private_contests.union(live_contests)))
        condition &= Q(pk__in=Contest.get_visible_contests(self.user).values('pk'))
        if classes is None and not self.restricted:
            condition |= Q(pk__in=self.editable_contests().values('pk'))
        return (Contest.objects.filter(condition).distinct()
                .annotate(total_points=Sum('contest_problems__points')))

    def result_contests(self, classes=None):
        # Reuse the web predicate rather than duplicating its timing, explicit
        # scoreboard grants and after-participation rules in another SQL policy.
        queryset = self.contests(classes)
        visible_ids = [contest.pk for contest in queryset if contest.can_see_full_scoreboard(self.user)]
        return queryset.filter(pk__in=visible_ids)

    def submission_list_contests(self, classes=None):
        # Web hides other people's submissions while the scoreboard is hidden or the
        # contest is frozen (Contest.can_see_full_submission_list); the API follows it.
        queryset = self.contests(classes)
        visible_ids = [contest.pk for contest in queryset if contest.can_see_full_submission_list(self.user)]
        return queryset.filter(pk__in=visible_ids)

    def contest(self, key):
        return get_object_or_404(self.contests(), key=key)

    def submissions(self, classes=None, *, results_only=False):
        contests = self.result_contests(classes) if results_only else self.submission_list_contests(classes)
        # Both references must agree with the scope. Null contest_object on old data is
        # allowed only when the canonical ContestSubmission relation belongs to scope.
        in_contest = Q(contest__participation__contest__in=contests) & (
            Q(contest_object__isnull=True) | Q(contest_object__in=contests))
        in_contest |= Q(contest__isnull=True, contest_object__in=contests)
        practice = Q(contest__isnull=True, contest_object__isnull=True, user__in=self.students(classes),
                     problem__in=self.problems())
        return Submission.objects.filter(in_contest | practice).distinct()

    def submission(self, id):
        return get_object_or_404(self.submissions(), pk=id)

    def problems(self):
        queryset = Problem.get_visible_problems(self.user)
        # is_accessible_by denies every problem while the user's current contest
        # has not started. Its other visibility branches match get_visible_problems.
        current = self.user.profile.current_contest
        if current is not None and not current.contest.can_join:
            return queryset.none()
        if self.restricted:
            queryset = queryset.filter(
                Q(is_public=True, is_organization_private=False) |
                Q(is_organization_private=True, organization__in=self.classes) |
                Q(contests__contest__in=self.contests(self.classes)))
        return queryset.distinct()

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
