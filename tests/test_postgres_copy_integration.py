"""Integration test of the COPY load against a real PostgreSQL: INSERT and COPY reach the same rows.

Skipped unless ``POSTGRES_TEST_DSN`` points to a disposable PostgreSQL
database, such as ``host=acmeedu-v2 dbname=acmeedu_v2 user=acmeedu
password=acmeedu``. The test creates and drops the schema
``hermes_teste_copy``. Run it alone, because other test modules replace
psycopg2 with a stub:

    POSTGRES_TEST_DSN=... python3 -m unittest tests.test_postgres_copy_integration
"""

import datetime
import os
import unittest
import uuid
from decimal import Decimal

DSN = os.environ.get('POSTGRES_TEST_DSN')
SCHEMA = 'hermes_teste_copy'
COLUMNS = '''
    id int4 PRIMARY KEY, grande int8, valor numeric(10, 2), razao float8, texto text, curto varchar(40),
    ativo boolean, dia date, momento timestamp, instante timestamptz, codigo uuid, dados bytea, extra jsonb
'''
ROWS = [
    {'id': 1, 'grande': 9007199254740993, 'valor': Decimal('12.345'), 'razao': 0.1, 'texto': "D'ÁVILA \\ barra",
     'curto': 'tab\tno meio', 'ativo': True, 'dia': datetime.date(2026, 12, 4),
     'momento': datetime.datetime(2026, 12, 4, 10, 30, 15, 120000),
     'instante': datetime.datetime(2026, 12, 4, 10, 30, tzinfo=datetime.timezone.utc),
     'codigo': uuid.UUID('12345678-1234-5678-1234-567812345678'), 'dados': b'\x00\xff\\', 'extra': '{"a": [1, 2]}'},
    {'id': 2, 'grande': Decimal('7'), 'valor': 3, 'razao': float('inf'), 'texto': 'linha 1\r\nlinha 2\rfim',
     'curto': '\\N', 'ativo': False, 'dia': None, 'momento': None, 'instante': None, 'codigo': None, 'dados': None,
     'extra': None},
    {'id': 3, 'grande': None, 'valor': Decimal('-0.5'), 'razao': -2.5e-10, 'texto': '\\.', 'curto': None,
     'ativo': None, 'dia': datetime.date(1900, 1, 1), 'momento': datetime.datetime(2000, 2, 29),
     'instante': None, 'codigo': None, 'dados': b'', 'extra': '"texto"'},
]


@unittest.skipUnless(DSN, 'defina POSTGRES_TEST_DSN com um banco descartável para o teste de integração')
class CopyAgainstInsertTest(unittest.TestCase):
    def setUp(self):
        import psycopg2

        if not hasattr(psycopg2, 'IntegrityError'):
            self.skipTest('outro teste trocou o psycopg2 por um stub: rode este módulo sozinho')
        self.psycopg2 = psycopg2
        self.admin = psycopg2.connect(DSN)
        self.admin.autocommit = True
        cursor = self.admin.cursor()
        cursor.execute(f'DROP SCHEMA IF EXISTS {SCHEMA} CASCADE')
        cursor.execute(f'CREATE SCHEMA {SCHEMA}')
        for table in ('por_insert', 'por_copy'):
            cursor.execute(f'CREATE TABLE {SCHEMA}.{table} ({COLUMNS})')

    def tearDown(self):
        self.admin.cursor().execute(f'DROP SCHEMA IF EXISTS {SCHEMA} CASCADE')
        self.admin.close()

    def apply(self, text):
        from core.adapters.postgres_session import PostgresSession

        session = PostgresSession(self.psycopg2.connect(DSN))
        try:
            session.begin()
            for command in session.commands(text.splitlines(keepends=True), dry_run=False):
                session.execute(command)
            session.commit()
        finally:
            session.close()

    def render(self, load, table):
        from core.adapters.postgres import PostgresTargetAdapter
        from core.operations import Insert

        adapter = PostgresTargetAdapter(connection=self.psycopg2.connect(DSN), load=load)
        try:
            adapter.close_reads()
            renderer = adapter.renderer()
            out = []
            for row in ROWS:
                out.extend(renderer.feed(Insert(f'{SCHEMA}.{table}', row)))
            return ''.join(out + renderer.close())
        finally:
            adapter.close()

    def rows(self, table):
        cursor = self.admin.cursor()
        cursor.execute(f'SELECT row_to_json(t)::text FROM {SCHEMA}.{table} t ORDER BY id')
        return [row[0].replace(table, '') for row in cursor.fetchall()]

    def test_insert_and_copy_reach_the_same_rows(self):
        inserts = self.render('insert', 'por_insert')
        copy = self.render('copy', 'por_copy')
        self.assertIn('COPY hermes_teste_copy.por_copy', copy)
        self.assertNotIn('INSERT', copy)

        self.apply(inserts)
        self.apply(copy)

        self.assertEqual(self.rows('por_copy'), self.rows('por_insert'))

    def test_value_read_differently_is_refused_at_generation(self):
        from core.adapters.postgres import PostgresTargetAdapter
        from core.adapters.target_adapter import COPY_LOAD
        from core.operations import Insert, ValueSerializationError

        adapter = PostgresTargetAdapter(connection=self.psycopg2.connect(DSN), load=COPY_LOAD)
        try:
            adapter.close_reads()
            with self.assertRaises(ValueSerializationError) as raised:
                adapter.copy_row(Insert(f'{SCHEMA}.por_copy', {'id': Decimal('2.5')}))
        finally:
            adapter.close()
        self.assertIn('por_copy.id (Decimal)', str(raised.exception))


if __name__ == '__main__':
    unittest.main()
