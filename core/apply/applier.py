"""Apply the artifacts of a generated run, in one transaction or committing by piece.

The applier runs the artifacts listed in the manifest in phase order, in one
session of the target adapter. It knows no database language: the session
reads each artifact into commands, marks the ones it does not execute and
runs the others. Modes and error policies come from ``core.apply.execution``,
shared with the direct database output.

With the commit unit ``single`` everything runs in one transaction. With
``phase`` and ``task`` each piece of the plan (``core.apply.pieces``) is
committed with its progress record, which goes to the target in the same
transaction (``core.apply.progress``).
"""

import os
from dataclasses import dataclass
from typing import Callable

from core.adapters.registry import resolve_adapter
from core.application import CapabilityError, ProgressRecord, TargetProgress, check_capabilities
from core.apply.execution import (
    APPLY,
    DEFAULT_BATCH_SIZE,
    DRY_RUN,
    EXPECTED_FAILURES,
    FAILED,
    PARTIAL,
    POLICIES,
    SINGLE,
    CommandItem,
    CountedLines,
    describe_unexpected,
    resolve_mode,
    rollback_quietly,
    run_command,
    summarize_file,
)
from core.apply.pieces import plan_pieces, read_range
from core.apply.progress import (
    ApplicationProgress,
    PieceTransactions,
    ResumePoint,
    SingleTransaction,
    application_id,
    check_incomplete,
    compute_fingerprint,
)
from core.apply.report import ApplicationReport
from core.apply.run import GeneratedRun, IncompleteRunError

DEFAULT_PROGRESS_EVERY = 50000

PIECE_WARNING = (
    'Commit por {unit}: cada trecho fica no destino quando é confirmado. O TRUNCATE da preparação fica '
    'definitivo no primeiro COMMIT, e quem ler o destino durante a aplicação vê a carga pela metade.'
)


# ---------------------------------------------------------------------------
# Applier
# ---------------------------------------------------------------------------


