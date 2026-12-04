import unittest

from core.adapters.postgres_session import PostgresSession
from core.application import ArtifactReadError, ProgressRecord, TargetProgress
from tests.apply_fakes import FakeConnection, FakeDatabaseError, FakeServer


def record(application='Acme/20261124-100000/20261203-101500-apply', file='03_load_transformed_data.sql', piece=1,
           last=False, **changes):
    values = dict(
        application=application, fingerprint={'commit': 'task'}, file=file, piece=piece, task='courses',
        start=0, end=10, last=last, state={}, position={'next_command': 1, 'next_line': 2, 'errors_offset': 0},
        counters={'executed': 1, 'errors': 0, 'skipped': {}, 'duration_seconds': 0.1},
    )
    values.update(changes)
    return ProgressRecord(**values)


def session(server, **options):
    opened = PostgresSession(FakeConnection(server=server, **options))
    return opened


class PostgresProgressTest(unittest.TestCase):
    def test_prepare_creates_what_is_missing_and_commits(self):
        server = FakeServer()
        connection = FakeConnection(server=server)

        PostgresSession(connection).prepare_progress()

        created = [sql for sql in connection.log if sql.startswith('CREATE')]
        self.assertEqual(len(created), 3)
        self.assertTrue(created[0].startswith('CREATE SCHEMA IF NOT EXISTS hermes'))
        self.assertIn('PRIMARY KEY (aplicacao, artefato, trecho)', created[1])
        self.assertIn('hermes.aplicacoes_descartadas', created[2])
        self.assertEqual(connection.log[-1], '<commit>')
        self.assertTrue(server.schema and all(server.tables.values()))

    def test_prepare_creates_nothing_when_a_dba_created_the_place(self):
        connection = FakeConnection(server=FakeServer(control=True))

        PostgresSession(connection).prepare_progress()

        self.assertFalse(any(sql.startswith('CREATE') for sql in connection.log))

    def test_prepare_adds_the_errors_column_to_an_earlier_table(self):
        server = FakeServer(control=True, legacy_pieces=True)
        connection = FakeConnection(server=server)
        target = PostgresSession(connection)

        target.prepare_progress()
        target.begin()
        target.record_progress(record(errors=[{'line': 3}]))
        target.commit()

        self.assertTrue(any(sql.startswith('ALTER TABLE hermes.aplicacao_trechos ADD COLUMN') for sql in connection.log))
        self.assertEqual(connection.piece_rows()[0]['erros'], [{'line': 3}])

    def test_read_without_control_place_creates_nothing(self):
        connection = FakeConnection()
        target = PostgresSession(connection)
        target.begin()

        self.assertEqual(target.read_progress(), TargetProgress())
        self.assertFalse(any(sql.startswith('CREATE') for sql in connection.log))

    def test_recorded_pieces_are_seen_by_another_connection_after_commit(self):
        server = FakeServer(control=True)
        writer = session(server)
        writer.begin()
        writer.record_progress(record(piece=1))
        writer.record_progress(record(piece=2, last=True, task=None))

        reader = session(server)
        reader.begin()
        self.assertEqual(reader.read_progress().pieces, ())

        writer.commit()
        progress = reader.read_progress()
        self.assertEqual([piece.piece for piece in progress.pieces], [1, 2])
        self.assertEqual(progress.pieces[0], record(piece=1))

    def test_same_piece_twice_fails(self):
        server = FakeServer(control=True)
        first = session(server)
        first.begin()
        first.record_progress(record())
        first.commit()

        second = session(server)
        second.begin()
        with self.assertRaises(FakeDatabaseError) as raised:
            second.record_progress(record())
        self.assertEqual(raised.exception.pgcode, '23505')

    def test_discard_is_recorded_in_the_transaction(self):
        server = FakeServer(control=True)
        target = session(server)
        target.begin()
        target.record_discard('Acme/1/a', 'Acme/1/b')
        target.rollback()
        target.begin()
        self.assertEqual(target.read_progress().discarded, {})

        target.record_discard('Acme/1/a', 'Acme/1/b')
        target.commit()
        target.begin()
        self.assertEqual(target.read_progress().discarded, {'Acme/1/a': 'Acme/1/b'})

    def test_state_brings_back_the_settings_and_the_splitter(self):
        server = FakeServer(control=True)
        first = session(server)
        first.begin()
        for command in first.commands([
            "SELECT pg_catalog.set_config('search_path', '', false);\n",
            'SET standard_conforming_strings = off;\n',
        ], dry_run=False):
            first.execute(command)
        state = first.resume_state()

        self.assertEqual(state, {
            'standard_conforming_strings': False,
            'settings': [['search_path', ''], ['standard_conforming_strings', 'off']],
        })

        connection = FakeConnection(server=server)
        second = PostgresSession(connection)
        second.begin()
        second.restore(state)

        self.assertEqual(connection.settings, {'search_path': '', 'standard_conforming_strings': 'off'})
        restored = [params for sql, params in zip(connection.log, connection.params) if 'set_config' in sql]
        self.assertEqual(restored, [('search_path', ''), ('standard_conforming_strings', 'off')])
        text = ["INSERT INTO notes VALUES ('it\\'s');\n"]
        self.assertEqual(
            [command.text for command in second.commands(text, dry_run=False)],
            ["INSERT INTO notes VALUES ('it\\'s')"],
        )
        second.end_artifact()
        with self.assertRaises(ArtifactReadError):
            list(second.commands(text, dry_run=False))

    def test_state_after_end_artifact_is_empty(self):
        target = session(FakeServer())
        target.begin()
        for command in target.commands(['SET standard_conforming_strings = off;\n'], dry_run=False):
            target.execute(command)
        target.end_artifact()

        self.assertEqual(target.resume_state(), {'standard_conforming_strings': True, 'settings': []})

    def test_declares_progress(self):
        self.assertTrue(PostgresSession.capabilities.progress)


class TargetProgressTest(unittest.TestCase):
    def test_incomplete_applications(self):
        progress = TargetProgress(
            pieces=(
                record('Acme/1/terminada', piece=1), record('Acme/1/terminada', piece=2, last=True),
                record('Acme/1/parcial', piece=1),
                record('Acme/1/descartada', piece=1),
            ),
            discarded={'Acme/1/descartada': 'Acme/1/parcial'},
        )

        self.assertEqual(progress.incomplete(), ['Acme/1/parcial'])
        self.assertTrue(progress.finished('Acme/1/terminada'))
        self.assertEqual([piece.piece for piece in progress.of('Acme/1/terminada')], [1, 2])


if __name__ == '__main__':
    unittest.main()
