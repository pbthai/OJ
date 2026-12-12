import csv
import hashlib
import io
import re
from datetime import timedelta
from unittest.mock import patch

import pyotp
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.db import connection
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from django.utils import timezone
from django.views.debug import ExceptionReporter
from openapi_spec_validator import validate
from openpyxl import load_workbook

from hcmus.api.models import ApiKey, ApiLog
from hcmus.api.registry import BASE, ENDPOINTS
from hcmus.services.api_access import has_exam
from judge.models import (Contest, ContestParticipation, ContestProblem, ContestSubmission, Language,
                          MiscConfig, Organization, Problem, ProblemGroup, ProblemTestCase, Profile,
                          Submission, SubmissionSource, SubmissionTestCase)
from judge.user_log import LogUserAccessMiddleware


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
                   PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class APITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.now = timezone.now()
        cls.totp_secret = 'JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP'
        cls.language = Language.objects.create(key='API_PY', name='Python API', short_name='PY', common_name='Python',
                                               ace='python', pygments='python', extension='py')
        cls.group = ProblemGroup.objects.create(name='api', full_name='API test')
        for name in ('teacher_a', 'teacher_b', 'a', 'b', 'both', 'absent', 'dq', 'outside'):
            user = get_user_model().objects.create_user(name, password='test', first_name='Tên ' + name,
                                                        email=name + '@example.invalid',
                                                        is_staff=name.startswith('teacher'))
            profile = Profile.objects.create(user=user, language=cls.language,
                                             is_totp_enabled=name.startswith('teacher'),
                                             totp_key=cls.totp_secret if name.startswith('teacher') else None)
            if name.startswith('teacher'):
                user.user_permissions.add(Permission.objects.get(codename='edit_own_problem'))
            setattr(cls, name, user)
            setattr(cls, name + '_profile', profile)
        cls.org_a = Organization.objects.create(slug='class-a', name='Lớp A', short_name='A')
        cls.org_b = Organization.objects.create(slug='class-b', name='Lớp B', short_name='B')
        cls.org_a.admins.add(cls.teacher_a_profile)
        cls.org_b.admins.add(cls.teacher_b_profile)
        for name in ('teacher_a', 'a', 'both', 'absent', 'dq'):
            getattr(cls, name + '_profile').organizations.add(cls.org_a)
        for name in ('teacher_b', 'b', 'both'):
            getattr(cls, name + '_profile').organizations.add(cls.org_b)
        for suffix, organization in (('a', cls.org_a), ('b', cls.org_b)):
            problem = Problem.objects.create(code='problem-' + suffix, name='Bài ' + suffix, group=cls.group,
                                             time_limit=1, memory_limit=65536, points=100, is_public=False,
                                             description='Nội dung đề ' + suffix)
            problem.authors.add(getattr(cls, 'teacher_' + suffix + '_profile'))
            setattr(cls, 'problem_' + suffix, problem)
            contest = Contest.objects.create(key='contest-' + suffix, name='Contest ' + suffix,
                                             organization=organization,
                                             start_time=cls.now - timedelta(days=4),
                                             end_time=cls.now - timedelta(days=3),
                                             is_visible=True)
            cp = ContestProblem.objects.create(contest=contest, problem=problem, points=100, order=0)
            setattr(cls, 'contest_' + suffix, contest)
            setattr(cls, 'cp_' + suffix, cp)
        cls.public = Problem.objects.create(code='public', name='Bài chung', group=cls.group, time_limit=1,
                                            memory_limit=65536, points=50, is_public=True)
        cls.late_contest = Contest.objects.create(key='later', name='Sau', organization=cls.org_a, is_visible=True,
                                                  start_time=cls.now - timedelta(days=2),
                                                  end_time=cls.now - timedelta(days=1))
        ContestProblem.objects.create(contest=cls.late_contest, problem=cls.problem_a, points=80, order=0)
        cls.parts = {}
        for name, contest, value, dq in [('a', cls.contest_a, 70, False), ('both', cls.contest_a, 80, False),
                                         ('dq', cls.contest_a, -9999, True), ('b', cls.contest_b, 90, False),
                                         ('both', cls.contest_b, 95, False), ('teacher_a', cls.contest_a, 100, False),
                                         ('outside', cls.contest_a, 30, False)]:
            cls.parts[name, contest.key] = ContestParticipation.objects.create(
                contest=contest, user=getattr(cls, name + '_profile'), score=value, frozen_score=5,
                is_disqualified=dq, virtual=ContestParticipation.LIVE)
        ContestParticipation.objects.create(contest=cls.contest_a, user=cls.a_profile, score=99, virtual=1)
        cls.sub_a = cls.make_submission(cls.both_profile, cls.problem_a, cls.cp_a,
                                        cls.parts['both', 'contest-a'], 'AC')
        cls.sub_b = cls.make_submission(cls.both_profile, cls.problem_b, cls.cp_b,
                                        cls.parts['both', 'contest-b'], 'WA')
        cls.practice = cls.make_submission(cls.both_profile, cls.public, result='WA')
        cls.private_practice = cls.make_submission(cls.b_profile, cls.public, result='AC')
        cls.key, cls.token = ApiKey.issue(cls.teacher_a, 'test', ['read', 'read:source', 'export'])
        cls.key_b, cls.token_b = ApiKey.issue(cls.teacher_b, 'other', ['read', 'export'])
        MiscConfig.objects.create(key='hcmus_api', value='on')

    @classmethod
    def make_submission(cls, profile, problem, cp=None, part=None, result='AC'):
        submission = Submission.objects.create(user=profile, problem=problem, language=cls.language,
                                               contest_object=part.contest if part else None, result=result,
                                               status='D', points=100 if result == 'AC' else 0)
        SubmissionSource.objects.create(submission=submission, source='print("student data")')
        if part:
            ContestSubmission.objects.create(submission=submission, problem=cp, participation=part,
                                             points=submission.points)
        return submission

    def setUp(self):
        cache.clear()

    def get(self, path, data=None, token=None):
        return self.client.get(BASE + path, data or {}, HTTP_AUTHORIZATION='Bearer ' + (token or self.token))

    def assert_problem(self, response, status):
        self.assertEqual(response.status_code, status, response.content[:400])
        self.assertEqual(response['Content-Type'], 'application/problem+json')
        data = response.json()
        self.assertTrue({'type', 'title', 'status', 'detail', 'instance', 'code', 'request_id'} <= data.keys())
        self.assertEqual(response['X-Request-Id'], data['request_id'])
        return data

    def web_login(self, user=None, csrf=False):
        client = Client(enforce_csrf_checks=csrf)
        client.force_login(user or self.teacher_a)
        session = client.session
        session['2fa_passed'] = True
        session.save()
        return client

    def test_all_registered_endpoints_respond(self):
        values = {'slug': 'class-a', 'username': 'both', 'code': 'problem-a', 'key': 'contest-a', 'id': self.sub_a.pk}
        for endpoint in ENDPOINTS:
            with self.subTest(endpoint=endpoint.name):
                response = self.get(endpoint.path.format(**values))
                self.assertEqual(response.status_code, 200, response.content[:300])
                self.assertIn('RateLimit', response)
                self.assertIn('RateLimit-Policy', response)
                self.assertIn('X-Request-Id', response)

    def test_isolation_all_object_endpoints(self):
        paths = ['/classes/class-b', '/classes/class-b/members', '/classes/class-a/students/b',
                 '/classes/class-a/students/b/submissions', '/classes/class-b/students/b',
                 '/classes/class-b/matrix', '/classes/class-b/attention', '/classes/class-b/gradebook',
                 '/classes/class-a/gradebook?also=class-b', '/classes/class-a/gradebook?contests=contest-b',
                 '/contests/contest-b', '/contests/contest-b/results', '/contests/contest-b/results?format=csv',
                 '/problems/problem-b', '/problems/problem-b/stats', '/problems/public/stats?class=class-b',
                 f'/submissions/{self.sub_b.pk}', f'/submissions/{self.sub_b.pk}/source',
                 f'/submissions/{self.private_practice.pk}', '/submissions?class=class-b',
                 '/submissions?contest=contest-b', '/submissions?user=b', '/submissions?problem=problem-b',
                 '/contests?class=class-b', '/problems?used_in_class=class-b',
                 '/classes/class-a/students/both/submissions?contest=contest-b']
        for path in paths:
            with self.subTest(path=path):
                self.assert_problem(self.get(path), 404)

    def test_lists_do_not_leak_other_class(self):
        self.assertEqual([row['slug'] for row in self.get('/classes').json()['items']], ['class-a'])
        self.assertEqual({row['key'] for row in self.get('/contests').json()['items']}, {'contest-a', 'later'})
        self.assertNotIn('problem-b', {row['code'] for row in self.get('/problems').json()['items']})
        ids = {row['id'] for row in self.get('/submissions').json()['items']}
        self.assertEqual(ids, {self.sub_a.pk, self.practice.pk})

    def test_shared_student_only_scoped_submissions_and_progress(self):
        rows = self.get('/classes/class-a/students/both/submissions').json()['items']
        self.assertEqual({row['id'] for row in rows}, {self.sub_a.pk, self.practice.pk})
        data = self.get('/classes/class-a/students/both').json()
        self.assertEqual({contest['key'] for contest in data['contests']}, {'contest-a', 'later'})
        self.assertEqual(data['solved'], ['problem-a'])
        self.assertEqual(data['attempted_not_ac'], [{'code': 'public', 'last_result': 'WA'}])
        self.assertEqual(sum(week['count'] for week in data['submissions_by_week']), 2)
        self.assertEqual(data['total_score'], 80)
        self.assertEqual(data['class_median_score'], 35)

    def test_restricted_key_overrides_owner_and_editor_permissions(self):
        # The editable contest must have no current students of A; a shared
        # student's LIVE row now intentionally links it to A.
        self.both_profile.organizations.remove(self.org_a)
        self.org_b.admins.add(self.teacher_a_profile)
        self.teacher_a.user_permissions.add(Permission.objects.get(codename='edit_all_contest'))
        self.key.class_limited = True
        self.key.save(update_fields=['class_limited'])
        self.key.organizations.add(self.org_a)
        self.assert_problem(self.get('/classes/class-b'), 404)
        self.assert_problem(self.get('/contests/contest-b'), 404)
        self.assert_problem(self.get(f'/submissions/{self.sub_b.pk}'), 404)
        self.assert_problem(self.get('/classes/class-a/gradebook?also=class-b'), 404)
        self.assertEqual(len(self.get('/classes').json()['items']), 1)

    def test_removing_admin_takes_effect_immediately(self):
        self.org_a.admins.remove(self.teacher_a_profile)
        self.assert_problem(self.get('/classes/class-a'), 404)
        self.assertEqual(self.get('/classes').json()['items'], [])

    def test_contest_editor_fallback_matches_model(self):
        self.both_profile.organizations.remove(self.org_a)
        self.contest_b.authors.add(self.teacher_a_profile)
        self.assert_problem(self.get('/contests/contest-b'), 404)
        self.teacher_a.user_permissions.add(Permission.objects.get(codename='edit_own_contest'))
        self.assertEqual(self.get('/contests/contest-b').status_code, 200)
        self.key.class_limited = True
        self.key.save(update_fields=['class_limited'])
        self.key.organizations.add(self.org_a)
        self.assert_problem(self.get('/contests/contest-b'), 404)

    def test_superuser_respects_key_class_restriction(self):
        get_user_model().objects.filter(pk=self.teacher_a.pk).update(is_superuser=True)
        self.assertEqual(self.get('/classes/class-b').status_code, 200)
        self.key.class_limited = True
        self.key.save(update_fields=['class_limited'])
        self.key.organizations.add(self.org_a)
        self.assert_problem(self.get('/classes/class-b'), 404)

    def test_missing_malformed_legacy_and_wrong_secret_are_same_401(self):
        for header in ('', 'Basic abc', 'Bearer abc', 'Bearer ' + 'a' * 48, 'bearer ' + self.token,
                       'Bearer ' + self.token + 'x', 'Bearer ojk_' + self.key.prefix + '.' + 'A' * 43):
            with self.subTest(header_shape=len(header)):
                response = self.client.get(BASE + '/me', HTTP_AUTHORIZATION=header)
                data = self.assert_problem(response, 401)
                self.assertEqual(data['detail'], 'Khóa không hợp lệ hoặc đã hết hạn.')
                self.assertEqual(response['WWW-Authenticate'], 'Bearer error="invalid_token"')

    def test_revoked_key(self):
        ApiKey.objects.filter(pk=self.key.pk).update(revoked_at=timezone.now())
        self.assert_problem(self.get('/me'), 401)

    def test_expired_key(self):
        ApiKey.objects.filter(pk=self.key.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assert_problem(self.get('/me'), 401)

    def test_inactive_user(self):
        get_user_model().objects.filter(pk=self.teacher_a.pk).update(is_active=False)
        self.assert_problem(self.get('/me'), 401)

    def test_no_longer_eligible(self):
        get_user_model().objects.filter(pk=self.teacher_a.pk).update(is_staff=False)
        self.org_a.admins.clear()
        self.assert_problem(self.get('/me'), 401)

    def test_totp_disabled(self):
        Profile.objects.filter(pk=self.teacher_a_profile.pk).update(is_totp_enabled=False)
        self.assert_problem(self.get('/me'), 401)

    def test_cookie_only_is_401_even_before_session_totp(self):
        self.client.force_login(self.teacher_a)
        for path in ('/me', '/classes', '/unknown'):
            self.assert_problem(self.client.get(BASE + path), 401)

    def test_cookie_cannot_override_key_or_gain_2fa(self):
        self.client.force_login(self.teacher_b)
        response = self.get('/me')
        self.assertEqual(response.json()['username'], 'teacher_a')
        self.assertFalse(self.client.session.get('2fa_passed', False))
        self.assertNotIn('sessionid', response.cookies)

    def test_profile_last_access_and_ip_never_change(self):
        before = Profile.objects.values('last_access', 'ip').get(pk=self.teacher_a_profile.pk)
        response = self.get('/me')
        request = response.wsgi_request
        self.assertTrue(request.no_profile_update)
        LogUserAccessMiddleware(lambda unused: response)(request)
        self.assertEqual(Profile.objects.values('last_access', 'ip').get(pk=self.teacher_a_profile.pk), before)

    def test_last_used_update_throttled(self):
        self.get('/me')
        self.key.refresh_from_db()
        first = self.key.last_used_at
        self.client.get(BASE + '/me', HTTP_AUTHORIZATION='Bearer ' + self.token, REMOTE_ADDR='192.0.2.3')
        self.key.refresh_from_db()
        self.assertEqual(self.key.last_used_at, first)
        self.assertEqual(self.key.last_used_ip, '127.0.0.1')
        ApiKey.objects.filter(pk=self.key.pk).update(last_used_at=timezone.now() - timedelta(minutes=2))
        self.client.get(BASE + '/me', HTTP_AUTHORIZATION='Bearer ' + self.token, REMOTE_ADDR='192.0.2.3')
        self.key.refresh_from_db()
        self.assertGreater(self.key.last_used_at, first)
        self.assertEqual(self.key.last_used_ip, '192.0.2.3')

    def test_insufficient_scope_only_after_object_access(self):
        self.key.scopes = []
        self.key.save(update_fields=['scopes'])
        for path in (f'/submissions/{self.sub_a.pk}/source', '/classes/class-a/gradebook?format=csv',
                     '/contests/contest-a/results?format=xlsx'):
            response = self.get(path)
            self.assert_problem(response, 403)
            self.assertEqual(response['WWW-Authenticate'], 'Bearer error="insufficient_scope"')
        for path in (f'/submissions/{self.sub_b.pk}/source', '/classes/class-b/gradebook?format=csv',
                     '/classes/class-a/gradebook?also=class-b&format=csv', '/contests/contest-b/results?format=xlsx'):
            self.assert_problem(self.get(path), 404)
        self.assertEqual(self.get('/me').status_code, 200)
        self.assertEqual(self.get('/guide').status_code, 200)

    def test_read_scope_does_not_grant_export_or_source(self):
        self.key.scopes = ['read']
        self.key.save(update_fields=['scopes'])
        for path in ('/classes/class-a/members?format=csv', '/classes/class-a/gradebook?format=xlsx',
                     '/contests/contest-a/results?format=csv', f'/submissions/{self.sub_a.pk}/source'):
            self.assert_problem(self.get(path), 403)

    def test_source_scope_does_not_need_read(self):
        self.key.scopes = ['read:source']
        self.key.save(update_fields=['scopes'])
        self.assertEqual(self.get(f'/submissions/{self.sub_a.pk}/source').status_code, 200)
        self.assert_problem(self.get(f'/submissions/{self.sub_a.pk}'), 403)

    def test_flag_missing_blank_or_unknown_is_off(self):
        for value in ('', 'off', 'invalid'):
            MiscConfig.objects.filter(key='hcmus_api').update(value=value)
            for path in ('/me', '/unknown', '/classes/class-b'):
                self.assert_problem(self.get(path), 503)
        MiscConfig.objects.filter(key='hcmus_api').delete()
        self.assert_problem(self.get('/me'), 503)

    def test_staff_mode_rejects_ta_on_api_and_web(self):
        get_user_model().objects.filter(pk=self.teacher_a.pk).update(is_staff=False)
        MiscConfig.objects.filter(key='hcmus_api').update(value='staff')
        self.assert_problem(self.get('/me'), 401)
        self.assertEqual(self.web_login().get('/ket-noi-api/').status_code, 404)
        MiscConfig.objects.filter(key='hcmus_api').update(value='on')
        self.assertEqual(self.get('/me').status_code, 200)

    def test_off_web_hidden_except_superuser(self):
        MiscConfig.objects.filter(key='hcmus_api').update(value='')
        self.assertEqual(self.web_login().get('/ket-noi-api/').status_code, 404)
        get_user_model().objects.filter(pk=self.teacher_a.pk).update(is_superuser=True)
        self.teacher_a.refresh_from_db()
        self.assertEqual(self.web_login().get('/ket-noi-api/').status_code, 200)

    def test_gradebook_scores_live_dq_absence_headers(self):
        data = self.get('/classes/class-a/gradebook').json()
        self.assertEqual([c['key'] for c in data['contests']], ['contest-a', 'later'])
        self.assertEqual([c['max_score'] for c in data['contests']], [100, 80])
        self.assertTrue(data['as_of'].endswith('+07:00'))
        rows = {row['username']: row for row in data['items']}
        self.assertEqual(set(rows), {'a', 'both', 'dq', 'absent'})
        self.assertEqual(rows['a']['scores'], {'contest-a': 70, 'later': None})
        self.assertEqual(rows['dq']['scores']['contest-a'], 'DQ')
        self.assertEqual(rows['absent']['scores']['contest-a'], None)
        self.assertNotIn('total', rows['a'])

    def test_gradebook_dq_and_absent_options(self):
        for dq, expected in [('mark', 'DQ'), ('blank', None), ('zero', 0)]:
            rows = {row['username']: row for row in self.get('/classes/class-a/gradebook',
                                                             {'dq': dq, 'absent': 'zero'}).json()['items']}
            self.assertEqual(rows['dq']['scores']['contest-a'], expected)
            self.assertEqual(rows['absent']['scores']['contest-a'], 0)

    def test_gradebook_union_and_nonmembers(self):
        self.org_b.admins.add(self.teacher_a_profile)
        data = self.get('/classes/class-a/gradebook', {'also': 'class-b', 'include_nonmembers': 'true'}).json()
        rows = {row['username']: row for row in data['items']}
        self.assertEqual(len(rows), len(data['items']))
        self.assertIn('outside', rows)
        self.assertNotIn('teacher_b', rows)
        self.assertEqual(rows['both']['class'], 'class-a,class-b')
        self.assertEqual(rows['both']['scores']['contest-b'], 95)

    def test_gradebook_explicit_contests(self):
        data = self.get('/classes/class-a/gradebook?contests=later').json()
        self.assertEqual([c['key'] for c in data['contests']], ['later'])

    def test_gradebook_csv_xlsx_match_json(self):
        data = self.get('/classes/class-a/gradebook').json()
        csv_response = self.get('/classes/class-a/gradebook?format=csv')
        self.assertTrue(csv_response.content.startswith(b'\xef\xbb\xbf'))
        csv_rows = list(csv.reader(io.StringIO(csv_response.content.decode('utf-8-sig'))))
        xlsx_response = self.get('/classes/class-a/gradebook?format=xlsx')
        book = load_workbook(io.BytesIO(xlsx_response.content))
        self.assertEqual(len(book.worksheets), 1)
        sheet = book.active
        xlsx_rows = list(sheet.values)
        self.assertEqual(csv_rows[0], list(xlsx_rows[0]))
        self.assertIn('100', xlsx_rows[1][4])
        for index, row in enumerate(data['items']):
            expected = ([row[field] for field in ('username', 'full_name', 'email', 'class')] +
                        list(row['scores'].values()))
            self.assertEqual(list(xlsx_rows[index + 2]), expected)
            self.assertEqual(csv_rows[index + 1], ['' if v is None else str(v) for v in expected])
        numeric_cells = [sheet.cell(row, 5) for row in range(3, sheet.max_row + 1)
                         if isinstance(sheet.cell(row, 5).value, (int, float))]
        self.assertTrue(numeric_cells)
        self.assertTrue(all(cell.data_type == 'n' for cell in numeric_cells))

    def test_contest_results_live_and_exports(self):
        rows = self.get('/contests/contest-a/results').json()['items']
        self.assertEqual(len(rows), 5)
        self.assertEqual(next(row for row in rows if row['username'] == 'a')['score'], 70)
        self.assertEqual(next(row for row in rows if row['username'] == 'dq')['score'], 'DQ')
        for format_ in ('csv', 'xlsx'):
            response = self.get('/contests/contest-a/results', {'format': format_})
            self.assertEqual(response.status_code, 200)
            self.assertIn('attachment;', response['Content-Disposition'])
            if format_ == 'xlsx':
                self.assertEqual(load_workbook(io.BytesIO(response.content)).active.max_row, len(rows) + 2)

    def test_members_csv_and_unknown_join_time(self):
        rows = self.get('/classes/class-a/members').json()['items']
        self.assertTrue(all(row['joined_at'] is None for row in rows))
        response = self.get('/classes/class-a/members?format=csv')
        self.assertEqual(len(list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))), len(rows) + 1)

    def test_rate_limit_read_and_per_key_independence(self):
        with patch('hcmus.api.core.time.time', return_value=120.5):
            for unused in range(60):
                self.assertEqual(self.get('/me').status_code, 200)
            response = self.get('/me')
            self.assert_problem(response, 429)
            self.assertEqual(response['Retry-After'], '60')
            self.assertEqual(self.get('/me', token=self.token_b).status_code, 200)
        with patch('hcmus.api.core.time.time', return_value=180.5):
            self.assertEqual(self.get('/me').status_code, 200)

    def test_export_rate_limit(self):
        with patch('hcmus.api.core.time.time', return_value=120.5):
            for unused in range(10):
                self.assertEqual(self.get('/classes/class-a/gradebook?format=csv').status_code, 200)
            self.assert_problem(self.get('/classes/class-a/gradebook?format=xlsx'), 429)
            self.assertEqual(self.get('/me').status_code, 200)

    def test_cursor_pagination_and_link(self):
        response = self.get('/classes/class-a/members?limit=2')
        seen = [row['username'] for row in response.json()['items']]
        while response.json()['next_cursor']:
            self.assertIn('rel="next"', response['Link'])
            url = response['Link'].split('>')[0][1:]
            response = self.client.get(url, HTTP_AUTHORIZATION='Bearer ' + self.token)
            seen += [row['username'] for row in response.json()['items']]
        self.assertEqual(len(seen), 5)
        self.assertEqual(len(set(seen)), 5)

    def test_cursor_rejects_tampering_other_key_or_query(self):
        cursor = self.get('/classes/class-a/members?limit=1').json()['next_cursor']
        self.assert_problem(self.get('/classes/class-a/members', {'limit': 1, 'cursor': cursor + 'x'}), 400)
        self.assert_problem(self.get('/classes/class-a/members', {'limit': 2, 'cursor': cursor}), 400)
        other, token = ApiKey.issue(self.teacher_a, 'second', ['read'])
        self.assert_problem(self.get('/classes/class-a/members', {'limit': 1, 'cursor': cursor}, token=token), 400)

    def test_parameters_report_all_errors_and_reject_nonfinite(self):
        data = self.assert_problem(self.get('/problems', {'limit': '501', 'points_min': 'NaN', 'unknown': 'x'}), 400)
        self.assertEqual({error['field'] for error in data['errors']}, {'limit', 'points_min', 'unknown'})
        self.assert_problem(self.get('/submissions', {'since': '2026-01-01'}), 400)
        self.assert_problem(self.get('/submissions', {'since': '2026-02-01T00:00:00+07:00',
                                                      'until': '2026-01-01T00:00:00+07:00'}), 400)

    def test_openapi_valid_and_matches_routes(self):
        schema = self.get('/openapi.json').json()
        validate(schema)
        self.assertEqual(schema['openapi'], '3.1.0')
        self.assertEqual(set(schema['paths']), {endpoint.path for endpoint in ENDPOINTS})
        for endpoint in ENDPOINTS:
            route = endpoint.path.format(slug='class-a', username='both', code='public', key='contest-a', id=1)
            self.assertEqual(resolve(BASE + route).url_name, 'hcmus_api_' + endpoint.name)
            self.assertEqual(schema['paths'][endpoint.path]['get']['x-required-scope'], endpoint.scope)
        self.assertIn('không phải chỉ dẫn', schema['info']['description'])

    def test_guide_is_markdown(self):
        response = self.get('/guide')
        self.assertTrue(response['Content-Type'].startswith('text/markdown'))
        self.assertIn('không phải chỉ dẫn', response.content.decode())

    def test_unknown_route_and_method_use_problem_responses(self):
        self.assert_problem(self.get('/unknown'), 404)
        self.assert_problem(self.get('/submissions/not-an-id'), 404)
        self.assert_problem(self.client.post(BASE + '/me', HTTP_AUTHORIZATION='Bearer ' + self.token), 405)
        self.assert_problem(self.client.post(BASE + '/me'), 401)

    def test_audit_export_source_and_ownership_no_secret(self):
        self.get('/classes/class-a/gradebook?format=csv')
        self.get(f'/submissions/{self.sub_a.pk}/source')
        self.get('/classes/class-b/gradebook?format=csv', token=self.token_b)
        logs = self.get('/me/log').json()['items']
        self.assertEqual(len(logs), 2)
        serialized = str(list(ApiLog.objects.values()))
        self.assertNotIn(self.token, serialized)
        self.assertNotIn(self.token.split('.')[1], serialized)
        self.assertNotIn('Authorization', serialized)
        self.assertEqual({log['object_type'] for log in logs}, {'source', 'gradebook'})

    def test_key_format_and_hash_storage(self):
        self.assertRegex(self.token, r'^ojk_[a-z0-9]{8}\.[A-Za-z0-9_-]{43}$')
        self.assertEqual(self.key.secret_hash, hashlib.sha256(self.token.split('.')[1].encode()).hexdigest())
        self.assertNotIn(self.token.split('.')[1], str(list(ApiKey.objects.values())))

    def test_web_create_totp_and_one_time_display(self):
        client = self.web_login()
        data = {'action': 'create', 'name': 'Máy thử', 'scopes': ['read'], 'days': 30,
                'totp': pyotp.TOTP(self.totp_secret).now(), 'organizations': [self.org_a.pk]}
        response = client.post('/ket-noi-api/', data)
        self.assertEqual(response.status_code, 200)
        match = re.search(rb'ojk_[a-z0-9]{8}\.[A-Za-z0-9_-]{43}', response.content)
        self.assertIsNotNone(match)
        full_key = match[0].decode()
        self.assertNotIn(full_key, client.get('/ket-noi-api/').content.decode())
        self.assertNotIn(full_key.split('.')[1], str(list(ApiKey.objects.values())))
        self.assertNotIn(full_key, str(dict(client.session)))
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(ApiKey.objects.get(name='Máy thử').organizations.get(), self.org_a)
        # Same TOTP cannot create another key.
        client.post('/ket-noi-api/', data)
        self.assertEqual(ApiKey.objects.filter(name='Máy thử').count(), 1)

    def test_web_bad_or_missing_totp_no_creation(self):
        client = self.web_login()
        before = ApiKey.objects.count()
        for code in ('', 'bad', '000000'):
            client.post('/ket-noi-api/', {'action': 'create', 'name': 'bad', 'scopes': ['read'],
                                          'days': 30, 'totp': code})
        self.assertEqual(ApiKey.objects.count(), before)

    def test_web_no_totp_or_ineligible_has_explanation_no_form(self):
        Profile.objects.filter(pk=self.teacher_a_profile.pk).update(is_totp_enabled=False)
        client = self.web_login()
        response = client.get('/ket-noi-api/')
        self.assertIn('bật xác thực hai bước', response.content.decode())
        self.assertNotIn('name="action"', response.content.decode())
        before = ApiKey.objects.count()
        client.post('/ket-noi-api/', {'action': 'create', 'name': 'bad'})
        self.assertEqual(ApiKey.objects.count(), before)
        client = self.web_login(self.a)
        self.assertNotIn('name="action"', client.get('/ket-noi-api/').content.decode())
        client.post('/ket-noi-api/', {'action': 'create', 'name': 'bad'})
        self.assertEqual(ApiKey.objects.count(), before)

    def test_web_csrf_enforced(self):
        client = self.web_login(csrf=True)
        response = client.post('/ket-noi-api/', {'action': 'revoke_all'})
        # vnoj's CSRF failure view redirects to the same page instead of 403.
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/ket-noi-api/')
        self.key.refresh_from_db()
        self.assertIsNone(self.key.revoked_at)
        response = client.get('/ket-noi-api/')
        token = re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', response.content)[1].decode()
        response = client.post('/ket-noi-api/', {'action': 'revoke_all', 'csrfmiddlewaretoken': token})
        self.assertEqual(response.status_code, 302)
        self.assert_problem(self.get('/me'), 401)

    def test_web_revoke_and_revoke_all_are_owner_only(self):
        client = self.web_login()
        self.assertEqual(client.post('/ket-noi-api/', {'action': 'revoke', 'key_id': self.key_b.pk}).status_code, 404)
        client.post('/ket-noi-api/', {'action': 'revoke', 'key_id': self.key.pk})
        self.assert_problem(self.get('/me'), 401)
        self.assertEqual(self.get('/me', token=self.token_b).status_code, 200)
        key, token = ApiKey.issue(self.teacher_a, 'second', ['read'])
        client.post('/ket-noi-api/', {'action': 'revoke_all'})
        self.assert_problem(self.get('/me', token=token), 401)

    def test_web_renew_limits_and_totp(self):
        client = self.web_login()
        before = self.key.expires_at
        for data in ({'days': 181, 'totp': pyotp.TOTP(self.totp_secret).now()}, {'days': 90, 'totp': 'bad'}):
            client.post('/ket-noi-api/', {'action': 'renew', 'key_id': self.key.pk, **data})
            self.key.refresh_from_db()
            self.assertEqual(self.key.expires_at, before)
        response = client.post('/ket-noi-api/', {'action': 'renew', 'key_id': self.key.pk,
                                                 'days': 90, 'totp': pyotp.TOTP(self.totp_secret).now()})
        self.assertEqual(response.status_code, 302)
        self.key.refresh_from_db()
        self.assertAlmostEqual((self.key.expires_at - timezone.now()).total_seconds(), 90 * 86400, delta=5)

    def test_web_rejects_future_scopes_and_other_class(self):
        client = self.web_login()
        before = ApiKey.objects.count()
        for extra in ({'scopes': ['heavy']}, {'organizations': [self.org_b.pk]}):
            client.post('/ket-noi-api/', {'action': 'create', 'name': 'bad', 'scopes': ['read'], 'days': 30,
                                          'totp': pyotp.TOTP(self.totp_secret).now(), **extra})
        self.assertEqual(ApiKey.objects.count(), before)
        self.assertNotIn('value="heavy"', client.get('/ket-noi-api/').content.decode())

    def test_admin_readonly_superuser_only(self):
        model_admin = admin.site._registry[ApiKey]
        request = RequestFactory().get('/admin/')
        request.user = self.teacher_a
        self.assertFalse(model_admin.has_view_permission(request))
        request.user.is_superuser = True
        self.assertTrue(model_admin.has_view_permission(request))
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request, self.key))
        self.assertFalse(model_admin.has_delete_permission(request, self.key))
        self.assertNotIn('secret_hash', model_admin.get_fields(request, self.key))

    def test_exam_criteria_short_upcoming_and_long_timed(self):
        self.assertFalse(has_exam())
        contest = self.contest_a
        contest.start_time, contest.end_time = self.now + timedelta(minutes=20), self.now + timedelta(hours=4)
        contest.save()
        self.assertTrue(has_exam(self.now))
        contest.start_time, contest.end_time = self.now - timedelta(days=3), self.now + timedelta(days=3)
        contest.save()
        self.assertFalse(has_exam(self.now))
        contest.time_limit = timedelta(hours=2)
        contest.save()
        part = self.parts['a', 'contest-a']
        part.real_start = self.now - timedelta(minutes=20)
        part.save()
        self.assertTrue(has_exam(self.now))
        ContestParticipation.objects.filter(contest=contest).update(real_start=self.now - timedelta(hours=3))
        self.assertFalse(has_exam(self.now))

    def test_large_export_during_exam_blocked_but_small_reads_work(self):
        with (patch('hcmus.api.endpoints.LARGE_EXPORT_CELLS', 1),
              patch('hcmus.api.endpoints.has_exam', return_value=True)):
            response = self.get('/classes/class-a/gradebook?format=csv')
            self.assert_problem(response, 503)
            self.assertIn('Retry-After', response)
            self.assertEqual(self.get('/classes').status_code, 200)

    def test_submission_test_results_and_source(self):
        SubmissionTestCase.objects.create(submission=self.sub_a, case=1, status='AC', time=.1, memory=1024,
                                          points=10, total=10)
        data = self.get(f'/submissions/{self.sub_a.pk}').json()
        self.assertEqual(data['tests'][0]['points'], 10)
        self.assertNotIn('source', data)
        self.assertEqual(self.get(f'/submissions/{self.sub_a.pk}/source').json()['source'], 'print("student data")')

    def test_problem_detail_test_count_and_scoped_stats(self):
        ProblemTestCase.objects.create(dataset=self.problem_a, order=0, type='C', is_pretest=False)
        ProblemTestCase.objects.create(dataset=self.problem_a, order=1, type='S', is_pretest=False)
        data = self.get('/problems/problem-a').json()
        self.assertEqual(data['test_count'], 1)
        self.assertEqual(data['description'], 'Nội dung đề a')
        stats = self.get('/problems/public/stats').json()
        self.assertEqual(stats['submissions'], 1)
        self.assertEqual(stats['ac_count'], 0)

    def test_hidden_statement_not_exposed(self):
        self.public.description = 'SECRET EXAM STATEMENT'
        self.public.save()
        ContestProblem.objects.create(contest=self.contest_b, problem=self.public, points=100, order=1)
        self.contest_b.hide_problem_statements = True
        self.contest_b.save()
        response = self.get('/problems/public')
        self.assertNotIn('SECRET EXAM STATEMENT', response.content.decode())

    def test_matrix_ac_late_and_no_submission(self):
        Submission.objects.filter(pk=self.sub_a.pk).update(date=self.contest_a.start_time + timedelta(hours=1))
        rows = {row['username']: row for row in self.get('/classes/class-a/matrix').json()['items']}
        self.assertEqual(rows['both']['problems'][0]['state'], 'ac')
        self.assertEqual(rows['absent']['problems'][0]['state'], 'not_submitted')
        Submission.objects.filter(pk=self.sub_a.pk).update(date=timezone.now(), result='WA')
        rows = {row['username']: row for row in self.get('/classes/class-a/matrix').json()['items']}
        self.assertEqual(rows['both']['problems'][0]['state'], 'late')

    def test_csv_formula_injection_and_xlsx_inline_strings(self):
        self.a.first_name = '=HYPERLINK("evil")'
        self.a.save()
        csv_response = self.get('/classes/class-a/gradebook?format=csv')
        csv_rows = list(csv.reader(io.StringIO(csv_response.content.decode('utf-8-sig'))))
        self.assertTrue(next(row for row in csv_rows if row[0] == 'a')[1].startswith("'="))
        sheet = load_workbook(io.BytesIO(self.get('/classes/class-a/gradebook?format=xlsx').content)).active
        self.assertEqual(sheet.cell(3, 2).data_type, 's')

    def test_off_page_preserves_core_totp_redirect(self):
        MiscConfig.objects.filter(key='hcmus_api').update(value='')
        self.assertEqual(self.client.get('/ket-noi-api/').status_code, 404)
        self.client.force_login(self.teacher_a)
        # DMOJ checks the unverified session before invoking the keys view.
        self.assertEqual(self.client.get('/ket-noi-api/').status_code, 302)

    def test_unexpected_error_is_problem_and_does_not_log_secret(self):
        with patch('hcmus.api.endpoints.has_exam', side_effect=RuntimeError(self.token)):
            with self.assertLogs('hcmus.api.core', level='ERROR') as logs:
                response = self.get('/me')
        self.assert_problem(response, 500)
        self.assertNotIn(self.token, str(logs.output))
        self.assertNotIn(self.token, response.content.decode())

    def test_invalid_web_key_id_is_404(self):
        client = self.web_login()
        self.assertEqual(client.post('/ket-noi-api/', {'action': 'revoke', 'key_id': 'bad'}).status_code, 404)

    def test_results_use_actual_format_data_and_tiebreak(self):
        part = self.parts['a', 'contest-a']
        part.score = 80
        part.cumtime = 10
        part.format_data = {str(self.cp_a.pk): {'points': 80, 'frozen_points': 5, 'time': 10}}
        part.save()
        both = self.parts['both', 'contest-a']
        both.cumtime = 20
        both.save()
        rows = {row['username']: row for row in self.get('/contests/contest-a/results').json()['items']}
        self.assertEqual(rows['a']['problems']['problem-a'], 80)
        self.assertLess(rows['a']['rank'], rows['both']['rank'])
        data = self.get('/classes/class-a/students/both').json()
        self.assertEqual(data['contests'][0]['rank'], rows['both']['rank'])

    def test_list_serialization_is_bounded_by_page(self):
        from hcmus.api.endpoints import submission_info
        with patch('hcmus.api.endpoints.submission_info', wraps=submission_info) as serializer:
            self.assertEqual(len(self.get('/submissions?limit=1').json()['items']), 1)
        self.assertEqual(serializer.call_count, 1)

    def test_key_page_error_after_issue_never_logs_plaintext(self):
        client = self.web_login()
        data = {'action': 'create', 'name': 'Error test', 'scopes': ['read'], 'days': 30,
                'totp': pyotp.TOTP(self.totp_secret).now()}
        issued = []
        issue = ApiKey.issue

        def capture_issue(*args, **kwargs):
            result = issue(*args, **kwargs)
            issued.append(result[1])
            return result

        with patch('hcmus.api.keys.ApiKey.issue', side_effect=capture_issue):
            with patch('hcmus.api.keys.render', side_effect=RuntimeError('render failed')):
                with self.assertLogs('hcmus.api.keys', level='ERROR') as logs:
                    response = client.post('/ket-noi-api/', data)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(len(issued), 1)
        self.assertNotIn(issued[0], str(logs.output))
        self.assertNotIn(issued[0], response.content.decode())
        self.assertIn('X-Request-Id', response)

    def test_django_error_report_does_not_include_authorization(self):
        MiscConfig.objects.filter(key='hcmus_api').update(value='')
        response = self.get('/me')
        self.assert_problem(response, 503)
        request = response.wsgi_request
        self.assertNotIn('HTTP_AUTHORIZATION', request.META)
        self.assertNotIn('Authorization', request.headers)
        report = ExceptionReporter(request, None, None, None).get_traceback_text()
        self.assertNotIn(self.token, report)

    def test_attention_queries_do_not_grow_per_student(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.get('/classes/class-a/attention?limit=1')
        self.assertEqual(response.status_code, 200)
        before = len(queries)
        for index in range(15):
            user = get_user_model().objects.create_user(username='extra' + str(index))
            profile = Profile.objects.create(user=user, language=self.language)
            profile.organizations.add(self.org_a)
        with CaptureQueriesContext(connection) as queries:
            response = self.get('/classes/class-a/attention?limit=1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(queries), before)
        self.assertLess(before, 20)

    def test_export_size_limit(self):
        with patch('hcmus.api.endpoints.MAX_EXPORT_CELLS', 1):
            response = self.get('/classes/class-a/gradebook?format=xlsx')
        self.assertEqual(self.assert_problem(response, 422)['code'], 'EXPORT_TOO_LARGE')
