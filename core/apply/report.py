"""Report of one application, written inside the run directory.

Each application gets ``aplicacoes/<YYYYmmdd-HHMMSS>-<mode>/`` with:

- ``relatorio.json``: mode, error policy, commit unit, where the commands
  came from, target adapter and connection without password, timestamps,
  result, counters per file and, for an application by pieces, the pieces
  and the attempts;
- ``erros.txt``: one block per failing statement, written as the errors
  happen, so it can be read during a long application.

A resumed application reuses the folder of its first attempt.
"""

import datetime
import json
import os
import time
from dataclasses import dataclass, field

REPORTS_DIR = 'aplicacoes'
# Where the commands came from: the artifact files, or the generation itself (direct output).
ARTIFACTS = 'artifacts'
GENERATION = 'generation'
REPORT_FILE = 'relatorio.json'
ERRORS_FILE = 'erros.txt'
STATEMENT_PREVIEW = 500


@dataclass
class _FileCounters:
    file: str
    started: float
    executed: int = 0
    errors: int = 0
    skipped: dict = field(default_factory=dict)
    duration_seconds: float = None
    # Seconds spent on this file by earlier attempts of a resumed application.
    earlier_seconds: float = 0.0

    def as_dict(self, now: float = None) -> dict:
        duration = self.duration_seconds
        if duration is None and now is not None:
            duration = round(self.earlier_seconds + now - self.started, 3)
        return {
            'file': self.file,
            'executed': self.executed,
            'errors': self.errors,
            'skipped': dict(self.skipped),
            'duration_seconds': duration,
        }


