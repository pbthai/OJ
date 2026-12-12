"""Hồi quy cho chín phát hiện trên commit 5f9386be9."""
import re
from pathlib import Path
from unittest.mock import patch

import pyotp
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.db.models.signals import post_init
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from hcmus.api import endpoints
from hcmus.api.models import ApiKey
from hcmus.apps import HCMUSConfig
from hcmus.tests import test_api
from judge.models import (Contest, ContestParticipation, ContestProblem, MiscConfig, Problem, Submission,
                          SubmissionTestCase)
from judge.models.problem import ProblemTestcaseResultAccess, SubmissionSourceAccess


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
                   PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class APIReviewTests(TestCase):
    make_submission = classmethod(test_api.APITests.make_submission.__func__)
    get = test_api.APITests.get
    assert_problem = test_api.APITests.assert_problem
    web_login = test_api.APITests.web_login
    setUp = test_api.APITests.setUp

    @classmethod
    def setUpTestData(cls):
        test_api.APITests.setUpTestData.__func__(cls)
        # Baseline fixtures were deliberately private. These tests distinguish
        # visible contests from hidden ones without granting global permissions.
        Contest.objects.update(is_visible=True, scoreboard_visibility=Contest.SCOREBOARD_VISIBLE)
        cls.contest_a.refresh_from_db()
        cls.contest_b.refresh_from_db()
        cls.late_contest.refresh_from_db()

    def limited_key(self):
        response = self.web_login().post('/ket-noi-api/', {
            'action': 'create', 'name': 'Limited review', 'scopes': ['read', 'read:source', 'export'],
            'organizations': [self.org_a.pk], 'days': 30, 'totp': pyotp.TOTP(self.totp_secret).now(),
        })
        self.assertEqual(response.status_code, 200)
        token = re.search(rb'ojk_[a-z0-9]{8}\.[A-Za-z0-9_-]{43}', response.content)[0].decode()
        return ApiKey.objects.get(name='Limited review'), token

    def test_01_deleted_class_does_not_unlimit_key(self):
        self.org_b.admins.add(self.teacher_a_profile)
        self.teacher_a.user_permissions.add(Permission.objects.get(codename='edit_all_contest'))
        key, token = self.limited_key()
        self.org_a.delete()
        key.refresh_from_db()
        self.assertEqual(self.get('/classes', token=token).json()['items'], [])
        self.assert_problem(self.get('/contests/contest-b', token=token), 404)
        self.assert_problem(self.get(f'/submissions/{self.sub_b.pk}', token=token), 404)
        self.assertEqual(self.get('/contests', token=token).json()['items'], [])
        self.assertTrue(key.class_limited)

    def test_02_contest_access_intersects_web_visibility(self):
        Contest.objects.filter(pk=self.contest_a.pk).update(is_visible=False)
        self.contest_a.refresh_from_db()
        self.assertFalse(self.contest_a.is_accessible_by(self.teacher_a))
        self.assert_problem(self.get('/contests/contest-a'), 404)
        self.assert_problem(self.get('/contests/contest-a/results'), 404)
        self.assert_problem(self.get('/submissions?contest=contest-a'), 404)
        self.assert_problem(self.get(f'/submissions/{self.sub_a.pk}'), 404)
        self.assertEqual([row['key'] for row in self.get('/contests').json()['items']], ['later'])
        for endpoint in ('gradebook', 'matrix', 'students/both', 'attention'):
            data = self.get('/classes/class-a/' + endpoint).json()
            self.assertNotIn('contest-a', str(data))
        Contest.objects.filter(pk=self.contest_a.pk).update(is_visible=True, is_private=True)
        self.assert_problem(self.get('/contests/contest-a'), 404)
        self.contest_a.private_contestants.add(self.teacher_a_profile)
        self.assertEqual(self.get('/contests/contest-a').status_code, 200)

    def test_02_scoreboard_permission_applies_to_all_score_surfaces(self):
        Contest.objects.filter(pk=self.contest_a.pk).update(scoreboard_visibility=Contest.SCOREBOARD_HIDDEN)
        self.contest_a.refresh_from_db()
        self.assertTrue(self.contest_a.is_accessible_by(self.teacher_a))
        self.assertFalse(self.contest_a.can_see_full_scoreboard(self.teacher_a))
        for format_ in ('json', 'csv', 'xlsx'):
            self.assert_problem(self.get('/contests/contest-a/results', {'format': format_}), 404)
            self.assert_problem(self.get('/classes/class-a/gradebook',
                                         {'contests': 'contest-a', 'format': format_}), 404)
        data = self.get('/classes/class-a/gradebook').json()
        self.assertEqual(data['omitted_contests'], ['contest-a'])
        self.assertEqual([row['key'] for row in data['contests']], ['later'])
        for endpoint in ('matrix', 'students/both'):
            data = self.get('/classes/class-a/' + endpoint).json()
            self.assertNotIn('contest-a', str(data))
        data = self.get('/classes/class-a/attention', {'score_below': 1}).json()
        self.assertEqual(next(row for row in data['items'] if row['username'] == 'both')['total_score'], 0)
        self.key.scopes = []
        self.key.save(update_fields=['scopes'])
        self.assert_problem(self.get('/contests/contest-a/results'), 404)
        self.contest_a.view_contest_scoreboard.add(self.teacher_a_profile)
        self.key.scopes = ['read']
        self.key.save(update_fields=['scopes'])
        self.assertEqual(self.get('/contests/contest-a/results').status_code, 200)

    def test_03_source_and_tests_require_web_detail_access(self):
        self.problem_a.authors.clear()
        Problem.objects.filter(pk=self.problem_a.pk).update(
            is_public=True, submission_source_visibility_mode=SubmissionSourceAccess.ONLY_OWN)
        SubmissionTestCase.objects.create(submission=self.sub_a, case=1, status='AC', points=100, total=100)
        self.assertFalse(Submission.objects.get(pk=self.sub_a.pk).can_see_detail(self.teacher_a))
        self.assert_problem(self.get(f'/submissions/{self.sub_a.pk}/source'), 404)
        data = self.get(f'/submissions/{self.sub_a.pk}').json()
        self.assertNotIn('tests', data)
        self.assertIn(self.sub_a.pk, [row['id'] for row in self.get('/submissions').json()['items']])
        self.key.scopes = []
        self.key.save(update_fields=['scopes'])
        self.assert_problem(self.get(f'/submissions/{self.sub_a.pk}/source'), 404)
        self.contest_a.authors.add(self.teacher_a_profile)
        self.key.scopes = ['read', 'read:source']
        self.key.save(update_fields=['scopes'])
        self.assertEqual(self.get(f'/submissions/{self.sub_a.pk}/source').status_code, 200)
        self.assertEqual(len(self.get(f'/submissions/{self.sub_a.pk}').json()['tests']), 1)
        self.key.scopes = ['read']
        self.key.save(update_fields=['scopes'])
        self.assert_problem(self.get(f'/submissions/{self.sub_a.pk}/source'), 403)

    def test_03_private_practice_is_not_visible(self):
        submission = self.make_submission(self.both_profile, self.problem_b)
        self.assertFalse(self.problem_b.is_accessible_by(self.teacher_a))
        self.assert_problem(self.get(f'/submissions/{submission.pk}'), 404)
        self.assert_problem(self.get(f'/submissions/{submission.pk}/source'), 404)
        self.assertNotIn(submission.pk, [row['id'] for row in self.get('/submissions').json()['items']])
        data = self.get('/classes/class-a/students/both').json()
        self.assertNotIn('problem-b', str(data))

    def test_04_limited_problems_and_problem_filter(self):
        self.org_b.admins.add(self.teacher_a_profile)
        self.problem_b.authors.add(self.teacher_a_profile)
        self.problem_a.authors.clear()
        key, token = self.limited_key()
        # Inside the class, but still invisible on the web until the user is tester.
        self.assert_problem(self.get('/problems/problem-a', token=token), 404)
        self.problem_a.testers.add(self.teacher_a_profile)
        self.assertEqual(self.get('/problems/problem-a', token=token).status_code, 200)
        for path in ('/problems/problem-b', '/problems/problem-b/stats', '/submissions?problem=problem-b'):
            self.assert_problem(self.get(path, token=token), 404)
        codes = {row['code'] for row in self.get('/problems', token=token).json()['items']}
        self.assertEqual(codes, {'public', 'problem-a'})
        self.assertEqual(self.get('/problems/problem-b').status_code, 200)
        # Organization-private problems must belong to a limited class as well.
        Problem.objects.filter(pk=self.public.pk).update(is_organization_private=True, organization=self.org_b)
        self.teacher_a_profile.organizations.add(self.org_b)
        self.assert_problem(self.get('/problems/public', token=token), 404)
        Problem.objects.filter(pk=self.public.pk).update(organization=self.org_a)
        self.assertEqual(self.get('/problems/public', token=token).status_code, 200)

    def test_05_matrix_loads_submissions_for_page_only(self):
        loaded = []

        def record(sender, instance, **kwargs):
            loaded.append(instance.pk)

        post_init.connect(record, sender=Submission)
        try:
            with patch('hcmus.api.endpoints.person', wraps=endpoints.person) as serializer:
                response = self.get('/classes/class-a/matrix?limit=1')
        finally:
            post_init.disconnect(record, sender=Submission)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['items'][0]['username'], 'a')
        self.assertNotIn(self.sub_a.pk, loaded)  # belongs to 'both', a later page
        self.assertEqual(serializer.call_count, 1)
        seen = response.json()['items']
        while response.json()['next_cursor']:
            response = self.get('/classes/class-a/matrix', {'limit': 1, 'cursor': response.json()['next_cursor']})
            seen.extend(response.json()['items'])
        self.assertEqual({row['username'] for row in seen}, {'a', 'absent', 'both', 'dq'})

    def test_05_results_load_page_and_preserve_global_ranks(self):
        loaded = []

        def record(sender, instance, **kwargs):
            loaded.append(instance.pk)

        post_init.connect(record, sender=ContestParticipation)
        try:
            with patch('hcmus.api.endpoints.person', wraps=endpoints.person) as serializer:
                response = self.get('/contests/contest-a/results?limit=1')
        finally:
            post_init.disconnect(record, sender=ContestParticipation)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(loaded), 2)  # page plus the next-page sentinel
        self.assertEqual(serializer.call_count, 1)
        all_rows = self.get('/contests/contest-a/results').json()['items']
        seen = response.json()['items']
        while response.json()['next_cursor']:
            response = self.get('/contests/contest-a/results', {'limit': 1, 'cursor': response.json()['next_cursor']})
            seen.extend(response.json()['items'])
        self.assertEqual(seen, all_rows)

    def test_05_json_pages_also_have_size_guard(self):
        with patch('hcmus.api.endpoints.MAX_EXPORT_CELLS', 1):
            for path in ('/classes/class-a/matrix?limit=1', '/contests/contest-a/results?limit=1'):
                self.assert_problem(self.get(path), 422)
        with (patch('hcmus.api.endpoints.LARGE_EXPORT_CELLS', 1),
              patch('hcmus.api.endpoints.has_exam', return_value=True)):
            for path in ('/classes/class-a/matrix?limit=1', '/contests/contest-a/results?limit=1'):
                self.assert_problem(self.get(path), 503)

    def assert_constant_queries(self, path, add_records):
        # Warm up fixed caches so the comparison measures row-dependent work.
        self.assertEqual(self.get(path).status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(self.get(path).status_code, 200)
        count = len(captured)
        add_records()
        with self.assertNumQueries(count):
            self.assertEqual(self.get(path).status_code, 200)

    def test_06_problems_query_count_is_constant(self):
        def add_records():
            for index in range(6):
                Problem.objects.create(code='more' + str(index), name='More', group=self.group,
                                       time_limit=1, memory_limit=65536, points=100, is_public=True)
        self.assert_constant_queries('/problems', add_records)

    def test_06_contests_query_count_is_constant(self):
        def add_records():
            for index in range(6):
                contest = Contest.objects.create(key='more' + str(index), name='More', organization=self.org_a,
                                                 start_time=self.contest_a.start_time,
                                                 end_time=self.contest_a.end_time, is_visible=True)
                ContestProblem.objects.create(contest=contest, problem=self.public, points=37, order=0)
        self.assert_constant_queries('/contests', add_records)
        self.assertTrue(all(row['max_score'] == 37 for row in self.get('/contests').json()['items']
                            if row['key'].startswith('more')))

    def test_07_matrix_does_not_reuse_other_contest_submission(self):
        Contest.objects.filter(pk=self.late_contest.pk).update(
            start_time=self.contest_a.start_time, end_time=self.contest_a.end_time)
        Submission.objects.filter(pk=self.sub_a.pk).update(date=self.contest_a.start_time)
        for missing_contest_object in (False, True):
            if missing_contest_object:
                Submission.objects.filter(pk=self.sub_a.pk).update(contest_object=None)
            rows = self.get('/classes/class-a/matrix').json()['items']
            cells = next(row for row in rows if row['username'] == 'both')['problems']
            states = {cell['contest']: cell['state'] for cell in cells}
            self.assertEqual(states['contest-a'], 'ac')
            self.assertEqual(states['later'], 'not_submitted')

    def test_08_ready_does_not_change_middleware(self):
        middleware = tuple(path for path in settings.MIDDLEWARE if path != 'hcmus.api.middleware.KeyPageGate')
        with override_settings(MIDDLEWARE=middleware):
            HCMUSConfig.create('hcmus').ready()
            self.assertEqual(settings.MIDDLEWARE, middleware)
        self.assertFalse(Path(endpoints.__file__).with_name('middleware.py').exists())

    def test_09_guide_documents_web_permissions_omissions_and_paging(self):
        response = self.get('/guide')
        self.assertEqual(response.status_code, 200)
        guide = response.content.decode()
        for text in ('quyền xem trên web', 'omitted_contests', 'Ma trận và kết quả contest được phân trang trước',
                     'mã nguồn', 'giới hạn lớp'):
            self.assertIn(text, guide)

    def test_03_source_respects_web_source_lock_for_ta(self):
        get_user_model().objects.filter(pk=self.teacher_a.pk).update(is_staff=False)
        self.teacher_a.refresh_from_db()
        self.assertTrue(Submission.objects.get(pk=self.sub_a.pk).can_see_detail(self.teacher_a))
        MiscConfig.objects.create(key='hcmus_khoa_src', value='1')
        self.assert_problem(self.get(f'/submissions/{self.sub_a.pk}/source'), 404)
        get_user_model().objects.filter(pk=self.teacher_a.pk).update(is_staff=True)
        self.assertEqual(self.get(f'/submissions/{self.sub_a.pk}/source').status_code, 200)

    def test_03_testcase_visibility_matches_web(self):
        SubmissionTestCase.objects.create(submission=self.sub_a, case=1, status='AC', points=100, total=100)
        for mode in (ProblemTestcaseResultAccess.ONLY_BATCH_RESULT, ProblemTestcaseResultAccess.ONLY_SUBMISSION_RESULT):
            Problem.objects.filter(pk=self.problem_a.pk).update(testcase_result_visibility_mode=mode)
            self.assertNotIn('tests', self.get(f'/submissions/{self.sub_a.pk}').json())
        get_user_model().objects.filter(pk=self.teacher_a.pk).update(is_superuser=True)
        self.assertEqual(len(self.get(f'/submissions/{self.sub_a.pk}').json()['tests']), 1)

    def test_10_submission_list_follows_web_submission_list_rule(self):
        # Web hides other people's submissions when the scoreboard is hidden
        # (Contest.can_see_full_submission_list); listing and detail follow it.
        listed = [row['id'] for row in self.get('/submissions', {'class': 'class-a'}).json()['items']]
        self.assertIn(self.sub_a.pk, listed)
        Contest.objects.filter(pk=self.contest_a.pk).update(scoreboard_visibility=Contest.SCOREBOARD_HIDDEN)
        self.contest_a.refresh_from_db()
        self.assertFalse(self.contest_a.can_see_full_submission_list(self.teacher_a))
        listed = [row['id'] for row in self.get('/submissions', {'class': 'class-a'}).json()['items']]
        self.assertNotIn(self.sub_a.pk, listed)
        self.assert_problem(self.get(f'/submissions/{self.sub_a.pk}'), 404)
        self.assert_problem(self.get(f'/submissions/{self.sub_a.pk}/source'), 404)
