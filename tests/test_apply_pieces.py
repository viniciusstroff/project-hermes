import json
import os
import tempfile
import unittest

from core.application import ArtifactReadError
from core.adapters.postgres_session import PostgresSession
from core.apply.execution import PHASE, SINGLE, TASK, CountedLines
from core.apply.pieces import (
    ARTIFACT,
    BETWEEN,
    TASK_PIECE,
    Group,
    plan_pieces,
    plan_steps,
    read_range,
    scan_artifact,
    unknown_writes,
)
from core.apply.run import GeneratedRun
from tests.apply_fakes import COPY, FINALIZE, LOAD, PREPARE, SETUP, FakeConnection, make_task_run


class ReadRangeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, data: bytes) -> str:
        path = os.path.join(self.tmp.name, 'artefato.sql')
        with open(path, 'wb') as artifact:
            artifact.write(data)
        return path

    def lines(self, path, start, end):
        with read_range(path, start, end) as text:
            return list(text)

    def test_whole_file_keeps_line_endings(self):
        data = 'um;\r\ndois\rtrês;\nquatro'.encode('utf-8')
        path = self.write(data)

        self.assertEqual(self.lines(path, 0, len(data)), ['um;\r\n', 'dois\r', 'três;\n', 'quatro'])

    def test_range_in_the_middle(self):
        first = 'SELECT 1;\n'.encode('utf-8')
        middle = "INSERT INTO t VALUES ('ação');\r\n".encode('utf-8')
        path = self.write(first + middle + b'SELECT 3;\n')

        self.assertEqual(
            self.lines(path, len(first), len(first) + len(middle)),
            ["INSERT INTO t VALUES ('ação');\r\n"],
        )

    def test_empty_range(self):
        path = self.write(b'SELECT 1;\n')

        self.assertEqual(self.lines(path, 4, 4), [])

    def test_file_shorter_than_the_range(self):
        path = self.write(b'SELECT 1;\n')

        with self.assertRaises(ArtifactReadError) as raised:
            self.lines(path, 0, 50)
        self.assertIn('byte 50', str(raised.exception))

    def test_invalid_range(self):
        path = self.write(b'SELECT 1;\n')

        with self.assertRaises(ValueError):
            self.lines(path, 5, 2)

    def test_same_lines_as_the_whole_file_read_in_pieces(self):
        data = 'a;\r\nb;\n\rc;\nd'.encode('utf-8')
        path = self.write(data)
        with open(path, encoding='utf-8', newline='') as whole:
            expected = list(whole)

        # Boundaries after complete line breaks.
        cuts = [0, 4, 7, 8, len(data)]
        pieces = []
        for start, end in zip(cuts, cuts[1:]):
            pieces.extend(self.lines(path, start, end))

        self.assertEqual(pieces, expected)


