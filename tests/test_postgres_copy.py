"""COPY load of the PostgreSQL target: values, column types and blocks."""

import datetime
import math
import unittest
import uuid
from decimal import Decimal

from core.adapters.postgres import COPY_LOAD, PostgresTargetAdapter
from core.dialects.base import UnsupportedValueError
from core.dialects.postgres import PostgresDialect

INTEGER = ('int4', 'N')
BIGINT = ('int8', 'N')
NUMERIC = ('numeric', 'N')
FLOAT = ('float8', 'N')
MONEY = ('money', 'N')
TEXT = ('text', 'S')
VARCHAR = ('varchar', 'S')
BOOLEAN = ('bool', 'B')
JSONB = ('jsonb', 'U')
INTERVAL = ('interval', 'T')
BYTEA = ('bytea', 'U')
DATE = ('date', 'D')


def decode_field(field: str):
    """Value of a field of the COPY text format, as the server reads it: None for \\N."""

    if field == '\\N':
        return None
    result = []
    index = 0
    escapes = {'\\': '\\', 'n': '\n', 'r': '\r', 't': '\t'}
    while index < len(field):
        char = field[index]
        if char == '\\':
            result.append(escapes[field[index + 1]])
            index += 2
        else:
            result.append(char)
            index += 1
    return ''.join(result)


