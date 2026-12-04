"""Application session of the PostgreSQL target adapter.

Everything the applier does that only makes sense in PostgreSQL lives here:
splitting ``.sql`` artifacts with the server lexical rules, the statements
that are counted instead of executed, ``RESET ALL`` between artifacts,
savepoints and the ``SQLSTATE`` of an error.

It is also where versions meet: a pg_dump newer than the target writes
settings the target does not have, such as ``transaction_timeout`` (17) on a
16 server. The session reads the parameters of the server once and skips a
``SET`` or ``set_config`` of a parameter the server does not know.
"""

import io
import json
import re
from dataclasses import dataclass

from core.adapters.postgres_splitter import (
    COPY_FROM_STDIN,
    META_COMMAND,
    split_sql,
    standard_conforming_strings_after,
)
from core.application import Capabilities, Command, CommandPartError, ProgressRecord, TargetProgress

CAPABILITIES = Capabilities(transactions=True, savepoints=True, suspend_constraints=True, progress=True)

# Control place of the applications by pieces. Always qualified: pg_dump leaves search_path empty.
CONTROL_SCHEMA = 'hermes'
_CONTROL_EXISTS = (
    "SELECT pg_catalog.to_regnamespace('hermes') IS NOT NULL, "
    "pg_catalog.to_regclass('hermes.aplicacao_trechos') IS NOT NULL, "
    "pg_catalog.to_regclass('hermes.aplicacoes_descartadas') IS NOT NULL"
)
_CREATE_SCHEMA = 'CREATE SCHEMA IF NOT EXISTS hermes'
_CREATE_PIECES = (
    'CREATE TABLE IF NOT EXISTS hermes.aplicacao_trechos ('
    'aplicacao text NOT NULL, impressao jsonb NOT NULL, artefato text NOT NULL, trecho integer NOT NULL, '
    'tarefa text, inicio bigint NOT NULL, fim bigint NOT NULL, ultimo boolean NOT NULL, '
    'estado jsonb NOT NULL, posicao jsonb NOT NULL, contadores jsonb NOT NULL, '
    "erros jsonb NOT NULL DEFAULT '[]'::jsonb, "
    'confirmado_em timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp(), '
    'PRIMARY KEY (aplicacao, artefato, trecho))'
)
_CREATE_DISCARDED = (
    'CREATE TABLE IF NOT EXISTS hermes.aplicacoes_descartadas ('
    'aplicacao text PRIMARY KEY, descartada_por text NOT NULL, '
    'descartada_em timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp())'
)
_SELECT_PIECES = (
    'SELECT aplicacao, impressao, artefato, trecho, tarefa, inicio, fim, ultimo, estado, posicao, contadores, erros '
    'FROM hermes.aplicacao_trechos ORDER BY aplicacao, artefato, trecho'
)
# A control table created before the parallel application has no column for the errors of a piece.
_ERRORS_COLUMN_EXISTS = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid = 'hermes.aplicacao_trechos'::regclass "
    "AND attname = 'erros' AND NOT attisdropped)"
)
_ADD_ERRORS_COLUMN = (
    "ALTER TABLE hermes.aplicacao_trechos ADD COLUMN IF NOT EXISTS erros jsonb NOT NULL DEFAULT '[]'::jsonb"
)
_SELECT_DISCARDED = 'SELECT aplicacao, descartada_por FROM hermes.aplicacoes_descartadas'
_INSERT_PIECE = (
    'INSERT INTO hermes.aplicacao_trechos '
    '(aplicacao, impressao, artefato, trecho, tarefa, inicio, fim, ultimo, estado, posicao, contadores, erros) '
    'VALUES (%s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb)'
)
_INSERT_DISCARDED = 'INSERT INTO hermes.aplicacoes_descartadas (aplicacao, descartada_por) VALUES (%s, %s)'
# Settings changed by SET or set_config in the session. client_encoding belongs to _open().
_SESSION_SETTINGS = (
    "SELECT name, setting FROM pg_catalog.pg_settings "
    "WHERE source = 'session' AND name <> 'client_encoding' ORDER BY name"
)
_RESTORE_SETTING = 'SELECT pg_catalog.set_config(%s, %s, false)'

_TRANSACTION_CONTROL = re.compile(r'(?:BEGIN|START\s+TRANSACTION|COMMIT|END|ROLLBACK|ABORT)\b', re.IGNORECASE)
_SEQUENCE_CHANGE = re.compile(r'SELECT\s+(?:pg_catalog\s*\.\s*)?setval\s*\(', re.IGNORECASE)
# Only the text format of COPY: binary and CSV data would be read with other rules.
_COPY_OTHER_FORMAT = re.compile(r'\b(?:BINARY|CSV)\b', re.IGNORECASE)
# Row of a failing COPY in the CONTEXT of the error, in English or Portuguese messages.
_COPY_ERROR_ROW = re.compile(r'COPY \S+, (?:line|linha) (\d+)')
# SET [SESSION | LOCAL] name = value / TO value. SET TIME ZONE, SET ROLE and
# SET TRANSACTION do not match, because no "=" or TO follows the first word.
_SET_PARAMETER = re.compile(r'SET\s+(?:SESSION\s+|LOCAL\s+)?([A-Za-z_][\w.]*)\s*(?:=|TO\b)', re.IGNORECASE)
_SET_CONFIG = re.compile(r"SELECT\s+(?:pg_catalog\s*\.\s*)?set_config\s*\(\s*'([^']+)'", re.IGNORECASE)


