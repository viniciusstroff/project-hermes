"""A target connection that answers the catalog queries of the PostgreSQL target adapter."""

CATEGORIES = {'int2': 'N', 'int4': 'N', 'int8': 'N', 'numeric': 'N', 'float8': 'N', 'varchar': 'S', 'text': 'S',
              'bool': 'B', 'date': 'D', 'jsonb': 'U', 'bytea': 'U'}

# Tables written by the school migrations of the tests, all in public.
SCHOOL = {
    'courses': {'id': 'int4', 'name': 'varchar'},
    'students': {'id': 'int4', 'name': 'varchar', 'notes': 'text'},
    'teachers': {'id': 'int4', 'name': 'varchar'},
    'enrollments': {'id': 'int4', 'student': 'int4'},
    'holidays': {'id': 'int4', 'name': 'varchar'},
}


def column_rows(tables: dict, schema: str = 'public') -> list:
    """Rows of the column type query for ``{table: {column: type name}}``."""

    return [
        (schema, table, column, type_name, CATEGORIES[type_name])
        for table, columns in tables.items()
        for column, type_name in columns.items()
    ]


class CatalogConnection:
    """Answers pg_tables, the column types and the search path; anything else returns no rows."""

    def __init__(self, rows=None, search_path=('public',)):
        self.rows = column_rows(SCHOOL) if rows is None else list(rows)
        self.search_path = list(search_path)
        self.executed = []

    def cursor(self, *args, **kwargs):
        return CatalogCursor(self)

    def rollback(self):
        pass

    def close(self):
        pass


class CatalogCursor:
    def __init__(self, connection):
        self.connection = connection
        self.rows = []

    def execute(self, sql, params=None):
        self.connection.executed.append(sql)
        if 'pg_attribute' in sql:
            self.rows = list(self.connection.rows)
        elif 'current_schemas' in sql:
            self.rows = [(self.connection.search_path,)]
        elif 'pg_tables' in sql:
            self.rows = sorted({(schema, table) for schema, table, *_ in self.connection.rows})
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


def copy_target():
    """PostgreSQL target with the COPY load, its reads already closed over the school catalog."""

    from core.adapters.postgres import PostgresTargetAdapter
    from core.adapters.target_adapter import COPY_LOAD

    target = PostgresTargetAdapter(connection=CatalogConnection(), load=COPY_LOAD)
    target.close_reads()
    return target