LAYOUT = {
    SETUP: [(None, '-- abertura\n')],
    PREPARE: [(None, 'TRUNCATE a;\n')],
    COPY: [
        ('copy:holidays', "SELECT pg_catalog.set_config('search_path', '', false);\nINSERT INTO public.a VALUES (1);\n"),
    ],
    LOAD: [
        (None, '-- CURSOS\n'),
        ('courses', "INSERT INTO b VALUES (1, 'ação');\r\nINSERT INTO b VALUES (2, 'b');\n"),
        (None, '-- ALUNOS\n'),
        ('students', 'INSERT INTO c VALUES (1);\n'),
        ('teachers', 'INSERT INTO d VALUES (1);\n'),
        (None, '-- fim\n'),
    ],
    FINALIZE: [(None, "SELECT pg_catalog.setval('a_f_id_seq', 1);\n")],
}


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_of(self, layout=LAYOUT, **options):
        return GeneratedRun.load(make_task_run(self.tmp.name, layout, **options))

    def summary(self, plan, file):
        return [(piece.kind, piece.task, piece.last_in_file) for piece in plan.of(file)]

    def test_task_plan_follows_the_marks(self):
        plan = plan_pieces(self.run_of(), TASK)

        self.assertEqual(self.summary(plan, PREPARE), [(ARTIFACT, None, True)])
        self.assertEqual(self.summary(plan, COPY), [(TASK_PIECE, 'copy:holidays', True)])
        self.assertEqual(self.summary(plan, LOAD), [
            (BETWEEN, None, False),
            (TASK_PIECE, 'courses', False),
            (BETWEEN, None, False),
            (TASK_PIECE, 'students', False),
            (TASK_PIECE, 'teachers', False),
            (BETWEEN, None, True),
        ])
        self.assertEqual([piece.index for piece in plan.of(LOAD)], [1, 2, 3, 4, 5, 6])
        self.assertEqual(plan.notes, ())

    def test_pieces_cover_every_byte(self):
        run = self.run_of()
        plan = plan_pieces(run, TASK)

        for artifact in run.artifacts:
            pieces = plan.of(artifact.name)
            with self.subTest(artifact=artifact.name):
                self.assertEqual(pieces[0].start, 0)
                self.assertEqual(pieces[-1].end, os.path.getsize(artifact.path))
                for previous, following in zip(pieces, pieces[1:]):
                    self.assertEqual(previous.end, following.start)

    def test_pieces_read_the_same_commands_as_the_whole_artifact(self):
        run = self.run_of()
        plan = plan_pieces(run, TASK)
        artifact = next(artifact for artifact in run.artifacts if artifact.name == LOAD)

        whole_session = begun_session()
        with open(artifact.path, encoding='utf-8', newline='') as lines:
            whole = list(whole_session.commands(lines, dry_run=False))

        piece_session = begun_session()
        by_pieces = []
        line = 1
        for piece in plan.of(LOAD):
            with read_range(artifact.path, piece.start, piece.end) as text:
                counted = CountedLines(text)
                by_pieces.extend(piece_session.commands(counted, dry_run=False, first_line=line))
            line += counted.count

        self.assertEqual(by_pieces, whole)

    def test_single_and_phase_have_one_piece_per_artifact(self):
        run = self.run_of()

        for commit in (SINGLE, PHASE):
            plan = plan_pieces(run, commit)
            with self.subTest(commit=commit):
                self.assertEqual(len(plan.pieces), len(run.artifacts))
                self.assertTrue(all(piece.kind == ARTIFACT and piece.last_in_file for piece in plan.pieces))
        self.assertEqual(plan_pieces(run, SINGLE).digests, {})
        self.assertEqual(set(plan_pieces(run, PHASE).digests), {artifact.name for artifact in run.artifacts})

    def test_plan_hash_is_stable_and_follows_the_boundaries(self):
        run = self.run_of()

        self.assertEqual(plan_pieces(run, TASK).sha256(), plan_pieces(run, TASK).sha256())
        self.assertNotEqual(plan_pieces(run, TASK).sha256(), plan_pieces(run, PHASE).sha256())

    def fallback(self, change):
        """Plan after ``change(run_dir)``: the load artifact must fall back to one piece, alone."""

        run_dir = make_task_run(self.tmp.name, LAYOUT)
        change(run_dir)
        plan = plan_pieces(GeneratedRun.load(run_dir), TASK)
        self.assertEqual(self.summary(plan, LOAD), [(ARTIFACT, None, True)])
        return plan

    def edit_checkpoint(self, run_dir, edit):
        path = os.path.join(run_dir, 'checkpoint.json')
        with open(path, encoding='utf-8') as checkpoint_file:
            data = json.load(checkpoint_file)
        edit(data)
        with open(path, 'w', encoding='utf-8') as checkpoint_file:
            json.dump(data, checkpoint_file)

    def test_without_checkpoint_every_artifact_is_one_piece(self):
        plan = self.fallback(lambda run_dir: os.remove(os.path.join(run_dir, 'checkpoint.json')))

        self.assertIn('checkpoint.json', dict(plan.notes)[LOAD])
        self.assertEqual(len(plan.notes), 5)

    def test_unfinished_generation(self):
        plan = self.fallback(lambda run_dir: self.edit_checkpoint(run_dir, lambda data: data.update(status='failed')))

        self.assertIn("'failed'", dict(plan.notes)[LOAD])

    def test_edited_artifact_falls_back_alone(self):
        def edit(run_dir):
            with open(os.path.join(run_dir, 'comandos', LOAD), 'a', encoding='utf-8') as artifact:
                artifact.write('-- editado\n')

        plan = self.fallback(edit)

        self.assertIn('bytes', dict(plan.notes)[LOAD])
        self.assertEqual([file for file, _ in plan.notes], [LOAD])
        self.assertEqual(self.summary(plan, COPY), [(TASK_PIECE, 'copy:holidays', True)])

    def test_same_size_different_content(self):
        def edit(run_dir):
            path = os.path.join(run_dir, 'comandos', LOAD)
            with open(path, 'rb') as artifact:
                data = artifact.read()
            with open(path, 'wb') as artifact:
                artifact.write(data.replace(b'(1)', b'(9)'))

        plan = self.fallback(edit)

        self.assertIn('sha256', dict(plan.notes)[LOAD])

    def test_phase_not_closed(self):
        plan = self.fallback(lambda run_dir: self.edit_checkpoint(
            run_dir, lambda data: data['phases']['load_transformed_data'].update(closed=None)))

        self.assertIn('fechada', dict(plan.notes)[LOAD])

    def test_overlapping_marks(self):
        def edit(data):
            marks = data['phases']['load_transformed_data']['marks']
            marks[1]['start'] = marks[0]['start'] + 1

        plan = self.fallback(lambda run_dir: self.edit_checkpoint(run_dir, edit))

        self.assertIn('sobrepõe', dict(plan.notes)[LOAD])

    def test_boundary_inside_a_line(self):
        def edit(data):
            data['phases']['load_transformed_data']['marks'][0]['end'] -= 3

        plan = self.fallback(lambda run_dir: self.edit_checkpoint(run_dir, edit))

        self.assertIn('meio de uma linha', dict(plan.notes)[LOAD])

    def test_boundary_between_cr_and_lf(self):
        def edit(data):
            marks = data['phases']['load_transformed_data']['marks']
            courses = marks[0]
            first_line = "INSERT INTO b VALUES (1, 'ação');\r".encode('utf-8')
            courses['end'] = courses['start'] + len(first_line)
            data['phases']['load_transformed_data']['marks'] = [courses]

        plan = self.fallback(lambda run_dir: self.edit_checkpoint(run_dir, edit))

        self.assertIn('meio de uma linha', dict(plan.notes)[LOAD])


class FirstLineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_first_line_of_each_piece_matches_the_whole_file(self):
        layout = {
            LOAD: [
                (None, '-- a\r\n-- b\r'),
                ('courses', "INSERT INTO b VALUES (1, 'x\r\ny');\n\n"),
                (None, '\r'),
                ('students', 'INSERT INTO c VALUES (1);\r\n'),
                ('teachers', 'INSERT INTO d VALUES (1);'),
            ],
        }
        run = GeneratedRun.load(make_task_run(self.tmp.name, layout))
        plan = plan_pieces(run, TASK)
        artifact = run.artifacts[0]

        line = 1
        for piece in plan.of(LOAD):
            with self.subTest(piece=piece.label()):
                self.assertEqual(piece.first_line, line)
            with read_range(artifact.path, piece.start, piece.end) as text:
                line += sum(1 for _ in text)

    def test_boundaries_across_chunks(self):
        path = os.path.join(self.tmp.name, 'grande.sql')
        # Read 3 bytes at a time: the \r\n at bytes 2 and 3 falls between two reads.
        data = b'ab\r\nc\nd\re\n'
        with open(path, 'wb') as artifact:
            artifact.write(data)

        import core.apply.pieces as pieces
        chunk, pieces._CHUNK = pieces._CHUNK, 3
        try:
            digest, lines = scan_artifact(path, [4, 6, 8, len(data)])
        finally:
            pieces._CHUNK = chunk

        self.assertEqual(digest['size'], len(data))
        self.assertEqual(lines, {0: 1, 4: 2, 6: 3, 8: 4, 10: 5})


class StepsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def steps(self, layout, workers=4):
        run = GeneratedRun.load(make_task_run(self.tmp.name, layout))
        plan = plan_pieces(run, TASK)
        return plan, plan_steps(plan, workers)

    def names(self, step):
        if isinstance(step, Group):
            return [piece.task or piece.kind for piece in step.pieces]
        return step.task or step.kind

    def test_groups_and_waits(self):
        layout = {
            PREPARE: [(None, 'TRUNCATE a;\n')],
            LOAD: [
                (None, '-- inicio\n'),
                ('courses', 'INSERT INTO courses VALUES (1);\n', ['courses']),
                ('students', 'INSERT INTO people VALUES (1);\n', ['people', 'phones', 'students']),
                ('teachers', 'INSERT INTO people VALUES (2);\n', ['people', 'phones', 'teachers']),
                ('enrollments', 'INSERT INTO enrollments VALUES (1);\n', ['enrollments']),
                ('nativa', 'SET x = 1;\n', 'native'),
                ('depois', 'INSERT INTO e VALUES (1);\n'),
                ('outra', 'INSERT INTO f VALUES (1);\n'),
            ],
        }

        _, steps = self.steps(layout)

        self.assertEqual([self.names(step) for step in steps], [
            'artifact', 'between', ['courses', 'students', 'teachers', 'enrollments'], 'nativa', ['depois', 'outra'],
        ])
        self.assertEqual(steps[2].waits, ((), (), (1,), ()))
        self.assertEqual(steps[4].waits, ((), ()))

    def test_one_worker_runs_every_piece_alone(self):
        plan, steps = self.steps({LOAD: [('a', 'SELECT 1;\n'), ('b', 'SELECT 2;\n')]}, workers=1)

        self.assertEqual(list(steps), list(plan.pieces))

    def test_unknown_writes_run_alone(self):
        plan, steps = self.steps({LOAD: [('a', 'SELECT 1;\n', None), ('b', 'SELECT 2;\n'), ('c', 'SELECT 3;\n')]})

        self.assertEqual([self.names(step) for step in steps], ['a', ['b', 'c']])
        self.assertEqual([piece.task for piece in unknown_writes(plan)], ['a'])


def begun_session():
    session = PostgresSession(FakeConnection())
    session.begin()
    return session


class CountedLinesTest(unittest.TestCase):
    def test_counts_what_was_read(self):
        counted = CountedLines(['a\n', 'b\n', 'c'])

        self.assertEqual(list(counted), ['a\n', 'b\n', 'c'])
        self.assertEqual(counted.count, 3)


if __name__ == '__main__':
    unittest.main()