@dataclass(frozen=True)
class CopyData:
    """Data rows of a COPY block, with their line endings, the first of them on ``first_line``."""

    lines: tuple
    first_line: int


class PostgresSession:
    """One psycopg2 connection used for one application, in a single transaction."""

    capabilities = CAPABILITIES
    # Every command runs when execute() is called.
    pending = 0

    def __init__(self, connection, waits_between_commands: bool = False):
        self.connection = connection
        # The direct output takes time between commands: the server must not
        # end the session for being idle inside the transaction.
        self.waits_between_commands = waits_between_commands
        self._cursor = None
        # Value of the server, and value after the commands read so far.
        self._server_standard_conforming_strings = None
        self._standard_conforming_strings = None
        self._parameters = None

    def describe(self) -> dict:
        # get_dsn_parameters() already leaves the password out. Picking the
        # keys keeps it out even if a driver includes it.
        parameters = self.connection.get_dsn_parameters()
        return {
            'adapter': 'postgres',
            'host': parameters.get('host'),
            'port': parameters.get('port'),
            'database': parameters.get('dbname'),
            'user': parameters.get('user'),
        }

    def begin(self):
        """Start a transaction. An application by pieces calls it again after each commit."""

        # psycopg2 opens the transaction on the first statement.
        self._open()

    def _open(self):
        """Prepare the connection once: encoding, transaction mode and the settings of the server.

        Read again after a commit, in the middle of an artifact, the setting
        would be the one a SET of the artifact left, and end_artifact() would
        go back to the wrong value.
        """

        if self._cursor is not None:
            return
        # The generated files and pg_dump -E utf-8 are UTF-8.
        set_encoding = getattr(self.connection, 'set_client_encoding', None)
        if set_encoding is not None:
            set_encoding('UTF8')
        self.connection.autocommit = False
        self._cursor = self.connection.cursor()
        self._cursor.execute('SHOW standard_conforming_strings')
        self._server_standard_conforming_strings = self._cursor.fetchone()[0] == 'on'
        self._standard_conforming_strings = self._server_standard_conforming_strings
        self._cursor.execute('SHOW ALL')
        self._parameters = {row[0].lower() for row in self._cursor.fetchall()}
        self._keep_idle_session()

    def commands(self, lines, dry_run: bool, first_line: int = 1, source: str = None):
        statements = split_sql(
            lines,
            source=source or '<sql>',
            standard_conforming_strings=self._standard_conforming_strings,
            first_line=first_line,
            reset_standard_conforming_strings=self._server_standard_conforming_strings,
        )
        for statement in statements:
            # A later call reads with the setting this text left, as one file would.
            self._standard_conforming_strings = standard_conforming_strings_after(
                statement.text, self._standard_conforming_strings, self._server_standard_conforming_strings,
            )
            yield _command(statement, dry_run, self._parameters)

    def execute(self, command: Command):
        if isinstance(command.payload, CopyData):
            self._copy(command)
            return
        self._cursor.execute(command.text)

    def parts(self, command: Command) -> list:
        """A COPY block as blocks of one row, each with its line; any other command as it is."""

        data = command.payload
        if not isinstance(data, CopyData) or len(data.lines) < 2:
            return [command]
        return [
            Command(command.text, data.first_line + index, payload=CopyData((line,), data.first_line + index))
            for index, line in enumerate(data.lines)
        ]

    def _copy(self, command: Command):
        data = command.payload
        try:
            self._cursor.copy_expert(command.text, io.StringIO(''.join(data.lines)))
        except Exception as exc:
            row = _copy_error_row(exc)
            if row is None or not 1 <= row <= len(data.lines):
                raise
            line = data.lines[row - 1]
            part = Command(line.rstrip('\r\n'), data.first_line + row - 1, payload=CopyData((line,), data.first_line + row - 1))
            raise CommandPartError(part, exc) from exc

    def flush(self):
        pass

    def savepoint(self, name: str):
        self._cursor.execute(f'SAVEPOINT {name}')

    def rollback_to(self, name: str):
        self._cursor.execute(f'ROLLBACK TO SAVEPOINT {name}')

    def release(self, name: str):
        self._cursor.execute(f'RELEASE SAVEPOINT {name}')

    def end_artifact(self):
        # Each artifact used to run in its own psql session. Settings changed
        # by one (search_path from pg_dump) must not reach the next.
        self._cursor.execute('RESET ALL')
        self._standard_conforming_strings = self._server_standard_conforming_strings
        self._keep_idle_session()

    def _keep_idle_session(self):
        # SET, not a connection option: RESET ALL undoes it, so it runs again after each one.
        if self.waits_between_commands:
            self._cursor.execute('SET idle_in_transaction_session_timeout = 0')

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def error_code(self, exc: BaseException):
        return getattr(exc, 'pgcode', None)

    def close(self):
        self.connection.close()

    def cancel(self):
        """Cancel the command running on this connection, from another thread."""

        self.connection.cancel()

    # Progress -----------------------------------------------------------------

    def prepare_progress(self):
        """Create the schema and the tables that are missing, then commit.

        Only what is missing: a DBA may create them beforehand and give the
        load user only INSERT and SELECT, without CREATE on the database.
        """

        self._open()
        schema, pieces, discarded = self._control_exists()
        if not schema:
            self._cursor.execute(_CREATE_SCHEMA)
        if not pieces:
            self._cursor.execute(_CREATE_PIECES)
        else:
            self._cursor.execute(_ERRORS_COLUMN_EXISTS)
            if not _values(self._cursor.fetchone())[0]:
                self._cursor.execute(_ADD_ERRORS_COLUMN)
        if not discarded:
            self._cursor.execute(_CREATE_DISCARDED)
        self.connection.commit()

    def read_progress(self) -> TargetProgress:
        self._open()
        _, pieces, discarded = self._control_exists()
        if not pieces:
            return TargetProgress()
        self._cursor.execute(_SELECT_PIECES)
        records = tuple(ProgressRecord(*_from_json_columns(_values(row))) for row in self._cursor.fetchall())
        discarded_by = {}
        if discarded:
            self._cursor.execute(_SELECT_DISCARDED)
            discarded_by = {name: by for name, by in (_values(row) for row in self._cursor.fetchall())}
        return TargetProgress(records, discarded_by)

    def record_progress(self, record: ProgressRecord):
        self._cursor.execute(_INSERT_PIECE, (
            record.application, json.dumps(record.fingerprint), record.file, record.piece, record.task,
            record.start, record.end, record.last, json.dumps(record.state), json.dumps(record.position),
            json.dumps(record.counters), json.dumps(list(record.errors)),
        ))

    def record_discard(self, application: str, discarded_by: str):
        self._cursor.execute(_INSERT_DISCARDED, (application, discarded_by))

    def resume_state(self) -> dict:
        """The settings of the session and the standard_conforming_strings of the splitter."""

        self._cursor.execute(_SESSION_SETTINGS)
        settings = [[name, setting] for name, setting in (_values(row) for row in self._cursor.fetchall())]
        return {'standard_conforming_strings': self._standard_conforming_strings, 'settings': settings}

    def restore(self, state: dict):
        for name, setting in state.get('settings', ()):
            # pg_settings has each value as set_config takes it back, the empty search_path of pg_dump included.
            self._cursor.execute(_RESTORE_SETTING, (name, setting))
        self._standard_conforming_strings = state.get(
            'standard_conforming_strings', self._server_standard_conforming_strings,
        )

    def _control_exists(self):
        self._cursor.execute(_CONTROL_EXISTS)
        return tuple(bool(value) for value in _values(self._cursor.fetchone()))