class ApplicationReport:
    """Collects the counters of one application and writes its files.

    ``target`` must not contain the password. ``clock`` exists for tests.
    """

    def __init__(
        self,
        run_dir: str,
        mode: str,
        on_error: str,
        target: dict,
        clock=datetime.datetime.now,
        source: str = ARTIFACTS,
        commit: str = 'single',
        directory: str = None,
    ):
        self.mode = mode
        self.on_error = on_error
        self.source = source
        self.commit = commit
        self.target = dict(target)
        self.result = None
        self.failure = None
        self.error_count = 0
        self.application = None
        self.pieces = None
        self.attempts = []
        self.notes = []
        # A partial application by pieces that confirmed the prepare phase and not the finalize phase.
        self.constraints_may_be_suspended = False

        self._clock = clock
        self.started_at = clock()
        self.finished_at = None
        if directory is None:
            self.directory = _create_directory(
                os.path.join(run_dir, REPORTS_DIR),
                f'{self.started_at:%Y%m%d-%H%M%S}-{mode}',
            )
            errors_mode = 'w'
        else:
            # A resumed application: its folder, with the errors of the earlier attempts.
            os.makedirs(directory, exist_ok=True)
            self.directory = directory
            errors_mode = 'a'
        self._files = {}
        self._errors_file = open(os.path.join(self.directory, ERRORS_FILE), errors_mode, encoding='utf-8')

    @property
    def report_path(self) -> str:
        return os.path.join(self.directory, REPORT_FILE)

    @property
    def errors_path(self) -> str:
        return os.path.join(self.directory, ERRORS_FILE)

    def start_file(self, name: str, restored: dict = None):
        """Start counting a file. ``restored`` has its counters from earlier attempts of a resume."""

        counters = _FileCounters(name, time.perf_counter())
        if restored:
            counters.executed = restored.get('executed', 0)
            counters.errors = restored.get('errors', 0)
            counters.skipped = dict(restored.get('skipped') or {})
            counters.earlier_seconds = restored.get('duration_seconds') or 0.0
        self._files[name] = counters

    def restore_file(self, name: str, counters: dict):
        """A file that earlier attempts of a resume applied to the end."""

        self.start_file(name, counters)
        self._files[name].duration_seconds = counters.get('duration_seconds')

    def end_file(self, name: str):
        counters = self._files[name]
        counters.duration_seconds = round(counters.earlier_seconds + time.perf_counter() - counters.started, 3)

    def file_counters(self, name: str) -> dict:
        """Counters of a file; while it runs, the duration so far."""

        return self._files[name].as_dict(time.perf_counter())

    def restore_errors(self, count: int, offset: int = None):
        """Errors of the confirmed pieces of a resume, and ``erros.txt`` cut where the last of them left it."""

        self.error_count = count
        if offset is not None:
            self._errors_file.flush()
            self._errors_file.truncate(offset)
            self._errors_file.seek(offset)

    def errors_offset(self) -> int:
        self._errors_file.flush()
        return self._errors_file.tell()

    def set_pieces(self, total: int, committed: int = 0, last: dict = None):
        self.pieces = {'total': total, 'committed': committed, 'last': last}

    def record_piece(self, piece):
        self.pieces['committed'] += 1
        self.pieces['last'] = {'file': piece.file, 'piece': piece.index, 'task': piece.task}

    def record_executed(self, name: str, count: int = 1):
        self._files[name].executed += count

    def record_skipped(self, name: str, reason: str):
        skipped = self._files[name].skipped
        skipped[reason] = skipped.get(reason, 0) + 1

    def record_error(self, name: str, number: int, command, exc: BaseException, code=None):
        """Write one failing command. ``code`` is the error code given by the target adapter."""

        self._files[name].errors += 1
        self.error_count += 1
        self._write_error(f'{name}, comando {number}', command.line, code, str(exc).strip(), _preview(command.text))

    def merge_piece(self, name: str, counters: dict, errors: list, command_offset: int):
        """Add the results of a piece run by a worker, its commands numbered after ``command_offset``.

        Called in file order, so the counters and the errors file end as in
        an application in sequence.
        """

        self._add_counters(name, counters)
        for entry in errors:
            self._write_error(
                f"{name}, comando {command_offset + entry['number']}", entry['line'], entry['code'],
                entry['message'], entry['command'],
            )

    def write_errors(self, name: str, errors: list, command_offset: int):
        """Write again the errors of a merged piece, on resume, without counting them again."""

        for entry in errors:
            self._write_error(
                f"{name}, comando {command_offset + entry['number']}", entry['line'], entry['code'],
                entry['message'], entry['command'],
            )

    def add_failed_piece(self, name: str, piece_label: str, counters: dict, errors: list):
        """Add the results of a piece a worker could not commit, numbered within the piece."""

        self._add_counters(name, counters)
        for entry in errors:
            self._write_error(
                f"{piece_label}, comando {entry['number']} do trecho", entry['line'], entry['code'],
                entry['message'], entry['command'],
            )

    def _add_counters(self, name: str, counters: dict):
        file = self._files[name]
        file.executed += counters.get('executed', 0)
        file.errors += counters.get('errors', 0)
        self.error_count += counters.get('errors', 0)
        for reason, count in (counters.get('skipped') or {}).items():
            file.skipped[reason] = file.skipped.get(reason, 0) + count

    def _write_error(self, where: str, line: int, code, message: str, command_text: str):
        code_text = f'código {code}' if code else 'sem código'
        self._errors_file.write(f'== {where}, linha {line}, {code_text}\n{message}\n-- comando:\n{command_text}\n\n')
        self._errors_file.flush()

    def finish(self, result: str, failure: str = None):
        self.result = result
        self.failure = failure
        self.finished_at = self._clock()

        now = time.perf_counter()
        for counters in self._files.values():
            if counters.duration_seconds is None:
                counters.duration_seconds = round(counters.earlier_seconds + now - counters.started, 3)

        self._errors_file.close()
        with open(self.report_path, 'w', encoding='utf-8') as report_file:
            json.dump(self.as_dict(), report_file, indent=2, ensure_ascii=False)
            report_file.write('\n')

    def as_dict(self) -> dict:
        return {
            'application': self.application,
            'mode': self.mode,
            'on_error': self.on_error,
            'commit': self.commit,
            'source': self.source,
            'target': self.target,
            'started_at': self.started_at.isoformat(timespec='seconds'),
            'finished_at': self.finished_at.isoformat(timespec='seconds') if self.finished_at else None,
            'result': self.result,
            'failure': self.failure,
            'errors': self.error_count,
            'files': [counters.as_dict() for counters in self._files.values()],
            'pieces': self.pieces,
            'attempts': self.attempts,
            'notes': self.notes,
            'constraints_may_be_suspended': self.constraints_may_be_suspended,
        }


def _create_directory(parent: str, name: str) -> str:
    os.makedirs(parent, exist_ok=True)
    candidate = name
    suffix = 1
    while True:
        path = os.path.join(parent, candidate)
        try:
            os.mkdir(path)
            return path
        except FileExistsError:
            suffix += 1
            candidate = f'{name}-{suffix}'


def _preview(text: str) -> str:
    if len(text) <= STATEMENT_PREVIEW:
        return text
    return f'{text[:STATEMENT_PREVIEW]} ... [truncado, {len(text)} caracteres]'
