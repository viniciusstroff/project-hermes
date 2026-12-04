"""Test doubles shared by the applier and report tests."""

import json
import os
import re
import types

SETUP = '00_setup.sql'
PREPARE = '01_prepare_target.sql'
COPY = '02_copy_compatible_entities.sql'
LOAD = '03_load_transformed_data.sql'
FINALIZE = '04_finalize_target.sql'

DEFAULT_FILES = {
    SETUP: '-- abertura\n',
    PREPARE: 'TRUNCATE a;\n',
    COPY: "SELECT pg_catalog.set_config('search_path', '', false);\nINSERT INTO public.a VALUES (1);\n",
    LOAD: 'INSERT INTO b VALUES (1);\nINSERT INTO b VALUES (2);\n',
    FINALIZE: "SELECT pg_catalog.setval('a_f_id_seq', 1);\n",
}


def make_run(tmpdir, files=None, status='success', debug=False, listed=None, target='postgres'):
    """Run directory with a manifest like the generation writes.

    ``listed`` names the artifacts of the manifest; by default, every file written.
    """

    files = DEFAULT_FILES if files is None else files
    run_dir = os.path.join(tmpdir, 'runs', 'Acme', '20261124-100000')
    os.makedirs(os.path.join(run_dir, 'comandos'))
    manifest = {
        'client': 'Acme',
        'status': status,
        'debug': {'enabled': debug, 'limit': 100 if debug else None},
        'target': {'adapter': target},
        'artifacts': [
            {'phase': name[3:].rsplit('.', 1)[0], 'path': f'comandos/{name}', 'format': name.rsplit('.', 1)[1]}
            for name in (files if listed is None else listed)
        ],
    }
    with open(os.path.join(run_dir, 'manifest.json'), 'w', encoding='utf-8') as manifest_file:
        json.dump(manifest, manifest_file)

    for name, content in files.items():
        with open(os.path.join(run_dir, 'comandos', name), 'w', encoding='utf-8') as sql_file:
            sql_file.write(content)
    return run_dir


def make_task_run(tmpdir, layout, status='success', **options):
    """Run directory whose artifacts are made of parts, with a generation checkpoint.

    ``layout`` maps each artifact to its parts: ``(task, text)``, with
    ``task`` None for text outside tasks, or ``(task, text, writes)``, with
    the tables the task writes, ``'native'`` for a task with native SQL or
    None when the generation did not record it. By default a task writes a
    table named after it. The checkpoint records one mark per task, with
    positions and sha256 in bytes as the generation records them, and every
    phase closed.
    """

    files = {name: ''.join(part[1] for part in parts) for name, parts in layout.items()}
    run_dir = make_run(tmpdir, files=files, **options)
    write_generation_checkpoint(run_dir, layout, status)
    return run_dir


def write_generation_checkpoint(run_dir, layout, status='success'):
    import hashlib

    phases = {}
    for name, parts in layout.items():
        digest = hashlib.sha256()
        position = 0
        marks = []
        for part in parts:
            task, text = part[0], part[1]
            data = text.encode('utf-8')
            start, start_sha256 = position, digest.hexdigest()
            digest.update(data)
            position += len(data)
            if task is not None:
                tables = part[2] if len(part) > 2 else [task]
                if tables == 'native':
                    writes = {'entities': [], 'native': True}
                else:
                    writes = None if tables is None else {'entities': sorted(tables), 'native': False}
                marks.append({
                    'name': task, 'sequence': 1, 'start': start, 'start_sha256': start_sha256,
                    'end': position, 'sha256': digest.hexdigest(), 'writes': writes,
                })
        phases[name[3:].rsplit('.', 1)[0]] = {'marks': marks, 'closed': {'size': position, 'sha256': digest.hexdigest()}}
    with open(os.path.join(run_dir, 'checkpoint.json'), 'w', encoding='utf-8') as checkpoint_file:
        json.dump({'version': 1, 'status': status, 'phases': phases}, checkpoint_file)


def session_of(connection):
    """Session opener of the PostgreSQL adapter over a fake connection."""

    from core.adapters.postgres_session import PostgresSession

    return lambda: PostgresSession(connection)


