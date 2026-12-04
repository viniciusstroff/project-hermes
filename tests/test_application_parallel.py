"""Parallel application of task pieces: same target and report as in sequence, failures and resumes."""

import os
import pathlib
import tempfile
import threading
import unittest
from unittest.mock import Mock

from core.adapters.postgres_session import PostgresSession
from core.apply import COMMITTED, CONTINUE, DRY_RUN, ArtifactApplier
from core.apply.execution import PARTIAL, PHASE, TASK
from tests.apply_fakes import FINALIZE, LOAD, PREPARE, SETUP, FakeConnection, FakeServer, make_task_run


def rows(table, numbers):
    return ''.join(f'INSERT INTO {table} VALUES ({number});\n' for number in numbers)


LAYOUT = {
    SETUP: [(None, '-- abertura\n')],
    PREPARE: [(None, 'TRUNCATE courses, people, phones, students, teachers, enrollments;\n')],
    LOAD: [
        (None, '-- CARGA\n'),
        ('courses', rows('courses', range(1, 6)), ['courses']),
        ('students', rows('people', range(1, 21)) + rows('phones', range(1, 21)) + rows('students', range(1, 21)),
         ['people', 'phones', 'students']),
        ('teachers', rows('people', range(101, 111)) + rows('phones', range(101, 111)) + rows('teachers', range(1, 11)),
         ['people', 'phones', 'teachers']),
        ('enrollments', rows('enrollments', range(1, 41)), ['enrollments']),
    ],
    FINALIZE: [(None, "SELECT pg_catalog.setval('courses_id_seq', 5);\n")],
}


class Target:
    """A fake server and the connections the applier opens on it, one per session."""

    def __init__(self, connection_class=None, **options):
        self.server = FakeServer()
        self.options = options
        self.connection_class = connection_class or FakeConnection
        self.connections = []
        self._lock = threading.Lock()

    def open_session(self):
        connection = self.connection_class(server=self.server, **self.options)
        with self._lock:
            self.connections.append(connection)
        return PostgresSession(connection)

    def by_table(self):
        """Committed statements of each table, in commit order: the order a serial id would follow."""

        tables = {}
        for sql in self.server.committed:
            words = sql.split()
            table = words[2] if words[0] == 'INSERT' else words[0]
            tables.setdefault(table, []).append(sql)
        return tables

    def pieces(self):
        return sorted((row[2], row[3]) for row in self.server.pieces)


class ParallelTestCase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.run_dir = make_task_run(self._tmpdir.name, LAYOUT)

    def apply(self, target, workers=4, **options):
        options.setdefault('commit', TASK)
        applier = ArtifactApplier(self.run_dir, target.open_session, workers=workers, **options)
        return applier.apply()

    def errors(self, report):
        return pathlib.Path(report.errors_path).read_text(encoding='utf-8')

    def files(self, report):
        return [{key: value for key, value in entry.items() if key != 'duration_seconds'}
                for entry in report.as_dict()['files']]

    def assert_like_sequential(self, report, target, sequential_report, sequential):
        self.assertEqual(report.result, COMMITTED)
        self.assertEqual(target.by_table(), sequential.by_table())
        self.assertEqual(target.pieces(), sequential.pieces())
        self.assertEqual(self.files(report), self.files(sequential_report))
        self.assertEqual(report.error_count, sequential_report.error_count)
        self.assertEqual(self.errors(report), self.errors(sequential_report))


