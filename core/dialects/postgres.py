import datetime
import math
import re
import uuid
from decimal import Decimal
from typing import Any

from core.dialects.base import UnsupportedValueError

BINARY_TYPES = (bytes, bytearray, memoryview)

# Base types of target columns, by pg_type.typname, that the COPY load checks.
INTEGER_TYPES = frozenset({'int2', 'int4', 'int8', 'oid'})
DECIMAL_TYPES = frozenset({'numeric', 'float4', 'float8'})
# Type categories of pg_type.typcategory.
BOOLEAN_CATEGORY = 'B'
NUMERIC_CATEGORY = 'N'
STRING_CATEGORY = 'S'
# Escapes of the COPY text format: the four characters that would end a field or a row.
_COPY_ESCAPES = str.maketrans({'\\': '\\\\', '\n': '\\n', '\r': '\\r', '\t': '\\t'})

# Key words that PostgreSQL does not accept as a column name without quotes:
# the "reserved" ones and the "reserved (can be function or type)" ones of the
# SQL Key Words appendix. Quoting a lower-case name that is not in the list
# changes nothing, so the list errs on the side of more words.
RESERVED_WORDS = frozenset('''
    all analyse analyze and any array as asc asymmetric authorization binary both case cast check
    collate collation column concurrently constraint create cross current_catalog current_date
    current_role current_schema current_time current_timestamp current_user default deferrable desc
    distinct do else end except false fetch for foreign freeze from full grant group having ilike in
    initially inner intersect into is isnull join lateral leading left like limit localtime
    localtimestamp natural not notnull null offset on only or order outer overlaps placing primary
    references returning right select session_user similar some symmetric system_user table
    tablesample then to trailing true union unique user using variadic verbose when where window with
'''.split())