# Parameters of a PostgreSQL 16 server that pg_dump sets in its header.
SERVER_PARAMETERS = frozenset({
    'check_function_bodies', 'client_encoding', 'client_min_messages', 'default_table_access_method',
    'default_tablespace', 'idle_in_transaction_session_timeout', 'lock_timeout', 'row_security',
    'search_path', 'standard_conforming_strings', 'statement_timeout', 'xmloption',
})


class FakeDatabaseError(Exception):
    def __init__(self, message, pgcode=None, context=None):
        super().__init__(message)
        self.pgcode = pgcode
        # psycopg2 puts the CONTEXT of a server error in diag.context.
        self.diag = types.SimpleNamespace(context=context)


class FakeServer:
    """What a PostgreSQL server keeps between connections.

    ``committed`` holds the data statements that COMMIT kept, in order. The
    control place of the applications by pieces (schema ``hermes``) exists
    from the start when ``control`` is true, as if a DBA created it.
    """

    def __init__(self, control=False, legacy_pieces=False):
        self.committed = []
        self.schema = control
        self.tables = {'pieces': control, 'discarded': control}
        # A control table of an earlier version, without the column erros.
        self.errors_column = not legacy_pieces
        # Rows of hermes.aplicacao_trechos as tuples, in insert order, and of hermes.aplicacoes_descartadas.
        self.pieces = []
        self.discarded = {}


_SET_STATEMENT = re.compile(r"SET\s+(?:SESSION\s+)?([A-Za-z_][\w.]*)\s*(?:=|TO\b)\s*(.+)", re.IGNORECASE | re.DOTALL)
_SET_CONFIG_CALL = re.compile(r"set_config\(\s*'([^']+)'\s*,\s*'([^']*)'\s*,\s*false\s*\)", re.IGNORECASE)


