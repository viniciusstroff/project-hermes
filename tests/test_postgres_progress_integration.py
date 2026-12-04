"""Integration test of the progress records of the PostgreSQL session against a real server.

Skipped unless ``POSTGRES_TEST_DSN`` points to a disposable PostgreSQL
database, such as ``host=acmeedu-v2 dbname=acmeedu_v2 user=acmeedu
password=acmeedu``. The test drops and creates the schema ``hermes`` of that
database. Run it alone, because other test modules replace psycopg2 with a
stub:

    POSTGRES_TEST_DSN=... python3 -m unittest tests.test_postgres_progress_integration
"""

import os
import unittest

DSN = os.environ.get('POSTGRES_TEST_DSN')


def record(piece=1, **changes):
    from core.application import ProgressRecord

    values = dict(
        application='Teste/20261203-100000/20261203-101500-apply', fingerprint={'commit': 'task', 'texto': 'ação'},
        file='03_load_transformed_data.sql', piece=piece, task='courses', start=0, end=120, last=False,
        state={'standard_conforming_strings': True, 'settings': [['search_path', '']]},
        position={'command': 2, 'line': 3, 'errors_offset': 0},
        counters={'executed': 2, 'errors': 0, 'skipped': {}, 'duration_seconds': 0.01},
    )
    values.update(changes)
    return ProgressRecord(**values)


@unittest.skipUnless(DSN, 'defina POSTGRES_TEST_DSN com um banco descartável para o teste de integração')
class PostgresProgressIntegrationTest(unittest.TestCase):
    def setUp(self):
        import psycopg2

        if not hasattr(psycopg2, 'IntegrityError'):
            self.skipTest('outro teste trocou o psycopg2 por um stub: rode este módulo sozinho')
        self.psycopg2 = psycopg2
        self.connections = []
        admin = self.connect()
        admin.autocommit = True
        admin.cursor().execute('DROP SCHEMA IF EXISTS hermes CASCADE')

    def tearDown(self):
        for connection in self.connections:
            connection.close()
        admin = self.psycopg2.connect(DSN)
        admin.autocommit = True
        admin.cursor().execute('DROP SCHEMA IF EXISTS hermes CASCADE')
        admin.close()

    def connect(self):
        connection = self.psycopg2.connect(DSN)
        self.connections.append(connection)
        return connection

    def session(self):
        from core.adapters.postgres_session import PostgresSession

        return PostgresSession(self.connect())

    def run_text(self, session, text):
        for command in session.commands(text.splitlines(keepends=True), dry_run=False):
            session.execute(command)

    def test_records_with_an_empty_search_path(self):
        writer = self.session()
        writer.prepare_progress()
        writer.begin()
        self.run_text(writer, "SELECT pg_catalog.set_config('search_path', '', false);\n")
        writer.record_progress(record(1))
        writer.record_discard('Teste/1/velha', 'Teste/1/nova')
        writer.commit()

        reader = self.session()
        reader.begin()
        progress = reader.read_progress()

        self.assertEqual(progress.pieces, (record(1),))
        self.assertEqual(progress.discarded, {'Teste/1/velha': 'Teste/1/nova'})

    def test_prepare_twice_creates_nothing_more(self):
        self.session().prepare_progress()
        self.session().prepare_progress()

        reader = self.session()
        reader.begin()
        self.assertEqual(reader.read_progress().pieces, ())

    def test_reading_without_the_schema_creates_nothing(self):
        reader = self.session()
        reader.begin()

        self.assertEqual(reader.read_progress().pieces, ())
        cursor = reader.connection.cursor()
        cursor.execute("SELECT pg_catalog.to_regnamespace('hermes') IS NULL")
        self.assertTrue(cursor.fetchone()[0])

    def test_same_piece_twice_is_refused(self):
        first = self.session()
        first.prepare_progress()
        first.begin()
        first.record_progress(record(1))
        first.commit()

        second = self.session()
        second.begin()
        with self.assertRaises(self.psycopg2.IntegrityError) as raised:
            second.record_progress(record(1))
        self.assertEqual(raised.exception.pgcode, '23505')

    def test_state_round_trip(self):
        first = self.session()
        first.begin()
        self.run_text(first, (
            "SELECT pg_catalog.set_config('search_path', '', false);\n"
            'SET standard_conforming_strings = off;\n'
        ))
        state = first.resume_state()
        cursor = first.connection.cursor()
        cursor.execute('SHOW search_path')
        search_path = cursor.fetchone()[0]

        self.assertIn(['search_path', ''], state['settings'])
        self.assertIn(['standard_conforming_strings', 'off'], state['settings'])
        self.assertFalse(state['standard_conforming_strings'])

        second = self.session()
        second.begin()
        second.restore(state)
        cursor = second.connection.cursor()
        cursor.execute('SHOW search_path')
        self.assertEqual(cursor.fetchone()[0], search_path)
        commands = list(second.commands(["SELECT 'it\\'s' AS texto;\n"], dry_run=False))
        self.assertEqual(len(commands), 1)
        cursor.execute(commands[0].text)
        self.assertEqual(cursor.fetchone()[0], "it's")


if __name__ == '__main__':
    unittest.main()