class PostgresDialect:
    """PostgreSQL SQL rendering rules used by the migration target."""

    name = 'postgres'

    def serialize_value(self, value: Any) -> str:
        """Render a value of a closed list of Python types as a PostgreSQL literal.

        Any other type, and text with a NUL character, raises
        UnsupportedValueError instead of reaching the target as wrong data.
        """
        if value is None:
            return 'NULL'
        # bool before int, and datetime before date: they are subclasses.
        if isinstance(value, bool):
            return 'true' if value else 'false'
        if isinstance(value, int):
            return str(value)
        if isinstance(value, float):
            return self._serialize_float(value)
        if isinstance(value, Decimal):
            return self._serialize_decimal(value)
        if isinstance(value, str):
            return self._serialize_text(value)
        if isinstance(value, datetime.datetime):
            return self._serialize_text(value.isoformat(sep=' '))
        if isinstance(value, (datetime.date, datetime.time)):
            return self._serialize_text(value.isoformat())
        if isinstance(value, uuid.UUID):
            return self._serialize_text(str(value))
        if isinstance(value, BINARY_TYPES):
            # Hexadecimal text has no backslash, so it does not depend on
            # standard_conforming_strings.
            return f"decode('{bytes(value).hex()}', 'hex')"
        raise UnsupportedValueError(f'type {type(value).__name__} is not supported by the PostgreSQL dialect')

    @staticmethod
    def _serialize_float(value: float) -> str:
        if math.isnan(value):
            return "'NaN'::float8"
        if math.isinf(value):
            return "'Infinity'::float8" if value > 0 else "'-Infinity'::float8"
        return str(value)

    @staticmethod
    def _serialize_decimal(value: Decimal) -> str:
        if value.is_nan():
            return "'NaN'::numeric"
        if value.is_infinite():
            return "'Infinity'::numeric" if value > 0 else "'-Infinity'::numeric"
        # Finite values may use an exponent (1E+2), a valid PostgreSQL numeric constant.
        return str(value)

    @staticmethod
    def _serialize_text(value: str) -> str:
        position = value.find('\x00')
        if position >= 0:
            raise UnsupportedValueError(
                f'text has a NUL character at position {position}, which PostgreSQL does not store in text'
            )
        escaped = value.replace("'", "''")
        if '\\' in escaped:
            # PostgreSQL always reads a backslash inside E'...' as an escape,
            # whatever standard_conforming_strings says. Doubling it keeps the
            # text unchanged in the target.
            return "E'" + escaped.replace('\\', '\\\\') + "'"
        return "'" + escaped + "'"

    def copy_value(self, value: Any, column_type=None) -> str:
        """Text of a value in a row of a COPY block, read by the column as the INSERT literal would be.

        ``column_type`` is ``(type name, type category)`` of the target column,
        the base type for a domain, or None when the catalog read for the COPY
        load does not have the column. The INSERT writes numbers and booleans
        as typed constants, which reach the column through a cast; the COPY
        gives text to the input function of the column type. A combination
        where the two may read differently raises UnsupportedValueError.
        Text, dates, times, UUIDs and None read the same in both.
        """
        if value is None:
            return '\\N'
        # bool before int, and datetime before date: they are subclasses.
        if isinstance(value, bool):
            self._require_copy(value, column_type, lambda name, category: category in (BOOLEAN_CATEGORY, STRING_CATEGORY))
            return 'true' if value else 'false'
        if isinstance(value, int):
            self._require_copy(value, column_type, lambda name, category: category in (NUMERIC_CATEGORY, STRING_CATEGORY))
            return str(value)
        if isinstance(value, float):
            self._require_copy(value, column_type, lambda name, category: name in DECIMAL_TYPES)
            return self._copy_float(value)
        if isinstance(value, Decimal):
            text = self._copy_decimal(value)
            self._require_copy(value, column_type, lambda name, category: name in DECIMAL_TYPES or (
                # Without decimals or exponent, the integer input reads it as the cast would.
                name in INTEGER_TYPES and re.fullmatch(r'-?[0-9]+', text) is not None
            ))
            return text
        if isinstance(value, str):
            return self._copy_text(value)
        if isinstance(value, datetime.datetime):
            return self._copy_text(value.isoformat(sep=' '))
        if isinstance(value, (datetime.date, datetime.time)):
            return value.isoformat()
        if isinstance(value, uuid.UUID):
            return str(value)
        if isinstance(value, BINARY_TYPES):
            # The INSERT gives a bytea, which a text column stores in its hex output form.
            self._require_copy(value, column_type, lambda name, category: name == 'bytea' or category == STRING_CATEGORY)
            return '\\\\x' + bytes(value).hex()
        raise UnsupportedValueError(f'type {type(value).__name__} is not supported by the PostgreSQL dialect')

    @staticmethod
    def _require_copy(value, column_type, accepted):
        python_type = type(value).__name__
        if column_type is None:
            raise UnsupportedValueError(
                f'the column is not in the target catalog read for the COPY load, so it is not known whether '
                f'the COPY would read a {python_type} as the INSERT literal'
            )
        name, category = column_type
        if not accepted(name, category):
            raise UnsupportedValueError(
                f'the COPY load would read a {python_type} into a {name} column differently from the INSERT '
                f'literal; convert the value in the migration or use TARGET_LOAD=insert'
            )

    @staticmethod
    def _copy_float(value: float) -> str:
        if math.isnan(value):
            return 'NaN'
        if math.isinf(value):
            return 'Infinity' if value > 0 else '-Infinity'
        return str(value)

    @staticmethod
    def _copy_decimal(value: Decimal) -> str:
        if value.is_nan():
            return 'NaN'
        if value.is_infinite():
            return 'Infinity' if value > 0 else '-Infinity'
        return str(value)

    @staticmethod
    def _copy_text(value: str) -> str:
        position = value.find('\x00')
        if position >= 0:
            raise UnsupportedValueError(
                f'text has a NUL character at position {position}, which PostgreSQL does not store in text'
            )
        return value.translate(_COPY_ESCAPES)

    def quote_identifier(self, identifier: str) -> str:
        parts = identifier.split('.')
        return '.'.join(self._quote_part(part) for part in parts)

    def _quote_part(self, identifier: str) -> str:
        # PostgreSQL folds unquoted names to lower case, so any upper-case
        # letter needs quotes to keep pointing at the same column. A reserved
        # word needs them too: unquoted, "user" is the session user.
        if re.fullmatch(r'[a-z_][a-z0-9_]*', identifier) and identifier not in RESERVED_WORDS:
            return identifier
        return '"' + identifier.replace('"', '""') + '"'