class FakeConnection:
    """DB-API connection that records statements and simulates a transaction.

    ``failures`` maps a fragment of SQL to ``(message, pgcode)``. A failing
    statement leaves the transaction aborted, as in PostgreSQL: anything but
    ``ROLLBACK TO SAVEPOINT`` fails until the transaction ends.
    ``interrupt_on`` raises ``KeyboardInterrupt`` on the statement number
    ``interrupt_at`` (the first by default) holding that fragment. ``pending`` holds what the open transaction
    applied and ``committed`` what COMMIT kept on the ``server``, which
    connections may share. ``commit()`` and ``rollback()`` appear in ``log``
    as ``<commit>`` and ``<rollback>``.

    It also emulates the control place of the applications by pieces and the
    session settings that ``SET``, ``set_config`` and ``RESET ALL`` change,
    with the values ``pg_settings`` would show.
    """

    def __init__(
        self,
        failures=None,
        interrupt_on=None,
        commit_error=None,
        standard_conforming_strings='on',
        parameters=None,
        server=None,
        interrupt_at=1,
    ):
        self.failures = failures or {}
        self.interrupt_on = interrupt_on
        self.interrupt_at = interrupt_at
        self._interrupt_seen = 0
        self.commit_error = commit_error
        self.standard_conforming_strings = standard_conforming_strings
        # What SHOW ALL lists: the parameters of this server.
        self.parameters = SERVER_PARAMETERS if parameters is None else parameters
        self.server = server if server is not None else FakeServer()
        self.log = []
        self.params = []
        self.pending = []
        self.pending_control = []
        self.settings = {}
        self._settings_at_begin = None
        self.savepoints = []
        self.aborted = False
        self.autocommit = True
        self.closed = False

    @property
    def committed(self):
        return self.server.committed

    def cursor(self):
        return FakeCursor(self)

    def get_dsn_parameters(self):
        return {'host': 'target-db', 'port': '5432', 'dbname': 'tenant', 'user': 'tenant', 'password': 'segredo'}

    def commit(self):
        self.log.append('<commit>')
        self.params.append(None)
        if self.commit_error:
            self._undo_settings()
            self._end_transaction()
            raise FakeDatabaseError(self.commit_error, '23503')
        self.server.committed.extend(self.pending)
        for change in self.pending_control:
            self._apply_control(change)
        self._settings_at_begin = None
        self._end_transaction()

    def rollback(self):
        self.log.append('<rollback>')
        self.params.append(None)
        self._undo_settings()
        self._end_transaction()

    def close(self):
        self.closed = True

    def statements(self):
        """Log without the bookkeeping statements of the applier and of the progress."""

        return [
            sql for sql in self.log
            if not sql.startswith(('SHOW ', 'SAVEPOINT ', 'RELEASE ', 'ROLLBACK TO '))
            and 'hermes' not in sql and 'pg_settings' not in sql and not sql.startswith('SELECT pg_catalog.set_config(%s')
        ]

    def piece_rows(self):
        """Committed rows of hermes.aplicacao_trechos as dicts."""

        return [dict(zip(PIECE_COLUMNS, row)) for row in self.server.pieces]

    def execute(self, sql, params=None):
        """Run one statement and return the rows of a query, or None."""

        self.log.append(sql)
        self.params.append(params)
        if self.aborted and not sql.startswith('ROLLBACK TO SAVEPOINT '):
            raise FakeDatabaseError('current transaction is aborted, commands ignored until end of transaction block', '25P02')
        if self._settings_at_begin is None:
            self._settings_at_begin = dict(self.settings)

        if sql.startswith('SAVEPOINT '):
            self.savepoints.append((sql.split()[-1], len(self.pending), len(self.pending_control), dict(self.settings)))
        elif sql.startswith('ROLLBACK TO SAVEPOINT '):
            index = self._savepoint_index(sql.split()[-1])
            _, pending, control, settings = self.savepoints[index]
            self.pending = self.pending[:pending]
            self.pending_control = self.pending_control[:control]
            self.settings = dict(settings)
            del self.savepoints[index + 1:]
            self.aborted = False
        elif sql.startswith('RELEASE SAVEPOINT '):
            del self.savepoints[self._savepoint_index(sql.split()[-1]):]
        elif sql.startswith('SHOW '):
            pass
        elif sql == 'RESET ALL':
            self.settings = {}
        else:
            self._check(sql)
            return self._run(sql, params)
        return None

    # Statements ---------------------------------------------------------------

    def _check(self, sql):
        if self.interrupt_on and self.interrupt_on in sql:
            self._interrupt_seen += 1
            if self._interrupt_seen == self.interrupt_at:
                raise KeyboardInterrupt
        for fragment, (message, pgcode) in self.failures.items():
            if fragment in sql:
                self.aborted = True
                raise FakeDatabaseError(message, pgcode)

    def _run(self, sql, params):
        if 'to_regnamespace' in sql:
            return [(self._exists('schema'), self._exists('pieces'), self._exists('discarded'))]
        if "attname = 'erros'" in sql:
            return [(self.server.errors_column,)]
        if sql.startswith('ALTER TABLE hermes.aplicacao_trechos ADD COLUMN'):
            self.pending_control.append(('errors_column',))
            return None
        if sql.startswith('CREATE SCHEMA') and 'hermes' in sql:
            self.pending_control.append(('schema',))
            return None
        if sql.startswith('CREATE TABLE') and 'hermes.aplicacao_trechos' in sql:
            self.pending_control.append(('table', 'pieces'))
            return None
        if sql.startswith('CREATE TABLE') and 'hermes.aplicacoes_descartadas' in sql:
            self.pending_control.append(('table', 'discarded'))
            return None
        if sql.startswith('SELECT aplicacao, impressao'):
            self._require('pieces')
            rows = [*self.server.pieces, *(change[1] for change in self.pending_control if change[0] == 'piece')]
            return sorted(rows, key=lambda row: (row[0], row[2], row[3]))
        if sql.startswith('SELECT aplicacao, descartada_por'):
            self._require('discarded')
            discarded = dict(self.server.discarded)
            discarded.update({change[1]: change[2] for change in self.pending_control if change[0] == 'discard'})
            return list(discarded.items())
        if sql.startswith('INSERT INTO hermes.aplicacao_trechos'):
            return self._insert_piece(params)
        if sql.startswith('INSERT INTO hermes.aplicacoes_descartadas'):
            self._require('discarded')
            self.pending_control.append(('discard', params[0], params[1]))
            return None
        if 'pg_settings' in sql:
            return [(name, value) for name, value in sorted(self.settings.items()) if name != 'client_encoding']
        if sql.startswith('SELECT pg_catalog.set_config(%s'):
            name, value = params
            self.settings[name] = value
            return [(value,)]

        self._track_setting(sql)
        self.pending.append(sql)
        return None

    def copy(self, sql, data):
        """COPY ... FROM stdin: each data row becomes ``COPY-ROW <entity>: <row>``, as one statement would."""

        self.log.append(sql)
        self.params.append(None)
        if self.aborted:
            raise FakeDatabaseError('current transaction is aborted, commands ignored until end of transaction block', '25P02')
        entity = sql.split()[1]
        rows = []
        for number, row in enumerate(data.splitlines(), 1):
            text = f'COPY-ROW {entity}: {row}'
            if self.interrupt_on and self.interrupt_on in text:
                self._interrupt_seen += 1
                if self._interrupt_seen == self.interrupt_at:
                    raise KeyboardInterrupt
            for fragment, (message, pgcode) in self.failures.items():
                if fragment in text:
                    self.aborted = True
                    raise FakeDatabaseError(message, pgcode, context=f'COPY {entity}, line {number}: "{row}"')
            rows.append(text)
        self.pending.extend(rows)

    def _insert_piece(self, params):
        self._require('pieces')
        if not self.server.errors_column:
            self.aborted = True
            raise FakeDatabaseError('column "erros" of relation "aplicacao_trechos" does not exist', '42703')
        row = tuple(json.loads(value) if index in (1, 8, 9, 10, 11) else value for index, value in enumerate(params))
        key = (row[0], row[2], row[3])
        existing = [*self.server.pieces, *(change[1] for change in self.pending_control if change[0] == 'piece')]
        if any((other[0], other[2], other[3]) == key for other in existing):
            self.aborted = True
            raise FakeDatabaseError('duplicate key value violates unique constraint "aplicacao_trechos_pkey"', '23505')
        self.pending_control.append(('piece', row))
        return None

    def _track_setting(self, sql):
        match = _SET_STATEMENT.match(sql)
        if match:
            value = match.group(2).strip().rstrip(';').strip().strip("'")
            self.settings[match.group(1).lower()] = value
            return
        match = _SET_CONFIG_CALL.search(sql)
        if match:
            self.settings[match.group(1).lower()] = match.group(2)

    # Control place ------------------------------------------------------------

    def _exists(self, name):
        if name == 'schema':
            return self.server.schema or ('schema',) in self.pending_control
        return self.server.tables[name] or ('table', name) in self.pending_control

    def _require(self, table):
        if not self._exists(table):
            self.aborted = True
            raise FakeDatabaseError(f'relation for {table} does not exist', '42P01')

    def _apply_control(self, change):
        if change[0] == 'schema':
            self.server.schema = True
        elif change[0] == 'table':
            self.server.tables[change[1]] = True
        elif change[0] == 'piece':
            self.server.pieces.append(change[1])
        elif change[0] == 'discard':
            self.server.discarded[change[1]] = change[2]
        elif change[0] == 'errors_column':
            self.server.errors_column = True

    # Transactions ---------------------------------------------------------------

    def _savepoint_index(self, name):
        for index in range(len(self.savepoints) - 1, -1, -1):
            if self.savepoints[index][0] == name:
                return index
        raise FakeDatabaseError(f'savepoint "{name}" does not exist', '3B001')

    def _undo_settings(self):
        if self._settings_at_begin is not None:
            self.settings = self._settings_at_begin
        self._settings_at_begin = None

    def _end_transaction(self):
        self.pending = []
        self.pending_control = []
        self.savepoints = []
        self.aborted = False


PIECE_COLUMNS = (
    'aplicacao', 'impressao', 'artefato', 'trecho', 'tarefa', 'inicio', 'fim', 'ultimo', 'estado', 'posicao',
    'contadores', 'erros',
)


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self._rows = []

    def execute(self, sql, params=None):
        rows = self.connection.execute(sql, params)
        if sql == 'SHOW standard_conforming_strings':
            rows = [(self.connection.standard_conforming_strings,)]
        elif sql == 'SHOW ALL':
            rows = [(name, '', '') for name in sorted(self.connection.parameters)]
        self._rows = rows or []

    def copy_expert(self, sql, file):
        self.connection.copy(sql, file.read())

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class Clock:
    """Returns the given datetimes in order, repeating the last one."""

    def __init__(self, *moments):
        self.moments = list(moments)

    def __call__(self):
        if len(self.moments) > 1:
            return self.moments.pop(0)
        return self.moments[0]