def _values(row) -> tuple:
    return tuple(row.values()) if isinstance(row, dict) else tuple(row)


def _from_json_columns(values: tuple) -> tuple:
    """Columns of a piece row, with the jsonb ones as Python values whatever the driver returned."""

    json_columns = {1, 8, 9, 10, 11}
    return tuple(
        json.loads(value) if index in json_columns and isinstance(value, str) else value
        for index, value in enumerate(values)
    )


def _command(statement, dry_run: bool, parameters) -> Command:
    text = statement.text
    if statement.kind == META_COMMAND:
        return Command(text, statement.line, skip='meta_command')
    # A setting of a newer server version would fail the whole application.
    parameter = _set_parameter(text)
    if parameter is not None and parameters is not None and parameter.lower() not in parameters:
        return Command(text, statement.line, skip='unknown_setting')
    # A COMMIT from pg_dump around large objects would end the transaction early.
    if _TRANSACTION_CONTROL.match(text):
        return Command(text, statement.line, skip='transaction_control')
    # setval is not undone by ROLLBACK, so a dry run must not call it.
    if dry_run and _SEQUENCE_CHANGE.match(text):
        return Command(text, statement.line, skip='sequence_change')
    if statement.data is not None:
        options = COPY_FROM_STDIN.sub('', text, count=1)
        if _COPY_OTHER_FORMAT.search(options) or re.match(r'COPY\s+BINARY\b', text, re.IGNORECASE):
            return Command(text, statement.line, error='COPY ... FROM stdin só é aceito no formato texto.')
        data = CopyData(statement.data, statement.data_line)
        return Command(text, statement.line, payload=data, count=len(statement.data))
    return Command(text, statement.line)


def _copy_error_row(exc: BaseException):
    """Row of the COPY block named in the CONTEXT of a server error, or None."""

    diag = getattr(exc, 'diag', None)
    context = getattr(diag, 'context', None) or ''
    match = _COPY_ERROR_ROW.search(context)
    return int(match.group(1)) if match else None


def _set_parameter(text: str):
    """Parameter changed by a SET or set_config statement, or None for any other statement."""

    match = _SET_PARAMETER.match(text) or _SET_CONFIG.match(text)
    return match.group(1) if match else None