class CopyValueTest(unittest.TestCase):
    def setUp(self):
        self.dialect = PostgresDialect()

    def value(self, value, column_type=TEXT):
        return self.dialect.copy_value(value, column_type)

    def refused(self, value, column_type):
        with self.assertRaises(UnsupportedValueError) as raised:
            self.dialect.copy_value(value, column_type)
        return str(raised.exception)

    def test_text_is_escaped_and_reads_back(self):
        for text in ('simples', "D'ÁVILA", 'barra \\ invertida', 'tab\tno meio', 'linha 1\r\nlinha 2', 'só \r',
                     '\\.', '\\N', 'separador   e \x85'):
            with self.subTest(text=text):
                field = self.value(text)
                self.assertNotIn('\n', field)
                self.assertNotIn('\r', field)
                self.assertNotIn('\t', field)
                self.assertEqual(decode_field(field), text)

    def test_null(self):
        self.assertEqual(self.value(None, INTEGER), '\\N')
        self.assertEqual(self.value(None, None), '\\N')

    def test_text_with_nul_is_refused(self):
        self.assertIn('NUL', self.refused('a\x00b', TEXT))

    def test_types_that_read_the_same_in_any_column(self):
        moment = datetime.datetime(2026, 12, 4, 10, 30, 15, 120000)
        identifier = uuid.UUID('12345678-1234-5678-1234-567812345678')
        cases = [
            (moment, '2026-12-04 10:30:15.120000'),
            (datetime.date(2026, 12, 4), '2026-12-04'),
            (datetime.time(10, 30), '10:30:00'),
            (identifier, '12345678-1234-5678-1234-567812345678'),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(self.value(value, DATE), expected)
                self.assertEqual(self.value(value, None), expected)

    def test_numbers_and_booleans_where_both_read_the_same(self):
        cases = [
            (True, BOOLEAN, 'true'), (False, TEXT, 'false'),
            (5, INTEGER, '5'), (-7, BIGINT, '-7'), (5, NUMERIC, '5'), (5, MONEY, '5'), (5, VARCHAR, '5'),
            (1.5, NUMERIC, '1.5'), (1e-05, FLOAT, '1e-05'),
            (Decimal('2.50'), NUMERIC, '2.50'), (Decimal('2'), INTEGER, '2'), (Decimal('-3'), BIGINT, '-3'),
            (Decimal('1E+2'), NUMERIC, '1E+2'),
        ]
        for value, column_type, expected in cases:
            with self.subTest(value=value, column_type=column_type):
                self.assertEqual(self.value(value, column_type), expected)

    def test_special_floats_and_decimals(self):
        self.assertEqual(self.value(math.nan, FLOAT), 'NaN')
        self.assertEqual(self.value(math.inf, FLOAT), 'Infinity')
        self.assertEqual(self.value(-math.inf, NUMERIC), '-Infinity')
        self.assertEqual(self.value(Decimal('NaN'), NUMERIC), 'NaN')
        self.assertEqual(self.value(Decimal('-Infinity'), FLOAT), '-Infinity')

    def test_binaries(self):
        self.assertEqual(self.value(b'\x00\xff', BYTEA), '\\\\x00ff')
        self.assertEqual(decode_field(self.value(bytearray(b'\x01'), TEXT)), '\\x01')

    def test_combinations_that_would_read_differently_are_refused(self):
        cases = [
            # The INSERT rounds through the cast; the integer input refuses the text.
            (Decimal('2.00'), INTEGER), (Decimal('2.5'), BIGINT), (Decimal('1E+2'), INTEGER), (1.5, INTEGER),
            # The INSERT refuses the typed constant; the input function would accept the text.
            (1, BOOLEAN), (5, JSONB), (True, JSONB), (5, INTERVAL), (1.5, JSONB),
            # The text of the number differs: 1e+20 against 100000000000000000000.
            (1e20, TEXT), (Decimal('1E+2'), TEXT),
            (1.5, MONEY), (b'\x00', JSONB),
        ]
        for value, column_type in cases:
            with self.subTest(value=value, column_type=column_type):
                message = self.refused(value, column_type)
                self.assertIn(type(value).__name__, message)
                self.assertIn(column_type[0], message)
                self.assertNotIn(str(value), message.replace(column_type[0], ''))

    def test_unknown_column_refuses_only_what_may_differ(self):
        for value in (True, 5, 1.5, Decimal('2'), b'\x00'):
            with self.subTest(value=value):
                self.assertIn('not in the target catalog', self.refused(value, None))
        self.assertEqual(self.value('texto', None), 'texto')

    def test_unsupported_type(self):
        self.assertIn('list', self.refused([1, 2], TEXT))


class ColumnTypeTest(unittest.TestCase):
    def adapter(self):
        adapter = PostgresTargetAdapter(connection=CatalogConnection(), load=COPY_LOAD)
        adapter.close_reads()
        return adapter

    def test_types_come_from_the_catalog_when_reads_close(self):
        adapter = self.adapter()

        self.assertEqual(adapter.column_type('courses', 'id'), INTEGER)
        self.assertEqual(adapter.column_type('public.courses', 'name'), VARCHAR)
        self.assertEqual(adapter.column_type('vendas.pedidos', 'total'), NUMERIC)
        self.assertIsNone(adapter.column_type('courses', 'missing'))
        self.assertIsNone(adapter.column_type('missing', 'id'))

    def test_unqualified_entity_follows_the_search_path(self):
        adapter = self.adapter()

        # pedidos exists in vendas and in public; the search path has public first.
        self.assertEqual(adapter.column_type('pedidos', 'total'), INTEGER)
        self.assertIsNone(adapter.column_type('somente_vendas', 'id'))

    def test_insert_load_reads_no_types(self):
        connection = CatalogConnection()
        adapter = PostgresTargetAdapter(connection=connection)
        adapter.close_reads()

        self.assertIsNone(adapter.column_type('courses', 'id'))
        self.assertFalse(any('pg_attribute' in sql for sql in connection.executed))


class CatalogConnection:
    """Answers the catalog queries of the target adapter."""

    COLUMNS = [
        ('public', 'courses', 'id', 'int4', 'N'),
        ('public', 'courses', 'name', 'varchar', 'S'),
        ('public', 'pedidos', 'total', 'int4', 'N'),
        ('vendas', 'pedidos', 'total', 'numeric', 'N'),
        ('vendas', 'somente_vendas', 'id', 'int4', 'N'),
    ]

    def __init__(self):
        self.executed = []

    def cursor(self, *args, **kwargs):
        return CatalogCursor(self)

    def rollback(self):
        pass


class CatalogCursor:
    def __init__(self, connection):
        self.connection = connection
        self.rows = []

    def execute(self, sql, params=None):
        self.connection.executed.append(sql)
        if 'pg_attribute' in sql:
            self.rows = list(CatalogConnection.COLUMNS)
        elif 'current_schemas' in sql:
            self.rows = [(['public'],)]
        elif 'pg_tables' in sql:
            self.rows = [('public', 'courses'), ('public', 'pedidos'), ('vendas', 'pedidos')]
        else:
            self.rows = []

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def __iter__(self):
        return iter(self.rows)

    def close(self):
        pass


if __name__ == '__main__':
    unittest.main()
