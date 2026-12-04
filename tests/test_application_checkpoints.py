"""Applications that commit by piece: progress on the target, partial results and incomplete applications."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from core.application import CapabilityError
from core.apply import APPLY, COMMITTED, CONTINUE, DRY_RUN, FAILED, ROLLED_BACK, ArtifactApplier
from core.apply.execution import PARTIAL, PHASE, TASK
from core.apply.progress import PROGRESS_FILE, ApplicationProgress, ApplicationResumeError, lock_directory, unlock
from tests.apply_fakes import (
    COPY,
    FINALIZE,
    LOAD,
    PREPARE,
    SETUP,
    FakeConnection,
    FakeServer,
    make_run,
    make_task_run,
    session_of,
)

LAYOUT = {
    SETUP: [(None, '-- abertura\n')],
    PREPARE: [(None, 'TRUNCATE a;\n')],
    COPY: [
        ('copy:a', "SELECT pg_catalog.set_config('search_path', '', false);\nINSERT INTO public.a VALUES (1);\n"),
        ('copy:holidays', 'INSERT INTO public.holidays VALUES (1);\n'),
    ],
    LOAD: [
        (None, '-- CURSOS\n'),
        ('courses', 'INSERT INTO courses VALUES (1);\nINSERT INTO courses VALUES (2);\n'),
        (None, '-- ALUNOS\n'),
        ('students', 'INSERT INTO students VALUES (1);\nINSERT INTO students VALUES (2);\n'),
        ('teachers', 'INSERT INTO teachers VALUES (1);\n'),
    ],
    FINALIZE: [(None, "SELECT pg_catalog.setval('a_f_id_seq', 1);\n")],
}

# Pieces of LAYOUT in plan order.
PIECES = [
    (SETUP, 1), (PREPARE, 1), (COPY, 1), (COPY, 2),
    (LOAD, 1), (LOAD, 2), (LOAD, 3), (LOAD, 4), (LOAD, 5),
    (FINALIZE, 1),
]

DATA = [
    'TRUNCATE a',
    "SELECT pg_catalog.set_config('search_path', '', false)",
    'INSERT INTO public.a VALUES (1)',
    'INSERT INTO public.holidays VALUES (1)',
    'INSERT INTO courses VALUES (1)',
    'INSERT INTO courses VALUES (2)',
    'INSERT INTO students VALUES (1)',
    'INSERT INTO students VALUES (2)',
    'INSERT INTO teachers VALUES (1)',
    "SELECT pg_catalog.setval('a_f_id_seq', 1)",
]


class PieceTestCase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmpdir = self._tmpdir.name
        self.server = FakeServer()

    def run_dir(self, layout=LAYOUT):
        if not hasattr(self, '_run_dir'):
            self._run_dir = make_task_run(self.tmpdir, layout)
        return self._run_dir

    def connection(self, **options):
        return FakeConnection(server=self.server, **options)

    def apply(self, connection=None, **options):
        connection = connection or self.connection()
        options.setdefault('commit', TASK)
        applier = ArtifactApplier(self.run_dir(), session_of(connection), **options)
        return applier.apply(), connection


class PieceCommitTest(PieceTestCase):
    def test_each_piece_commits_with_its_progress(self):
        report, connection = self.apply()

        self.assertEqual(report.result, COMMITTED)
        self.assertEqual(self.server.committed, DATA)
        rows = connection.piece_rows()
        self.assertEqual([(row['artefato'], row['trecho']) for row in rows], PIECES)
        self.assertEqual([row['ultimo'] for row in rows], [False] * 9 + [True])
        self.assertEqual(rows[5]['tarefa'], 'courses')
        self.assertIsNone(rows[4]['tarefa'])
        self.assertEqual({row['aplicacao'] for row in rows}, {report.application})
        self.assertTrue(report.application.startswith('Acme/20261124-100000/'))
        self.assertEqual(rows[0]['impressao']['commit'], TASK)

        # Each progress record comes right before the commit of its piece.
        log = connection.log
        commits = [index for index, sql in enumerate(log) if sql == '<commit>']
        records = [index for index, sql in enumerate(log) if sql.startswith('INSERT INTO hermes.aplicacao_trechos')]
        self.assertEqual(len(records), 10)
        self.assertEqual([index + 1 for index in records], commits[1:])

    def test_report_and_mirror(self):
        report, _ = self.apply()

        saved = json.loads(open(report.report_path, encoding='utf-8').read())
        self.assertEqual(saved['commit'], TASK)
        self.assertEqual(saved['application'], report.application)
        self.assertEqual(saved['pieces']['total'], 10)
        self.assertEqual(saved['pieces']['committed'], 10)
        self.assertEqual(saved['pieces']['last'], {'file': FINALIZE, 'piece': 1, 'task': None})
        self.assertEqual(len(saved['attempts']), 1)
        self.assertEqual(saved['attempts'][0]['result'], COMMITTED)

        mirror = json.loads(open(os.path.join(report.directory, PROGRESS_FILE), encoding='utf-8').read())
        self.assertEqual(mirror['status'], COMMITTED)
        self.assertEqual(len(mirror['pieces']), 10)

    def test_position_and_counters_of_a_piece(self):
        _, connection = self.apply()
        rows = {(row['artefato'], row['trecho']): row for row in connection.piece_rows()}

        # The numbers of the piece alone: two commands on two lines.
        students = rows[(LOAD, 4)]
        self.assertEqual(students['posicao']['commands'], 2)
        self.assertEqual(students['posicao']['lines'], 2)
        self.assertEqual(students['contadores']['executed'], 2)
        self.assertEqual(students['erros'], [])
        self.assertEqual(sum(row['contadores']['executed'] for row in rows.values() if row['artefato'] == LOAD), 5)
        self.assertEqual(students['inicio'], len('-- CURSOS\n'.encode()) + len(LAYOUT[LOAD][1][1]) + len('-- ALUNOS\n'))

    def test_session_state_in_the_middle_and_at_the_end_of_an_artifact(self):
        _, connection = self.apply()
        rows = {(row['artefato'], row['trecho']): row for row in connection.piece_rows()}

        self.assertEqual(rows[(COPY, 1)]['estado']['settings'], [['search_path', '']])
        # The last piece of an artifact records the state after RESET ALL.
        self.assertEqual(rows[(COPY, 2)]['estado']['settings'], [])

    def test_commit_by_phase(self):
        report, connection = self.apply(commit=PHASE)

        self.assertEqual(report.result, COMMITTED)
        self.assertEqual(
            [(row['artefato'], row['trecho']) for row in connection.piece_rows()],
            [(SETUP, 1), (PREPARE, 1), (COPY, 1), (LOAD, 1), (FINALIZE, 1)],
        )

    def test_failure_keeps_the_committed_pieces(self):
        connection = self.connection(failures={'students VALUES (2)': ('falhou', '23505')})

        report, _ = self.apply(connection)

        self.assertEqual(report.result, PARTIAL)
        # Numbered across pieces, as in the whole artifact.
        self.assertIn(f'{LOAD}, comando 4, linha 6', report.failure)
        self.assertEqual(self.server.committed, DATA[:6])
        # Seven pieces before students: setup, prepare, two copies, comments, courses and comments.
        self.assertEqual(len(self.server.pieces), 7)
        self.assertEqual(report.pieces['committed'], 7)
        self.assertEqual(report.pieces['last'], {'file': LOAD, 'piece': 3, 'task': None})
        mirror = json.loads(open(os.path.join(report.directory, PROGRESS_FILE), encoding='utf-8').read())
        self.assertEqual(mirror['status'], PARTIAL)

    def test_failure_in_the_first_piece_is_failed(self):
        run_dir = make_task_run(os.path.join(self.tmpdir, 'outra'), {
            PREPARE: [(None, 'TRUNCATE a;\n')],
            LOAD: [('courses', 'INSERT INTO courses VALUES (1);\n')],
        })
        connection = self.connection(failures={'TRUNCATE a': ('sem permissão', '42501')})

        report = ArtifactApplier(run_dir, session_of(connection), commit=TASK).apply()

        self.assertEqual(report.result, FAILED)
        self.assertEqual(self.server.pieces, [])

    def test_failure_after_a_piece_without_commands_is_partial(self):
        # The setup piece has only a comment: it is committed before TRUNCATE fails.
        connection = self.connection(failures={'TRUNCATE a': ('sem permissão', '42501')})

        report, _ = self.apply(connection)

        self.assertEqual(report.result, PARTIAL)
        self.assertEqual(len(self.server.pieces), 1)

    def test_interruption_writes_a_partial_report(self):
        connection = self.connection(interrupt_on='teachers')

        applier = ArtifactApplier(self.run_dir(), session_of(connection), commit=TASK)
        with self.assertRaises(KeyboardInterrupt):
            applier.apply()

        self.assertEqual(applier.report.result, PARTIAL)
        self.assertEqual(applier.report.failure, 'aplicação interrompida')
        self.assertTrue(os.path.exists(applier.report.report_path))

    def test_continue_releases_the_batch_before_committing(self):
        connection = self.connection(failures={'students VALUES (2)': ('falhou', '23505')})

        report, _ = self.apply(connection, on_error=CONTINUE)

        self.assertEqual(report.result, COMMITTED)
        self.assertEqual(report.error_count, 1)
        log = connection.log
        # The record of courses, a piece with commands in the middle of an artifact.
        record = next(
            index for index, (sql, params) in enumerate(zip(log, connection.params))
            if sql.startswith('INSERT INTO hermes.aplicacao_trechos') and params[2:4] == (LOAD, 2)
        )
        self.assertEqual(log[record - 2], 'RELEASE SAVEPOINT hermes_lote')
        self.assertIn('pg_settings', log[record - 1])
        self.assertEqual(log[record + 1], '<commit>')

    def test_dry_run_accepts_only_single(self):
        connect = Mock()

        with self.assertRaises(ValueError) as raised:
            ArtifactApplier(self.run_dir(), connect, mode=DRY_RUN, commit=TASK)

        self.assertIn('single', str(raised.exception))
        connect.assert_not_called()

    def test_target_without_progress_is_refused_before_connecting(self):
        run_dir = make_run(self.tmpdir, target='tests.test_apply_applier:SavepointlessTarget')
        connect = Mock()

        with self.assertRaises(CapabilityError) as raised:
            ArtifactApplier(run_dir, connect, commit=PHASE)

        self.assertIn('registro de progresso', str(raised.exception))
        connect.assert_not_called()

    def test_plan_fallback_is_reported(self):
        os.remove(os.path.join(self.run_dir(), 'checkpoint.json'))

        report, connection = self.apply()

        self.assertEqual(report.result, COMMITTED)
        self.assertEqual(len(connection.piece_rows()), 5)
        self.assertEqual(len(report.notes), 5)
        self.assertIn('checkpoint.json', report.notes[0])


class IncompleteApplicationTest(PieceTestCase):
    def leave_partial(self):
        connection = self.connection(failures={'students VALUES (2)': ('falhou', '23505')})
        report, _ = self.apply(connection)
        self.assertEqual(report.result, PARTIAL)
        return report

    def test_new_application_is_refused_in_any_unit(self):
        partial = self.leave_partial()
        committed = list(self.server.committed)

        for options in ({'commit': TASK}, {'commit': 'single'}, {'commit': 'single', 'mode': DRY_RUN}):
            with self.subTest(**options):
                report, connection = self.apply(**options)
                self.assertEqual(report.result, FAILED)
                self.assertIn(partial.application, report.failure)
                self.assertIn(f'--resume {os.path.basename(partial.directory)}', report.failure)
                self.assertIn('--discard-incomplete', report.failure)
                self.assertNotIn('TRUNCATE a', connection.statements())
        self.assertEqual(self.server.committed, committed)

    def test_discard_and_apply(self):
        partial = self.leave_partial()

        report, _ = self.apply(discard_incomplete=True)

        self.assertEqual(report.result, COMMITTED)
        self.assertEqual(self.server.discarded, {partial.application: report.application})
        self.assertIn(f'aplicação incompleta descartada: {partial.application}', report.notes)

        # The next application finds nothing incomplete.
        again, _ = self.apply(commit='single')
        self.assertEqual(again.result, COMMITTED)

    def test_discard_in_a_dry_run_is_rolled_back(self):
        self.leave_partial()

        report, _ = self.apply(commit='single', mode=DRY_RUN, discard_incomplete=True)

        self.assertEqual(report.result, ROLLED_BACK)
        self.assertEqual(self.server.discarded, {})

    def test_target_without_control_place_has_nothing_incomplete(self):
        report, connection = self.apply(commit='single')

        self.assertEqual(report.result, COMMITTED)
        self.assertIsNone(report.pieces)
        self.assertFalse(self.server.schema)
        self.assertFalse(any(sql.startswith('CREATE') for sql in connection.log))



class ResumeTest(PieceTestCase):
    """A resumed application ends with the target and the report of a clean application."""

    def clean(self):
        """Target, counters and errors of a clean application on another server."""

        server = FakeServer()
        report = ArtifactApplier(self.run_dir(), session_of(FakeConnection(server=server)), commit=TASK).apply()
        return server, report

    def files(self, report):
        return [{key: value for key, value in entry.items() if key != 'duration_seconds'}
                for entry in report.as_dict()['files']]

    def errors_text(self, report):
        with open(report.errors_path, encoding='utf-8') as errors:
            return errors.read()

    def resume(self, report, connection=None, **options):
        connection = connection or self.connection()
        applier = ArtifactApplier(
            self.run_dir(), session_of(connection), resume=os.path.basename(report.directory), **options,
        )
        return applier.apply(), connection

    def assert_like_clean(self, resumed, clean_server, clean_report):
        self.assertEqual(resumed.result, COMMITTED)
        self.assertEqual(self.server.committed, clean_server.committed)
        self.assertEqual(len(self.server.pieces), len(clean_server.pieces))
        self.assertEqual(self.files(resumed), self.files(clean_report))
        self.assertEqual(resumed.error_count, clean_report.error_count)
        self.assertEqual(self.errors_text(resumed), self.errors_text(clean_report))

    def test_interrupted_at_each_command(self):
        clean_server, clean_report = self.clean()

        for fragment in DATA:
            with self.subTest(fragment=fragment):
                self.server = FakeServer()
                applier = ArtifactApplier(
                    self.run_dir(), session_of(self.connection(interrupt_on=fragment)), commit=TASK,
                )
                with self.assertRaises(KeyboardInterrupt):
                    applier.apply()
                self.assertEqual(applier.report.result, PARTIAL)

                resumed, _ = self.resume(applier.report)

                self.assert_like_clean(resumed, clean_server, clean_report)
                self.assertEqual([attempt['result'] for attempt in resumed.attempts], [PARTIAL, COMMITTED])
                self.assertEqual(resumed.pieces['committed'], 10)

    def test_interrupted_before_each_commit(self):
        clean_server, clean_report = self.clean()

        # The setup piece is the first record: without it nothing is on the target.
        for record in range(2, 11):
            with self.subTest(record=record):
                self.server = FakeServer()
                connection = self.connection(interrupt_on='INSERT INTO hermes.aplicacao_trechos', interrupt_at=record)
                applier = ArtifactApplier(self.run_dir(), session_of(connection), commit=TASK)
                with self.assertRaises(KeyboardInterrupt):
                    applier.apply()
                self.assertEqual(len(self.server.pieces), record - 1)

                resumed, _ = self.resume(applier.report)

                self.assert_like_clean(resumed, clean_server, clean_report)

    def test_interrupted_between_commit_and_mirror(self):
        clean_server, clean_report = self.clean()
        confirm = ApplicationProgress.confirm
        calls = []

        def crash_on_fourth(progress, record):
            calls.append(record)
            if len(calls) == 4:
                raise KeyboardInterrupt
            confirm(progress, record)

        applier = ArtifactApplier(self.run_dir(), session_of(self.connection()), commit=TASK)
        with patch.object(ApplicationProgress, 'confirm', crash_on_fourth), self.assertRaises(KeyboardInterrupt):
            applier.apply()
        self.assertEqual(len(self.server.pieces), 4)
        mirror = json.loads(open(os.path.join(applier.report.directory, PROGRESS_FILE), encoding='utf-8').read())
        self.assertEqual(len(mirror['pieces']), 3)

        messages = []
        resumed = ArtifactApplier(
            self.run_dir(), session_of(self.connection()), resume=os.path.basename(applier.report.directory),
            log=messages.append,
        ).apply()

        self.assert_like_clean(resumed, clean_server, clean_report)
        self.assertTrue(any('progresso.json não registrou' in message for message in messages))

    def test_target_finished_and_mirror_behind(self):
        confirm = ApplicationProgress.confirm

        def crash_on_last(progress, record):
            if record.last:
                raise KeyboardInterrupt
            confirm(progress, record)

        applier = ArtifactApplier(self.run_dir(), session_of(self.connection()), commit=TASK)
        with patch.object(ApplicationProgress, 'confirm', crash_on_last), self.assertRaises(KeyboardInterrupt):
            applier.apply()
        committed = list(self.server.committed)

        resumed, connection = self.resume(applier.report)

        self.assertEqual(resumed.result, COMMITTED)
        self.assertEqual(self.server.committed, committed)
        self.assertEqual(connection.statements(), ['<rollback>'])
        mirror = json.loads(open(os.path.join(resumed.directory, PROGRESS_FILE), encoding='utf-8').read())
        self.assertEqual(mirror['status'], COMMITTED)
        self.assertEqual(len(mirror['pieces']), 10)

    def test_failure_fixed_then_resumed(self):
        clean_server, clean_report = self.clean()
        failing = self.connection(failures={'students VALUES (2)': ('falhou', '23505')})
        report, _ = self.apply(failing)
        self.assertEqual(report.result, PARTIAL)
        self.assertIn('falhou', self.errors_text(report))

        resumed, _ = self.resume(report)

        # The error of the rolled back piece left erros.txt.
        self.assert_like_clean(resumed, clean_server, clean_report)
        saved = json.loads(open(resumed.report_path, encoding='utf-8').read())
        self.assertEqual(len(saved['attempts']), 2)
        self.assertEqual(saved['pieces']['committed'], 10)

    def test_continue_policy_keeps_the_errors_of_confirmed_pieces(self):
        failures = {'courses VALUES (2)': ('falhou', '23505')}
        clean_server = FakeServer()
        clean_report = ArtifactApplier(
            self.run_dir(), session_of(FakeConnection(server=clean_server, failures=failures)), commit=TASK,
            on_error=CONTINUE,
        ).apply()
        self.assertEqual(clean_report.error_count, 1)

        applier = ArtifactApplier(
            self.run_dir(), session_of(self.connection(failures=failures, interrupt_on='teachers')), commit=TASK,
            on_error=CONTINUE,
        )
        with self.assertRaises(KeyboardInterrupt):
            applier.apply()

        resumed, _ = self.resume(applier.report, self.connection(failures=failures))

        self.assert_like_clean(resumed, clean_server, clean_report)

    def test_session_state_is_restored_before_the_first_command(self):
        applier = ArtifactApplier(
            self.run_dir(), session_of(self.connection(interrupt_on='public.holidays')), commit=TASK,
        )
        with self.assertRaises(KeyboardInterrupt):
            applier.apply()

        resumed, connection = self.resume(applier.report)

        self.assertEqual(resumed.result, COMMITTED)
        restore = connection.log.index('SELECT pg_catalog.set_config(%s, %s, false)')
        first_command = connection.log.index('INSERT INTO public.holidays VALUES (1)')
        self.assertLess(restore, first_command)
        self.assertEqual(connection.params[restore], ('search_path', ''))

    def test_missing_folder_is_rebuilt_from_the_target(self):
        clean_server, clean_report = self.clean()
        failing = self.connection(failures={'students VALUES (2)': ('falhou', '23505')})
        report, _ = self.apply(failing)
        shutil.rmtree(report.directory)

        resumed, _ = self.resume(report)

        self.assertEqual(resumed.result, COMMITTED)
        self.assertEqual(self.server.committed, clean_server.committed)
        self.assertEqual(resumed.commit, TASK)
        self.assertTrue(any('não existia' in note for note in resumed.notes))
        self.assertEqual(self.files(resumed), self.files(clean_report))


class ResumeRefusalTest(PieceTestCase):
    def partial(self):
        report, _ = self.apply(self.connection(failures={'students VALUES (2)': ('falhou', '23505')}))
        self.assertEqual(report.result, PARTIAL)
        return os.path.basename(report.directory)

    def test_finished_application(self):
        report, _ = self.apply()

        with self.assertRaises(ApplicationResumeError) as raised:
            ArtifactApplier(self.run_dir(), Mock(), resume=os.path.basename(report.directory))
        self.assertIn('já terminou', str(raised.exception))

    def test_changed_artifact(self):
        folder = self.partial()
        with open(os.path.join(self.run_dir(), 'comandos', FINALIZE), 'a', encoding='utf-8') as artifact:
            artifact.write('-- editado\n')
        connect = Mock()

        with self.assertRaises(ApplicationResumeError) as raised:
            ArtifactApplier(self.run_dir(), connect, resume=folder)

        self.assertIn(FINALIZE, str(raised.exception))
        connect.assert_not_called()

    def test_different_commit_unit_or_policy(self):
        folder = self.partial()

        for options, expected in (({'commit': PHASE}, 'unidade de commit task'), ({'on_error': CONTINUE}, 'stop')):
            with self.subTest(**options), self.assertRaises(ApplicationResumeError) as raised:
                ArtifactApplier(self.run_dir(), Mock(), resume=folder, **options)
            self.assertIn(expected, str(raised.exception))

    def test_same_settings_given_again(self):
        folder = self.partial()

        report = ArtifactApplier(
            self.run_dir(), session_of(self.connection()), resume=folder, commit=TASK, on_error='stop',
        ).apply()

        self.assertEqual(report.result, COMMITTED)

    def test_target_without_the_pieces(self):
        folder = self.partial()
        self.server = FakeServer(control=True)

        report = ArtifactApplier(self.run_dir(), session_of(self.connection()), resume=folder).apply()

        self.assertEqual(report.result, FAILED)
        self.assertIn('não tem trecho confirmado', report.failure)
        self.assertEqual(self.server.committed, [])

    def test_mirror_ahead_of_the_target(self):
        folder = self.partial()
        self.server.pieces.pop()

        report = ArtifactApplier(self.run_dir(), session_of(self.connection()), resume=folder).apply()

        self.assertEqual(report.result, PARTIAL)
        self.assertIn('que o destino não tem', report.failure)

    def test_discarded_application(self):
        folder = self.partial()
        self.apply(discard_incomplete=True)

        report = ArtifactApplier(self.run_dir(), session_of(self.connection()), resume=folder).apply()

        self.assertEqual(report.result, PARTIAL)
        self.assertIn('foi descartada', report.failure)

    def test_folder_in_use(self):
        folder = self.partial()
        handle = lock_directory(os.path.join(self.run_dir(), 'aplicacoes', folder))
        self.addCleanup(unlock, handle)
        connect = Mock()

        with self.assertRaises(ApplicationResumeError) as raised:
            ArtifactApplier(self.run_dir(), connect, resume=folder).apply()

        self.assertIn('em uso', str(raised.exception))
        connect.assert_not_called()

    def test_invalid_combinations(self):
        folder = self.partial()

        for options in ({'mode': DRY_RUN}, {'discard_incomplete': True}, {'commit': 'single'}):
            with self.subTest(**options), self.assertRaises(ValueError):
                ArtifactApplier(self.run_dir(), Mock(), resume=folder, **options)
        with self.assertRaises(ApplicationResumeError):
            ArtifactApplier(self.run_dir(), Mock(), resume='../fora')


if __name__ == '__main__':
    unittest.main()