class ArtifactApplier:
    """Applies the artifacts of a generated run to the target, in one session.

    ``run`` is the run directory or a loaded ``GeneratedRun``. The target
    adapter comes from the manifest. Its declared capabilities pick the
    default error policy and refuse a mode or policy the target cannot
    honor, before any connection. ``open_session`` is called without
    arguments and returns a ``TargetSession`` of that adapter. It is called
    only after the run was checked, so an incomplete run never connects.

    ``log`` receives progress messages: the start and the counters of each
    artifact, and a line every ``progress_every`` commands read.

    ``commit`` is the commit unit. Every new application reads the progress
    on the target and refuses a target with an incomplete application by
    pieces, unless ``discard_incomplete`` records it as discarded.
    """

    def __init__(
        self,
        run,
        open_session: Callable,
        mode: str = APPLY,
        on_error: str = None,
        commit: str = SINGLE,
        discard_incomplete: bool = False,
        batch_size: int = DEFAULT_BATCH_SIZE,
        report_clock=None,
        log: Callable[[str], None] = None,
        progress_every: int = DEFAULT_PROGRESS_EVERY,
    ):
        if batch_size < 1 or progress_every < 1:
            raise ValueError('batch_size e progress_every precisam ser maiores que zero')

        self.run = run if isinstance(run, GeneratedRun) else GeneratedRun.load(run)
        self.adapter = resolve_adapter(self.run.target_adapter, 'target')
        self.capabilities = getattr(self.adapter, 'capabilities', None)
        if self.capabilities is None or not callable(getattr(self.adapter, 'session', None)):
            raise CapabilityError(f"O adapter '{self.run.target_adapter}' não aplica artefatos: falta session().")
        self._check_formats()

        self._mode, self.on_error = resolve_mode(mode, on_error, self.capabilities, self.run.target_adapter, commit)
        self.commit = commit
        self.discard_incomplete = discard_incomplete
        self.plan = plan_pieces(self.run, commit)
        self.fingerprint = None if commit == SINGLE else compute_fingerprint(self.run, self.plan, commit, self.on_error)
        self.report = None

        self.run_dir = self.run.run_dir
        self.mode = mode
        self.batch_size = batch_size
        self.progress_every = progress_every
        self._open_session = open_session
        self._report_options = {'clock': report_clock} if report_clock else {}
        self._log = log or (lambda message: None)

    def _check_formats(self):
        expected = self.adapter.artifact_format.name
        for artifact in self.run.artifacts:
            if artifact.format != expected:
                raise IncompleteRunError(
                    f"{self.run.run_dir}: {artifact.name} tem formato {artifact.format!r}, "
                    f"mas o adapter '{self.run.target_adapter}' lê {expected!r}."
                )

    @property
    def by_pieces(self) -> bool:
        return self.commit != SINGLE

    def apply(self) -> ApplicationReport:
        """Apply the run and return its report.

        Expected failures (a command under ``stop``, an unsupported command,
        a failed commit, a capability the session lacks, an incomplete
        application on the target) end with result ``failed``, or
        ``partial`` when a piece was committed, and no exception. Anything
        else, including an interruption, also rolls back the transaction in
        progress and writes the report, then propagates. The report stays in
        ``self.report``.
        """

        session = self._open_session()
        try:
            return self._apply(session)
        finally:
            session.close()

    def _apply(self, session) -> ApplicationReport:
        report = ApplicationReport(
            self.run_dir, self.mode, self.on_error, session.describe(), commit=self.commit, **self._report_options,
        )
        self.report = report
        report.application = application_id(self.run_dir, report.directory)
        report.set_pieces(len(self.plan.pieces))
        report.notes.extend(f'{file}: um trecho só, porque {reason}' for file, reason in self.plan.notes)
        progress = None
        transactions = None

        try:
            # The session may know less than the declaration (a MongoDB server outside a replica set).
            check_capabilities(session.capabilities, self.run.target_adapter, self.mode, self.on_error, self.commit)
            if self.by_pieces:
                progress = ApplicationProgress.start(report.directory, report.application, self.fingerprint)
                session.prepare_progress()
            session.begin()
            self._check_target(session, report)
            transactions = self._transactions(session, report, progress)
            self._apply_artifacts(session, report, transactions, ResumePoint())
            result = transactions.finish()
        except EXPECTED_FAILURES as exc:
            rollback_quietly(session)
            self._finish(report, progress, _failed_result(transactions), str(exc))
        except BaseException as exc:
            rollback_quietly(session)
            self._finish(report, progress, _failed_result(transactions), describe_unexpected(exc))
            raise
        else:
            self._finish(report, progress, result)
        return report

    def _check_target(self, session, report: ApplicationReport):
        """Refuse a target with an incomplete application, or discard it in this transaction."""

        target = session.read_progress() if session.capabilities.progress else TargetProgress()
        for name in check_incomplete(target, session, report.application, self.run_dir, self.discard_incomplete):
            report.notes.append(f'aplicação incompleta descartada: {name}')
            self._log(f'[AVISO] Aplicação incompleta descartada: {name}')

    def _transactions(self, session, report: ApplicationReport, progress):
        for note in report.notes:
            if note.startswith(tuple(artifact.name for artifact in self.run.artifacts)):
                self._log(f'[AVISO] {note}')
        if not self.by_pieces:
            return SingleTransaction(session, self._mode)
        self._log(PIECE_WARNING.format(unit=self.commit))
        self._log(f'{len(self.plan.pieces)} trechos em {len(self.run.artifacts)} artefatos.')
        return PieceTransactions(session, progress, report, self.commit, self.plan.pieces[-1])

    def _finish(self, report: ApplicationReport, progress, result: str, failure: str = None):
        if progress is not None:
            progress.finish(result, failure)
            report.attempts = progress.attempts
            progress.release()
        report.finish(result, failure)

    def _apply_artifacts(self, session, report: ApplicationReport, transactions, point: ResumePoint):
        policy = POLICIES[self.on_error](session, report, self.batch_size)
        dry_run = self.mode == DRY_RUN

        for artifact in self.run.artifacts:
            pieces = [piece for piece in self.plan.of(artifact.name) if (piece.file, piece.index) not in point.confirmed]
            if not pieces:
                # Applied to the end by earlier attempts of a resume.
                report.restore_file(artifact.name, point.counters[artifact.name])
                continue
            position = point.positions.get(artifact.name)
            reading = Reading(position['command'], position['line']) if position else Reading()
            resumed = f', a partir de {pieces[0].label()}' if position else ''
            self._log(f'Aplicando {artifact.name}{resumed}')
            report.start_file(artifact.name, point.counters.get(artifact.name))
            for piece in pieces:
                self._apply_piece(session, policy, report, artifact, piece.start, piece.end, reading, dry_run)
                policy.flush()
                if piece.last_in_file:
                    session.end_artifact()
                    report.end_file(artifact.name)
                transactions.after_piece(
                    piece, lambda piece, last: self._record(session, report, piece, reading, last),
                )
            self._log(summarize_file(report.file_counters(artifact.name)))

    def _record(self, session, report: ApplicationReport, piece, reading: 'Reading', last: bool) -> ProgressRecord:
        """Progress record of a piece whose commands all ran, in the transaction of the piece."""

        return ProgressRecord(
            application=report.application,
            fingerprint=self.fingerprint,
            file=piece.file,
            piece=piece.index,
            task=piece.task,
            start=piece.start,
            end=piece.end,
            last=last,
            state=session.resume_state(),
            position={'command': reading.command, 'line': reading.line, 'errors_offset': report.errors_offset()},
            counters=report.file_counters(piece.file),
        )

    def _apply_piece(self, session, policy, report, artifact, start: int, end: int, reading: 'Reading', dry_run: bool):
        """Run the commands of the bytes ``[start, end)`` of an artifact, numbered from ``reading``."""

        # Read without newline translation: a \r\n inside a literal must reach the target as it is.
        with read_range(artifact.path, start, end) as text:
            lines = CountedLines(text)
            for command in session.commands(lines, dry_run, first_line=reading.line, source=artifact.name):
                reading.command += 1
                run_command(policy, report, CommandItem(artifact.name, reading.command, command))
                if reading.command % self.progress_every == 0:
                    self._log(f'  {artifact.name}: {reading.command} comandos lidos')
        reading.line += lines.count


@dataclass
class Reading:
    """Where the reading of an artifact is: the last command number and the next line."""

    command: int = 0
    line: int = 1


def _failed_result(transactions) -> str:
    """``partial`` when pieces were committed before the failure, ``failed`` otherwise."""

    return PARTIAL if transactions is not None and transactions.committed else FAILED