class ParallelApplicationTest(ParallelTestCase):
    def test_same_target_and_report_as_in_sequence(self):
        sequential = Target()
        sequential_report = self.apply(sequential, workers=1)
        parallel = Target()

        report = self.apply(parallel)

        self.assert_like_sequential(report, parallel, sequential_report, sequential)
        self.assertEqual(report.pieces['committed'], report.pieces['total'])

    def test_pieces_without_conflict_run_at_the_same_time(self):
        enrollments_started = threading.Event()

        class Meeting(FakeConnection):
            """courses goes on only once enrollments started: in sequence, it would wait in vain."""

            def _run(self, sql, params):
                if sql.startswith('INSERT INTO enrollments'):
                    enrollments_started.set()
                if sql.startswith('INSERT INTO courses') and not enrollments_started.wait(5):
                    raise AssertionError('courses e enrollments não rodaram ao mesmo tempo')
                return super()._run(sql, params)

        report = self.apply(Target(connection_class=Meeting))

        self.assertEqual(report.result, COMMITTED)
        self.assertTrue(enrollments_started.is_set())

    def test_tasks_sharing_a_table_keep_the_file_order(self):
        parallel = Target()

        self.apply(parallel)

        people = parallel.by_table()['people']
        self.assertEqual(people[:20], [f'INSERT INTO people VALUES ({number})' for number in range(1, 21)])
        self.assertEqual(people[20:], [f'INSERT INTO people VALUES ({number})' for number in range(101, 111)])

    def test_continue_errors_are_merged_in_file_order(self):
        failures = {'enrollments VALUES (7)': ('falhou', '23505'), 'students VALUES (3)': ('falhou', '23505')}
        sequential = Target(failures=failures)
        sequential_report = self.apply(sequential, workers=1, on_error=CONTINUE)
        parallel = Target(failures=failures)

        report = self.apply(parallel, on_error=CONTINUE)

        self.assert_like_sequential(report, parallel, sequential_report, sequential)
        self.assertEqual(report.error_count, 2)
        errors = self.errors(report)
        self.assertLess(errors.index('students VALUES (3)'), errors.index('enrollments VALUES (7)'))

    def test_last_piece_of_the_application_commits_last(self):
        layout = {name: parts for name, parts in LAYOUT.items() if name != FINALIZE}
        run_dir = make_task_run(os.path.join(self._tmpdir.name, 'sem-final'), layout)
        target = Target()

        report = ArtifactApplier(run_dir, target.open_session, commit=TASK, workers=4).apply()

        self.assertEqual(report.result, COMMITTED)
        last = target.server.pieces[-1]
        self.assertTrue(last[7])
        self.assertEqual(sum(1 for row in target.server.pieces if row[7]), 1)

    def test_workers_need_the_task_unit_and_the_apply(self):
        connect = Mock()
        for options in ({'commit': PHASE}, {'commit': 'single'}, {'mode': DRY_RUN, 'commit': 'single'}):
            with self.subTest(**options), self.assertRaises(ValueError) as raised:
                ArtifactApplier(self.run_dir, connect, workers=4, **options)
            self.assertIn('--commit task', str(raised.exception))
        connect.assert_not_called()


class ParallelFailureTest(ParallelTestCase):
    def test_failure_in_a_group_keeps_the_other_pieces_and_resumes(self):
        clean = Target()
        clean_report = self.apply(clean, workers=1)
        target = Target(failures={'teachers VALUES (4)': ('falhou', '23505')})

        report = self.apply(target)

        self.assertEqual(report.result, PARTIAL)
        self.assertIn(f'{LOAD}, trecho 4 (teachers), comando', report.failure)
        self.assertIn('do trecho, linha', report.failure)
        committed = {task for _, _, task, *_ in [(row[2], row[3], row[4]) for row in target.server.pieces]}
        self.assertIn('enrollments', committed)
        self.assertNotIn('teachers', committed)
        self.assertIn('trecho 4 (teachers)', self.errors(report))

        target.options = {}
        resumed = ArtifactApplier(self.run_dir, target.open_session, workers=4,
                                  resume=os.path.basename(report.directory)).apply()

        self.assert_like_sequential(resumed, target, clean_report, clean)

    def test_interruption_in_a_group_resumes_with_one_worker(self):
        clean = Target()
        clean_report = self.apply(clean, workers=1)
        target = Target(interrupt_on='teachers VALUES (2)')

        applier = ArtifactApplier(self.run_dir, target.open_session, commit=TASK, workers=4)
        with self.assertRaises(KeyboardInterrupt):
            applier.apply()
        self.assertEqual(applier.report.result, PARTIAL)

        target.options = {}
        resumed = ArtifactApplier(self.run_dir, target.open_session,
                                  resume=os.path.basename(applier.report.directory)).apply()

        self.assert_like_sequential(resumed, target, clean_report, clean)

    def test_continue_errors_survive_a_resume(self):
        failures = {'enrollments VALUES (7)': ('falhou', '23505'), 'students VALUES (3)': ('falhou', '23505')}
        clean = Target(failures=failures)
        clean_report = self.apply(clean, workers=1, on_error=CONTINUE)
        target = Target(failures=failures, interrupt_on="setval('courses_id_seq'")

        applier = ArtifactApplier(self.run_dir, target.open_session, commit=TASK, workers=4, on_error=CONTINUE)
        with self.assertRaises(KeyboardInterrupt):
            applier.apply()

        target.options = {'failures': failures}
        resumed = ArtifactApplier(self.run_dir, target.open_session, workers=4,
                                  resume=os.path.basename(applier.report.directory)).apply()

        self.assert_like_sequential(resumed, target, clean_report, clean)


if __name__ == '__main__':
    unittest.main()
