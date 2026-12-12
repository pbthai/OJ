"""Contest gắn với lớp qua thí sinh; hồi quy cho d9901ecc0."""
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from hcmus.api.models import ApiKey
from hcmus.services.api_access import Access
from hcmus.tests import test_api
from judge.models import Contest, ContestParticipation, ContestProblem


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
                   PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class ClassContestTests(TestCase):
    make_submission = classmethod(test_api.APITests.make_submission.__func__)
    get = test_api.APITests.get
    assert_problem = test_api.APITests.assert_problem
    setUp = test_api.APITests.setUp

    @classmethod
    def setUpTestData(cls):
        test_api.APITests.setUpTestData.__func__(cls)
        permission = Permission.objects.get(codename='edit_own_contest')
        for user in (cls.teacher_a, cls.teacher_b):
            user.user_permissions.add(permission)
        Contest.objects.update(organization=None, is_private=True,
                               scoreboard_visibility=Contest.SCOREBOARD_VISIBLE)
        for contest, author in ((cls.contest_a, cls.teacher_a_profile),
                                (cls.contest_b, cls.teacher_b_profile),
                                (cls.late_contest, cls.teacher_a_profile)):
            contest.refresh_from_db()
            contest.authors.add(author)
        cls.contest_a.private_contestants.add(cls.a_profile, cls.both_profile)
        cls.contest_b.private_contestants.add(cls.b_profile, cls.both_profile)
        # Later has no private contestants: only LIVE participation links it to A.
        ContestParticipation.objects.create(contest=cls.late_contest, user=cls.a_profile,
                                            virtual=ContestParticipation.LIVE, score=40)
        cls.limited_key, cls.limited_token = ApiKey.issue(
            cls.teacher_a, 'Only class A', ['read', 'export'], organizations=[cls.org_a])

    def new_contest(self, key, students=()):
        contest = Contest.objects.create(key=key, name=key, is_visible=True, is_private=True,
                                         start_time=self.contest_a.start_time, end_time=self.contest_a.end_time,
                                         scoreboard_visibility=Contest.SCOREBOARD_VISIBLE)
        contest.authors.add(self.teacher_a_profile)
        contest.private_contestants.add(*students)
        ContestProblem.objects.create(contest=contest, problem=self.problem_a, points=100, order=0)
        return contest

    def test_private_and_live_contests_populate_gradebook_matrix_progress(self):
        # A private grant alone suffices, even before anyone has participated.
        granted = self.new_contest('granted-only', [self.a_profile])
        expected = {'contest-a', 'later', granted.key}
        for token in (self.token, self.limited_token):
            with self.subTest(limited=token == self.limited_token):
                book = self.get('/classes/class-a/gradebook', token=token).json()
                self.assertEqual({c['key'] for c in book['contests']}, expected)
                self.assertEqual(next(row for row in book['items'] if row['username'] == 'a')['scores']['later'], 40)
                matrix = self.get('/classes/class-a/matrix', token=token).json()
                self.assertEqual({column['contest'] for column in matrix['columns']}, expected)
                progress = self.get('/classes/class-a/students/a', token=token).json()
                self.assertEqual({c['key'] for c in progress['contests']}, expected)
                self.assertEqual(progress['total_score'], 110)

    def test_limited_key_and_class_filters_use_student_links(self):
        for token in (self.token, self.limited_token):
            with self.subTest(limited=token == self.limited_token):
                rows = self.get('/contests?class=class-a', token=token).json()['items']
                self.assertEqual({c['key'] for c in rows}, {'contest-a', 'later'})
                self.assertEqual(self.get('/contests/contest-a', token=token).status_code, 200)
                self.assertEqual(self.get('/contests/later', token=token).status_code, 200)
                for query in ('class=class-a', 'class=class-a&contest=contest-a'):
                    response = self.get('/submissions?' + query, token=token)
                    self.assertEqual(response.status_code, 200)
                    ids = {row['id'] for row in response.json()['items']}
                    self.assertIn(self.sub_a.pk, ids)
                    self.assertNotIn(self.sub_b.pk, ids)
        self.assertEqual({row['key'] for row in self.get('/contests', token=self.limited_token).json()['items']},
                         {'contest-a', 'later'})

    def test_class_count_attention_and_used_problems_use_student_links(self):
        self.assertEqual(self.get('/classes/class-a').json()['contest_count'], 2)
        classes = self.get('/classes').json()['items']
        self.assertEqual(next(row for row in classes if row['slug'] == 'class-a')['contest_count'], 2)
        response = self.get('/problems?used_in_class=class-a')
        self.assertEqual([row['code'] for row in response.json()['items']], ['problem-a'])
        attention = {row['username']: row for row in self.get('/classes/class-a/attention').json()['items']}
        self.assertEqual(attention['absent']['missed_contests'], 2)
        self.assertEqual(attention['a']['total_score'], 110)

    def test_shared_student_needs_edit_permission_to_link_other_class(self):
        # B can view A's private contest on the web, but cannot edit it.
        self.contest_a.private_contestants.add(self.teacher_b_profile)
        self.assertTrue(Contest.get_visible_contests(self.teacher_b).filter(pk=self.contest_a.pk).exists())
        self.assertFalse(self.contest_a.is_editable_by(self.teacher_b))
        rows = self.get('/contests?class=class-b', token=self.token_b).json()['items']
        self.assertEqual({row['key'] for row in rows}, {'contest-b'})
        self.assert_problem(self.get('/contests/contest-a', token=self.token_b), 404)
        self.assert_problem(self.get(f'/submissions/{self.sub_a.pk}', token=self.token_b), 404)
        book = self.get('/classes/class-b/gradebook', token=self.token_b).json()
        self.assertEqual({row['key'] for row in book['contests']}, {'contest-b'})

    def test_editable_without_students_and_admin_only_do_not_link_class(self):
        for contest in (self.new_contest('no-members', [self.b_profile]),
                        self.new_contest('admin-only', [self.teacher_a_profile]),
                        self.new_contest('virtual-only')):
            ContestParticipation.objects.create(contest=contest, user=self.teacher_a_profile,
                                                virtual=ContestParticipation.LIVE)
            ContestParticipation.objects.create(contest=contest, user=self.a_profile, virtual=1)
            self.assertEqual(self.get('/contests/' + contest.key).status_code, 200)
            self.assert_problem(self.get('/contests/' + contest.key, token=self.limited_token), 404)
        book = self.get('/classes/class-a/gradebook').json()
        self.assertEqual({c['key'] for c in book['contests']}, {'contest-a', 'later'})

    def test_membership_and_admin_exclusion_are_current_and_per_class(self):
        self.org_b.admins.add(self.teacher_a_profile)
        self.org_a.admins.add(self.both_profile)
        contest = self.new_contest('shared-admin', [self.both_profile])
        # Admin of A, but still a student of B: the union must retain B's link.
        book = self.get('/classes/class-a/gradebook?also=class-b').json()
        self.assertIn(contest.key, {c['key'] for c in book['contests']})
        book = self.get('/classes/class-a/gradebook').json()
        self.assertNotIn(contest.key, {c['key'] for c in book['contests']})
        self.both_profile.organizations.remove(self.org_b)
        book = self.get('/classes/class-a/gradebook?also=class-b').json()
        self.assertNotIn(contest.key, {c['key'] for c in book['contests']})

    def test_explicit_classes_stay_inside_key_scope(self):
        self.org_b.admins.add(self.teacher_a_profile)
        self.contest_b.authors.add(self.teacher_a_profile)
        self.assertEqual(set(Access(self.limited_key).contests().values_list('key', flat=True)),
                         {'contest-a', 'later', 'contest-b'})
        # Shared student links contest B to A too, but explicitly selecting B
        # must not escape a key limited to A, even for an internal caller.
        self.assertFalse(Access(self.limited_key).contests([self.org_b]).exists())
        self.assert_problem(self.get('/contests?class=class-b', token=self.limited_token), 404)

    def test_default_gradebook_query_count_is_constant(self):
        path = '/classes/class-a/gradebook'
        self.get(path)  # Warm permissions/cache and the per-minute key usage update.
        with CaptureQueriesContext(connection) as queries:
            response = self.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['contests']), 2)
        for index in range(8):
            self.new_contest('more-' + str(index), [self.a_profile, self.both_profile])
        with self.assertNumQueries(len(queries)):
            response = self.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['contests']), 10)
        self.assertTrue(all(c['max_score'] == 100 for c in response.json()['contests'] if c['key'] != 'later'))
