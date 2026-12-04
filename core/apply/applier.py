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
    COMMITTED,
    DEFAULT_BATCH_SIZE,
    DRY_RUN,
    EXPECTED_FAILURES,
    FAILED,
    PARTIAL,
    POLICIES,
    SINGLE,
    TASK,
    CommandItem,
    CountedLines,
    describe_unexpected,
    resolve_mode,
    rollback_quietly,
    run_command,
    summarize_file,
)
from core.apply.parallel import PieceFailed, Workers, run_group
from core.apply.pieces import Group, plan_pieces, plan_steps, read_range, unknown_writes
from core.apply.progress import (
    ApplicationProgress,
    ApplicationResumeError,
    PieceTransactions,
    ProgressConflictError,
    ResumePoint,
    SingleTransaction,
    application_id,
    check_incomplete,
    compute_fingerprint,
    fingerprint_differences,
    read_mirror,
    resume_point,
)
from core.apply.report import REPORTS_DIR, ApplicationReport
from core.apply.run import GeneratedRun, IncompleteRunError
from core.artifacts import PHASES

DEFAULT_PROGRESS_EVERY = 50000
# The phase that suspends the constraints of the target; the last one resumes them.
PREPARE_PHASE = 'prepare_target'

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
    default error policy and refuse a mode, policy or commit unit the target
    cannot honor, before any connection. ``open_session`` is called without
    arguments and returns a ``TargetSession`` of that adapter. It is called
    only after the run was checked, so an incomplete run never connects.

    ``log`` receives progress messages: the start and the counters of each
    artifact, and a line every ``progress_every`` commands read.

    ``commit`` is the commit unit, ``single`` by default. Every new
    application reads the progress on the target and refuses a target with
    an incomplete application by pieces, unless ``discard_incomplete``
    records it as discarded. ``resume`` names the folder, in
    ``aplicacoes/``, of an application by pieces to resume; ``commit`` and
    ``on_error`` then come from its first attempt and, when given, must be
    the same.
    """

    def __init__(
        self,
        run,
        open_session: Callable,
        mode: str = APPLY,
        on_error: str = None,
        commit: str = None,
        resume: str = None,
        discard_incomplete: bool = False,
        batch_size: int = DEFAULT_BATCH_SIZE,
        report_clock=None,
        log: Callable[[str], None] = None,
        progress_every: int = DEFAULT_PROGRESS_EVERY,
        workers: int = 1,
    ):
        if batch_size < 1 or progress_every < 1:
            raise ValueError('batch_size e progress_every precisam ser maiores que zero')
        if workers < 1:
            raise ValueError('workers precisa ser 1 ou mais')

        self.run = run if isinstance(run, GeneratedRun) else GeneratedRun.load(run)
        self.adapter = resolve_adapter(self.run.target_adapter, 'target')
        self.capabilities = getattr(self.adapter, 'capabilities', None)
        if self.capabilities is None or not callable(getattr(self.adapter, 'session', None)):
            raise CapabilityError(f"O adapter '{self.run.target_adapter}' não aplica artefatos: falta session().")
        self._check_formats()

        self.run_dir = self.run.run_dir
        self.mode = mode
        self.discard_incomplete = discard_incomplete
        self.resume = resume
        self.batch_size = batch_size
        self.progress_every = progress_every
        self.workers = workers
        self.report = None
        self.on_error = None
        self.commit = None
        self.plan = None
        self.fingerprint = None
        self._open_session = open_session
        self._report_options = {'clock': report_clock} if report_clock else {}
        self._log = log or (lambda message: None)
        self._resume_dir = None
        self._mirror_found = False
        self._requested = (on_error, commit)

        if resume is None:
            self._configure(on_error, commit or SINGLE)
        else:
            self._prepare_resume(on_error, commit)

    def _check_formats(self):
        expected = self.adapter.artifact_format.name
        for artifact in self.run.artifacts:
            if artifact.format != expected:
                raise IncompleteRunError(
                    f"{self.run.run_dir}: {artifact.name} tem formato {artifact.format!r}, "
                    f"mas o adapter '{self.run.target_adapter}' lê {expected!r}."
                )

    def _configure(self, on_error: str, commit: str):
        """Mode, policy, commit unit, piece plan and fingerprint, refusing what the target cannot honor."""

        if self.workers > 1 and (self.mode != APPLY or commit != TASK):
            raise ValueError(f'mais de um worker exige o {APPLY} com --commit {TASK}.')
        self._mode, self.on_error = resolve_mode(self.mode, on_error, self.capabilities, self.run.target_adapter, commit)
        self.commit = commit
        self.plan = plan_pieces(self.run, commit)
        self.fingerprint = None if commit == SINGLE else compute_fingerprint(self.run, self.plan, commit, self.on_error)

    def _prepare_resume(self, on_error: str, commit: str):
        """Check what can be checked before connecting: the folder, the mirror and the fingerprint."""

        if self.mode != APPLY:
            raise ValueError(f'só o {APPLY} retoma uma aplicação: o {DRY_RUN} não deixa trechos no destino.')
        if self.discard_incomplete:
            raise ValueError('--discard-incomplete não combina com --resume: a retomada continua a aplicação incompleta.')
        if commit == SINGLE:
            raise ValueError(f'uma aplicação com --commit {SINGLE} não tem trechos para retomar.')
        if not self.resume or os.path.basename(self.resume) != self.resume or self.resume in ('.', '..'):
            raise ApplicationResumeError(f'{self.resume!r} não é o nome de uma pasta em {REPORTS_DIR}/.')

        self._resume_dir = os.path.join(self.run_dir, REPORTS_DIR, self.resume)
        mirror = read_mirror(self._resume_dir)
        if mirror is None:
            # The settings of the first attempt come from the target, after connecting.
            return
        self._mirror_found = True
        if mirror.get('status') == COMMITTED:
            raise ApplicationResumeError(f'A aplicação {self.resume} já terminou com {COMMITTED}: não há o que retomar.')
        stored = mirror['fingerprint']
        self._check_requested(stored, ApplicationResumeError)
        self._configure(stored['on_error'], stored['commit'])
        self._check_fingerprint(stored, ApplicationResumeError)

    def _check_requested(self, stored: dict, error):
        on_error, commit = self._requested
        for label, requested, recorded in (
            ('unidade de commit', commit, stored['commit']),
            ('política de erro', on_error, stored['on_error']),
        ):
            if requested is not None and requested != recorded:
                raise error(
                    f'A aplicação {self.resume} usou {label} {recorded} na primeira tentativa; a retomada pediu {requested}.'
                )

    def _check_fingerprint(self, stored: dict, error):
        differences = fingerprint_differences(stored, self.fingerprint)
        if differences:
            raise error(
                f'A aplicação {self.resume} não pode ser retomada: mudou desde a primeira tentativa: '
                + ', '.join(differences) + '.'
            )

    @property
    def by_pieces(self) -> bool:
        return self.commit != SINGLE

    # Application ------------------------------------------------------------

    def apply(self) -> ApplicationReport:
        """Apply the run, or resume it, and return its report.

        Expected failures (a command under ``stop``, an unsupported command,
        a failed commit, a capability the session lacks, an incomplete
        application on the target, a resume the target refuses) end with
        result ``failed``, or ``partial`` when a piece is on the target, and
        no exception. Anything else, including an interruption, also rolls
        back the transaction in progress and writes the report, then
        propagates. The report stays in ``self.report``.
        """

        # A resume locks its folder before connecting: another process may be resuming it.
        locked = None
        if self.resume:
            locked = ApplicationProgress.reopen(
                self._resume_dir, application_id(self.run_dir, self._resume_dir), self.fingerprint,
            )
        try:
            session = self._open_session()
        except BaseException:
            if locked is not None:
                locked.release()
            raise
        try:
            report = ApplicationReport(
                self.run_dir, self.mode, self.on_error, session.describe(), commit=self.commit,
                directory=self._resume_dir, **self._report_options,
            )
            self.report = report
            report.application = application_id(self.run_dir, report.directory)
            if self.resume:
                return self._guarded(session, report, lambda attempt: self._resume(session, report, attempt, locked))
            return self._guarded(session, report, lambda attempt: self._apply_new(session, report, attempt))
        finally:
            session.close()

    def _guarded(self, session, report: ApplicationReport, body) -> ApplicationReport:
        attempt = _Attempt()
        try:
            result = body(attempt)
        except EXPECTED_FAILURES as exc:
            rollback_quietly(session)
            self._finish(report, attempt, attempt.failed_result(), str(exc))
        except BaseException as exc:
            rollback_quietly(session)
            self._finish(report, attempt, attempt.failed_result(), describe_unexpected(exc))
            raise
        else:
            self._finish(report, attempt, result)
        return report

    def _apply_new(self, session, report: ApplicationReport, attempt: '_Attempt') -> str:
        if self.by_pieces:
            report.set_pieces(len(self.plan.pieces))
        # The session may know less than the declaration (a MongoDB server outside a replica set).
        check_capabilities(session.capabilities, self.run.target_adapter, self.mode, self.on_error, self.commit)
        self._note_plan(report)
        if self.by_pieces:
            attempt.progress = ApplicationProgress.start(report.directory, report.application, self.fingerprint)
            session.prepare_progress()
        session.begin()
        self._check_target(session, report)
        if self.by_pieces:
            self._log(PIECE_WARNING.format(unit=self.commit))
            self._log(f'{len(self.plan.pieces)} trechos em {len(self.run.artifacts)} artefatos.')
            attempt.transactions = PieceTransactions(session, attempt.progress, report, self.commit, self.plan.pieces[-1])
        else:
            attempt.transactions = SingleTransaction(session, self._mode)
        self._apply_artifacts(session, report, attempt, ResumePoint())
        return attempt.transactions.finish()

    def _resume(self, session, report: ApplicationReport, attempt: '_Attempt', progress: ApplicationProgress) -> str:
        application = report.application
        attempt.progress = progress
        progress.begin_attempt()
        check_capabilities(
            session.capabilities, self.run.target_adapter, self.mode, self.on_error, self.commit or TASK,
        )
        session.begin()
        target = session.read_progress()
        records = target.of(application)
        attempt.on_target = len(records)
        if not records:
            raise ProgressConflictError(
                f'O destino não tem trecho confirmado da aplicação {application}: não há o que retomar. '
                'Sem trecho confirmado, a falha não deixou nada no destino: aplique de novo.'
            )
        if application in target.discarded:
            raise ProgressConflictError(f'A aplicação {application} foi descartada por {target.discarded[application]}.')

        stored = records[0].fingerprint
        if self.plan is None:
            self._check_requested(stored, ProgressConflictError)
            self._configure(stored['on_error'], stored['commit'])
            report.on_error, report.commit = self.on_error, self.commit
            attempt.progress.data['fingerprint'] = self.fingerprint
        self._check_fingerprint(stored, ProgressConflictError)
        self._check_mirror(attempt.progress, records)
        attempt.progress.replace_pieces(records)

        point = resume_point(self.plan, records, application, plan_steps(self.plan, workers=2))
        last = point.last or records[-1]
        report.set_pieces(len(self.plan.pieces), len(records), {'file': last.file, 'piece': last.piece, 'task': last.task})
        errors = sum(counters.get('errors', 0) for counters in point.counters.values())
        if self._mirror_found:
            report.restore_errors(errors, point.errors_offset)
            # Errors of parallel pieces merged after the last piece of the main session: written again, in order.
            for record, offset in point.remerge:
                report.write_errors(record.file, record.errors, offset)
        else:
            report.restore_errors(errors)
            note = 'a pasta da aplicação não existia: os erros das tentativas anteriores não estão no erros.txt'
            report.notes.append(note)
            attempt.progress.note(note)
            self._log(f'[AVISO] A pasta da aplicação foi criada de novo a partir do destino; {note}.')
        self._note_plan(report)
        attempt.transactions = PieceTransactions(
            session, attempt.progress, report, self.commit, self.plan.pieces[-1], committed=len(records),
        )

        if target.finished(application):
            # The last commit happened and the mirror did not record it.
            self._log('O destino já tem todos os trechos desta aplicação; o espelho foi corrigido.')
            self._apply_artifacts(session, report, attempt, point)
            session.rollback()
            return COMMITTED

        if point.state is not None:
            session.restore(point.state)
        # Committed, so a group that starts now does not undo the settings when the main transaction ends.
        session.commit()
        session.begin()
        self._log(f'Retomando {application}: {len(records)} de {len(self.plan.pieces)} trechos já estão no destino.')
        self._apply_artifacts(session, report, attempt, point)
        return attempt.transactions.finish()

    def _check_mirror(self, progress: ApplicationProgress, records: list):
        """The target must hold every piece of the mirror; it may hold one more."""

        on_target = {(record.file, record.piece) for record in records}
        missing = [piece for piece in progress.pieces if (piece.file, piece.piece) not in on_target]
        if missing:
            first = missing[0]
            raise ProgressConflictError(
                f'O progresso.json registra {first.file}, trecho {first.piece}, que o destino não tem: '
                'o destino não é o da primeira tentativa ou foi restaurado.'
            )
        if len(on_target) > len(progress.pieces) and progress.pieces:
            self._log('[AVISO] O destino tem um trecho confirmado que o progresso.json não registrou; o espelho foi corrigido.')

    def _note_plan(self, report: ApplicationReport):
        for file, reason in self.plan.notes:
            note = f'{file}: um trecho só, porque {reason}'
            report.notes.append(note)
            self._log(f'[AVISO] {note}')

    def _check_target(self, session, report: ApplicationReport):
        """Refuse a target with an incomplete application, or discard it in this transaction."""

        target = session.read_progress() if session.capabilities.progress else TargetProgress()
        for name in check_incomplete(target, session, report.application, self.run_dir, self.discard_incomplete):
            report.notes.append(f'aplicação incompleta descartada: {name}')
            self._log(f'[AVISO] Aplicação incompleta descartada: {name}')

    def _finish(self, report: ApplicationReport, attempt: '_Attempt', result: str, failure: str = None):
        if result == PARTIAL and self.capabilities.suspend_constraints:
            last = (report.pieces or {}).get('last')
            phases = {artifact.name: artifact.phase for artifact in self.run.artifacts}
            if last and PHASES.index(phases[last['file']]) >= PHASES.index(PREPARE_PHASE):
                report.constraints_may_be_suspended = True
        if attempt.progress is not None:
            attempt.progress.finish(result, failure)
            report.attempts = attempt.progress.attempts
            attempt.progress.release()
        report.finish(result, failure)

    def _apply_artifacts(self, session, report: ApplicationReport, attempt: '_Attempt', point: ResumePoint):
        transactions = attempt.transactions
        policy = POLICIES[self.on_error](session, report, self.batch_size)
        dry_run = self.mode == DRY_RUN
        # A group left in the middle by an earlier attempt runs as a group even with one worker.
        workers = self.workers if self.workers > 1 or not point.group_done else 2
        steps = plan_steps(self.plan, workers)
        if self.workers > 1:
            unknown = unknown_writes(self.plan)
            if unknown:
                note = (f'{len(unknown)} trechos de tarefa sem o registro do que gravam rodam sozinhos: '
                        'a execução foi gerada antes da aplicação paralela')
                report.notes.append(note)
                self._log(f'[AVISO] {note}')
        artifacts = {artifact.name: artifact for artifact in self.run.artifacts}
        pool = None
        try:
            for artifact in self.run.artifacts:
                file_steps = [step for step in steps if _step_file(step) == artifact.name]
                remaining = [step for step in file_steps if not _step_confirmed(step, point)]
                if not remaining:
                    # Applied to the end by earlier attempts of a resume.
                    report.restore_file(artifact.name, point.counters[artifact.name])
                    continue
                resumed = artifact.name in point.counters
                reading = Reading(point.commands.get(artifact.name, 0), _first_piece(remaining[0]).first_line)
                self._log(f'Aplicando {artifact.name}' + (f', a partir de {_first_piece(remaining[0]).label()}' if resumed else ''))
                report.start_file(artifact.name, point.counters.get(artifact.name))
                for step in remaining:
                    if isinstance(step, Group):
                        if pool is None:
                            pool = Workers(self.workers, self._open_session, self.run.target_adapter, self.mode,
                                           self.on_error, self.commit, self.batch_size)
                        self._apply_group(step, session, report, attempt, artifacts, reading, point, pool)
                        continue
                    piece = step
                    reading.line = piece.first_line
                    before = Reading(reading.command, reading.line), report.file_counters(artifact.name)
                    self._apply_piece(session, policy, report, artifact, piece.start, piece.end, reading, dry_run)
                    policy.flush()
                    if piece.last_in_file:
                        session.end_artifact()
                        report.end_file(artifact.name)
                    transactions.after_piece(
                        piece,
                        lambda piece, last, before=before: self._record(session, report, piece, reading, before, last),
                    )
                self._log(summarize_file(report.file_counters(artifact.name)))
        finally:
            if pool is not None:
                pool.close()

    def _apply_group(self, group, session, report: ApplicationReport, attempt: '_Attempt', artifacts: dict,
                     reading: 'Reading', point: ResumePoint, pool):
        """Run a group of task pieces in the workers and merge their results in file order."""

        transactions = attempt.transactions
        last_piece = self.plan.pieces[-1]
        # The workers start from the settings the main session has now; it waits with no transaction open.
        state = session.resume_state()
        session.rollback()
        done = {
            index: point.group_done[(piece.file, piece.index)]
            for index, piece in enumerate(group.pieces)
            if (piece.file, piece.index) in point.group_done
        }
        # The leading pieces of the group in the confirmed prefix were merged by the resume point.
        merged = 0
        while merged < len(group.pieces) and _key(group.pieces[merged]) in point.confirmed \
                and _key(group.pieces[merged]) not in point.group_done:
            merged += 1
        fresh = set()
        tasks = ', '.join(piece.task for piece in group.pieces)
        self._log(f'  {len(group.pieces)} trechos em até {pool.count} workers: {tasks}')

        def record_for(piece, piece_state, commands, lines, collector):
            return ProgressRecord(
                application=report.application,
                fingerprint=self.fingerprint,
                file=piece.file,
                piece=piece.index,
                task=piece.task,
                start=piece.start,
                end=piece.end,
                last=piece == last_piece,
                state=piece_state,
                position={'commands': commands, 'lines': lines, 'errors_offset': None},
                counters=collector.counters(),
                errors=collector.errors,
            )

        def on_done(piece, record):
            fresh.add((piece.file, piece.index))
            transactions.committed += 1
            attempt.progress.confirm(record)

        def on_merge(piece, record):
            report.merge_piece(piece.file, record.counters, record.errors, reading.command)
            reading.command += record.position.get('commands', 0)
            if (piece.file, piece.index) in fresh:
                report.record_piece(piece)
            else:
                report.pieces['last'] = {'file': piece.file, 'piece': piece.index, 'task': piece.task}

        try:
            run_group(group, pool, artifacts, state, record_for, on_done, on_merge, done, last_piece, self._log, merged)
        except PieceFailed as exc:
            report.add_failed_piece(exc.piece.file, exc.piece.label(), exc.counters, exc.errors)
            raise exc.cause
        if group.pieces[-1].last_in_file:
            session.end_artifact()
            report.end_file(group.file)
        if last_piece not in group.pieces:
            session.begin()

    def _record(self, session, report: ApplicationReport, piece, reading: 'Reading', before, last: bool) -> ProgressRecord:
        """Progress record of a piece whose commands all ran in the main session, in the transaction of the piece."""

        start, counters = before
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
            position={
                'commands': reading.command - start.command,
                'lines': reading.line - start.line,
                'errors_offset': report.errors_offset(),
            },
            counters=piece_counters(report.file_counters(piece.file), counters),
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


def _key(piece) -> tuple:
    return piece.file, piece.index


def _step_file(step) -> str:
    return step.file


def _first_piece(step):
    return step.pieces[0] if isinstance(step, Group) else step


def _step_confirmed(step, point: ResumePoint) -> bool:
    pieces = step.pieces if isinstance(step, Group) else (step,)
    return all((piece.file, piece.index) in point.confirmed for piece in pieces)


def piece_counters(after: dict, before: dict) -> dict:
    """Counters of one piece: what a file counted at its end minus what it had counted at its start."""

    skipped = {
        reason: after['skipped'].get(reason, 0) - before['skipped'].get(reason, 0)
        for reason in after['skipped']
        if after['skipped'].get(reason, 0) - before['skipped'].get(reason, 0)
    }
    return {
        'executed': after['executed'] - before['executed'],
        'errors': after['errors'] - before['errors'],
        'skipped': skipped,
        'duration_seconds': round((after['duration_seconds'] or 0) - (before['duration_seconds'] or 0), 3),
    }


@dataclass
class _Attempt:
    """What an attempt opened, for the failure path: the mirror and the transaction strategy."""

    progress: ApplicationProgress = None
    transactions: object = None
    # Pieces of the application a resume found on the target.
    on_target: int = 0

    def failed_result(self) -> str:
        """``partial`` when pieces are on the target, ``failed`` otherwise."""

        committed = self.transactions.committed if self.transactions is not None else 0
        return PARTIAL if committed or self.on_target else FAILED

