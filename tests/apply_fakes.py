"""Test doubles shared by the applier and report tests."""

import json
import os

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
    ``task`` None for text outside tasks. The checkpoint records one mark per
    task, with positions and sha256 in bytes as the generation records them,
    and every phase closed.
    """

    files = {name: ''.join(text for _, text in parts) for name, parts in layout.items()}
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
        for task, text in parts:
            data = text.encode('utf-8')
            start, start_sha256 = position, digest.hexdigest()
            digest.update(data)
            position += len(data)
            if task is not None:
                marks.append({
                    'name': task, 'sequence': 1, 'start': start, 'start_sha256': start_sha256,
                    'end': position, 'sha256': digest.hexdigest(),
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
    def __init__(self, message, pgcode=None):
        super().__init__(message)
        self.pgcode = pgcode


class FakeConnection:
    """DB-API connection that records statements and simulates a transaction.

    ``failures`` maps a fragment of SQL to ``(message, pgcode)``. A failing
    statement leaves the transaction aborted, as in PostgreSQL: anything but
    ``ROLLBACK TO SAVEPOINT`` fails until the transaction ends. ``pending``
    holds what the open transaction applied and ``committed`` what COMMIT
    kept. ``commit()`` and ``rollback()`` appear in ``log`` as ``<commit>``
    and ``<rollback>``.
    """

    def __init__(
        self,
        failures=None,
        interrupt_on=None,
        commit_error=None,
        standard_conforming_strings='on',
        parameters=None,
    ):
        self.failures = failures or {}
        self.interrupt_on = interrupt_on
        self.commit_error = commit_error
        self.standard_conforming_strings = standard_conforming_strings
        # What SHOW ALL lists: the parameters of this server.
        self.parameters = SERVER_PARAMETERS if parameters is None else parameters
        self.log = []
        self.pending = []
        self.committed = []
        self.savepoints = []
        self.aborted = False
        self.autocommit = True
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def get_dsn_parameters(self):
        return {'host': 'target-db', 'port': '5432', 'dbname': 'tenant', 'user': 'tenant', 'password': 'segredo'}

    def commit(self):
        self.log.append('<commit>')
        if self.commit_error:
            self._end_transaction()
            raise FakeDatabaseError(self.commit_error, '23503')
        self.committed.extend(self.pending)
        self._end_transaction()

    def rollback(self):
        self.log.append('<rollback>')
        self._end_transaction()

    def close(self):
        self.closed = True

    def statements(self):
        """Log without the bookkeeping statements of the applier."""

        return [sql for sql in self.log if not sql.startswith(('SHOW ', 'SAVEPOINT ', 'RELEASE ', 'ROLLBACK TO '))]

    def execute(self, sql):
        self.log.append(sql)
        if self.aborted and not sql.startswith('ROLLBACK TO SAVEPOINT '):
            raise FakeDatabaseError('current transaction is aborted, commands ignored until end of transaction block', '25P02')

        if sql.startswith('SAVEPOINT '):
            self.savepoints.append((sql.split()[-1], len(self.pending)))
        elif sql.startswith('ROLLBACK TO SAVEPOINT '):
            index = self._savepoint_index(sql.split()[-1])
            self.pending = self.pending[:self.savepoints[index][1]]
            del self.savepoints[index + 1:]
            self.aborted = False
        elif sql.startswith('RELEASE SAVEPOINT '):
            del self.savepoints[self._savepoint_index(sql.split()[-1]):]
        elif sql == 'RESET ALL' or sql.startswith('SHOW '):
            pass
        else:
            self._run(sql)

    def _run(self, sql):
        if self.interrupt_on and self.interrupt_on in sql:
            raise KeyboardInterrupt
        for fragment, (message, pgcode) in self.failures.items():
            if fragment in sql:
                self.aborted = True
                raise FakeDatabaseError(message, pgcode)
        self.pending.append(sql)

    def _savepoint_index(self, name):
        for index in range(len(self.savepoints) - 1, -1, -1):
            if self.savepoints[index][0] == name:
                return index
        raise FakeDatabaseError(f'savepoint "{name}" does not exist', '3B001')

    def _end_transaction(self):
        self.pending = []
        self.savepoints = []
        self.aborted = False


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self._row = None

    def execute(self, sql):
        self.connection.execute(sql)
        if sql == 'SHOW standard_conforming_strings':
            self._row = (self.connection.standard_conforming_strings,)
        elif sql == 'SHOW ALL':
            self._rows = [(name, '', '') for name in sorted(self.connection.parameters)]

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class Clock:
    """Returns the given datetimes in order, repeating the last one."""

    def __init__(self, *moments):
        self.moments = list(moments)

    def __call__(self):
        if len(self.moments) > 1:
            return self.moments.pop(0)
        return self.moments[0]
