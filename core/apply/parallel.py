"""Parallel application of the task pieces of a group, in worker threads.

Each worker has its own session of the target adapter, opened the first
time it gets a piece. For each piece, it begins a transaction, restores the
session state of the group start, runs the commands with its own error
policy and a ``PieceCollector`` in place of the report, records the progress
of the piece and commits. The main thread dispatches the pieces whose
earlier conflicting pieces finished, and merges the results into the report
in file order, so the counters, the numbering and the errors file end as in
an application in sequence.
"""

import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from core.application import ProgressRecord, check_capabilities
from core.apply.execution import (
    POLICIES,
    CommandItem,
    CommitFailedError,
    CountedLines,
    rollback_quietly,
    run_command,
)
from core.apply.pieces import read_range
from core.apply.report import _preview


class PieceCollector:
    """Counters and errors of one piece run by a worker, recorded as the report would record them."""

    def __init__(self, file: str):
        self.file = file
        self.executed = 0
        self.skipped = {}
        self.errors = []
        self._started = time.perf_counter()

    def record_executed(self, name: str, count: int = 1):
        self.executed += count

    def record_skipped(self, name: str, reason: str):
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def record_error(self, name: str, number: int, command, exc: BaseException, code=None):
        self.errors.append({
            'number': number,
            'line': command.line,
            'code': code,
            'message': str(exc).strip(),
            'command': _preview(command.text),
        })

    def counters(self) -> dict:
        return {
            'executed': self.executed,
            'errors': len(self.errors),
            'skipped': dict(self.skipped),
            'duration_seconds': round(time.perf_counter() - self._started, 3),
        }


class PieceFailed(Exception):
    """A piece a worker could not commit, with what its collector recorded."""

    def __init__(self, piece, cause: BaseException, counters: dict, errors: list):
        self.piece = piece
        self.cause = cause
        self.counters = counters
        self.errors = errors
        super().__init__(str(cause))


class Workers:
    """Worker threads, each with its own session, kept for the whole application."""

    def __init__(self, count: int, open_session, adapter: str, mode: str, on_error: str, commit: str,
                 batch_size: int):
        self.count = count
        self._open_session = open_session
        self._adapter = adapter
        self._mode = mode
        self._on_error = on_error
        self._commit = commit
        self._batch_size = batch_size
        self._local = threading.local()
        self._sessions = []
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=count, thread_name_prefix='aplicacao')

    def submit(self, *args):
        return self._pool.submit(self._run, *args)

    def cancel(self):
        """Cancel the commands running in the worker sessions, where the adapter can."""

        with self._lock:
            sessions = list(self._sessions)
        for session in sessions:
            cancel = getattr(session, 'cancel', None)
            if cancel is not None:
                try:
                    cancel()
                except Exception:
                    pass

    def close(self):
        self._pool.shutdown(wait=True)
        with self._lock:
            sessions, self._sessions = self._sessions, []
        for session in sessions:
            try:
                session.close()
            except Exception:
                pass

    def _session(self):
        session = getattr(self._local, 'session', None)
        if session is None:
            session = self._open_session()
            with self._lock:
                self._sessions.append(session)
            self._local.session = session
            check_capabilities(session.capabilities, self._adapter, self._mode, self._on_error, self._commit)
        return session

    def _run(self, artifact, piece, state: dict, record_for, stop) -> ProgressRecord:
        """Run one piece in the session of this thread and commit it with its progress record."""

        collector = PieceCollector(piece.file)
        session = None
        try:
            if stop.is_set():
                raise _Stopped()
            session = self._session()
            session.begin()
            session.restore(state)
            policy = POLICIES[self._on_error](session, collector, self._batch_size)
            commands = 0
            with read_range(artifact.path, piece.start, piece.end) as text:
                lines = CountedLines(text)
                for command in session.commands(lines, False, first_line=piece.first_line, source=piece.file):
                    if stop.is_set():
                        raise _Stopped()
                    commands += 1
                    run_command(policy, collector, CommandItem(piece.file, commands, command, piece=piece.label()))
            policy.flush()
            if piece.last_in_file:
                session.end_artifact()
            record = record_for(piece, session.resume_state(), commands, lines.count, collector)
            session.record_progress(record)
            try:
                session.commit()
            except Exception as exc:
                raise CommitFailedError(f'COMMIT de {piece.label()} falhou: {str(exc).strip()}') from exc
            return record
        except BaseException as exc:
            if session is not None:
                rollback_quietly(session)
            raise PieceFailed(piece, exc, collector.counters(), collector.errors) from exc


class _Stopped(Exception):
    """The group stopped before this piece ran: another piece failed or the application was interrupted."""


def run_group(group, workers: Workers, artifacts: dict, state: dict, record_for, on_done, on_merge,
              done: dict = None, last_piece=None, log=None, merged: int = 0):
    """Run the pieces of a group not committed yet and merge every result in file order.

    The first ``merged`` pieces were committed and merged by an earlier
    attempt. ``done`` maps the index of another piece committed by an
    earlier attempt to its record: it is merged without running again. ``on_done(piece,
    record)`` runs in the main thread when a worker commits a piece;
    ``on_merge(piece, record)`` when a result can be merged, every earlier
    piece being merged already. The last piece of the application waits for
    all the others, so the target never holds it before them. On a failure,
    the group stops dispatching, waits for the running pieces, merges what it
    can and raises the ``PieceFailed`` of the first piece that failed.
    """

    log = log or (lambda message: None)
    pieces = group.pieces
    waits = [set(indexes) for indexes in group.waits]
    if last_piece in pieces:
        final = pieces.index(last_piece)
        waits[final] = set(range(len(pieces))) - {final}
    results = dict(done or {})
    finished = set(results) | set(range(merged))
    pending = [index for index in range(len(pieces)) if index not in finished]
    running = {}
    stop = threading.Event()
    failure = None

    def merge_ready():
        nonlocal merged
        while merged < len(pieces) and merged in results:
            on_merge(pieces[merged], results[merged])
            merged += 1

    merge_ready()
    try:
        while pending or running:
            if failure is None:
                for index in list(pending):
                    if len(running) >= workers.count:
                        break
                    if waits[index] <= finished:
                        pending.remove(index)
                        piece = pieces[index]
                        future = workers.submit(artifacts[piece.file], piece, state, record_for, stop)
                        running[future] = index
            if not running:
                break
            completed, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in completed:
                index = running.pop(future)
                try:
                    record = future.result()
                except PieceFailed as exc:
                    if failure is None and not isinstance(exc.cause, _Stopped):
                        failure = exc
                        stop.set()
                    continue
                finished.add(index)
                results[index] = record
                on_done(pieces[index], record)
                log(f'  {pieces[index].label()} confirmado ({len(finished)} de {len(pieces)} do grupo)')
            merge_ready()
    except BaseException:
        stop.set()
        workers.cancel()
        for future, index in list(running.items()):
            try:
                record = future.result()
            except BaseException:
                continue
            # Committed while the others were cancelled: it is on the target.
            on_done(pieces[index], record)
        raise
    if failure is not None:
        raise failure
