"""Neutral contracts for applying generated artifacts to a target.

The applier in ``core/apply`` reads the run manifest, opens a session of the
target adapter and runs each command of each artifact through it. Everything
that depends on a database (how to split an artifact into commands, which
commands to skip, how a transaction and a savepoint work, what an error code
is) lives in the session of the adapter.
"""

from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator, Protocol


@dataclass(frozen=True)
class Capabilities:
    """What a target can honor during an application."""

    transactions: bool
    """Dry run and atomic application: everything or nothing."""

    savepoints: bool
    """The ``continue`` policy: undo only the failing commands."""

    suspend_constraints: bool
    """Turn off triggers and constraint checks while loading."""

    progress: bool = False
    """Record and read the progress of an application on the target, inside the transaction of a piece."""


@dataclass(frozen=True)
class Command:
    """One command read from an artifact.

    ``skip`` is the reason the session does not execute it, counted in the
    report. ``error`` is the reason the application cannot go on with it.
    ``line`` is the 1-based line where it starts in the artifact.
    """

    text: str
    line: int
    skip: str = None
    error: str = None
    payload: Any = None
    """Parsed form of the command, when the session reads it into something other than text."""

    count: int = 1
    """Rows the command loads: 1 for a statement, the data rows for a COPY block."""


@dataclass(frozen=True)
class ProgressRecord:
    """One committed piece of an application, as the target keeps it.

    ``application`` is ``<client>/<run>/<application folder>``.
    ``fingerprint`` is the whole fingerprint of the application, so that a
    resume works without the application folder. ``piece`` counts the
    pieces of ``file`` from 1 and ``start`` and ``end`` are its bytes.
    ``last`` marks the last piece of the application. ``state`` is the
    ``resume_state()`` of the session at the end of the piece. ``position``
    has the commands and the lines of the piece and, for a piece run in the
    main session, the size of the errors file after it. ``counters`` are
    those of the piece alone. ``errors`` holds the errors of a piece run by
    a worker, which reach the errors file only when the results are merged
    in file order.
    """

    application: str
    fingerprint: dict
    file: str
    piece: int
    task: str
    start: int
    end: int
    last: bool
    state: dict
    position: dict
    counters: dict
    errors: list = field(default_factory=list)


@dataclass(frozen=True)
class TargetProgress:
    """Pieces and discarded applications read from the target."""

    pieces: tuple = ()
    discarded: dict = field(default_factory=dict)
    """Discarded application, mapped to the application that discarded it."""

    def of(self, application: str) -> list:
        return [piece for piece in self.pieces if piece.application == application]

    def finished(self, application: str) -> bool:
        return any(piece.last for piece in self.of(application))

    def incomplete(self) -> list:
        """Applications with committed pieces, none of them last, not discarded, by name."""

        names = sorted({piece.application for piece in self.pieces})
        return [name for name in names if name not in self.discarded and not self.finished(name)]


class ArtifactReadError(ValueError):
    """An artifact cannot be read into commands, such as an unterminated literal."""


class CapabilityError(Exception):
    """The target cannot honor the requested mode or error policy."""


class CommandPartError(Exception):
    """A command that loads several rows failed on one of them.

    ``part`` is that row as a command of its own, with its line in the
    artifact, so the report names the row instead of the whole block.
    """

    def __init__(self, part: Command, cause: BaseException):
        self.part = part
        self.cause = cause
        super().__init__(str(cause))


class DeferredCommandError(Exception):
    """A command the session had deferred (to run it in a batch) failed.

    ``position`` counts the deferred commands from the oldest one still
    pending, in the order the session received them, so the applier can name
    the command of the artifact that failed.
    """

    def __init__(self, position: int, cause: BaseException):
        self.position = position
        self.cause = cause
        super().__init__(str(cause))


class TargetSession(Protocol):
    """One connection to the target, used for one application."""

    capabilities: Capabilities

    pending: int
    """Commands received by ``execute`` and not run yet. Zero for a session that never defers."""

    def describe(self) -> dict:
        """Adapter and connection of the session, without password, for the report."""
        ...

    def commands(self, lines: Iterable[str], dry_run: bool, first_line: int = 1, source: str = None) -> Iterator[Command]:
        """Read commands, in the format of the adapter, from lines that keep their line endings.

        The lines may be an open artifact file or text rendered in memory.
        ``first_line`` numbers the first line, so a text that starts in the
        middle of a phase keeps the line numbers of the phase file.
        ``source`` names the input in read errors.
        """
        ...

    def begin(self) -> None: ...

    def execute(self, command: Command) -> None:
        """Run a command, or defer it to a batch.

        A deferred failure raises ``DeferredCommandError``; a failure on one
        row of a command that loads several raises ``CommandPartError``.
        """
        ...

    def parts(self, command: Command) -> list:
        """The command as commands of one row each, to replay a failed batch; ``[command]`` when it is one."""
        ...

    def flush(self) -> None:
        """Run every deferred command."""
        ...

    def savepoint(self, name: str) -> None: ...

    def rollback_to(self, name: str) -> None: ...

    def release(self, name: str) -> None: ...

    def end_artifact(self) -> None:
        """Undo session settings changed by an artifact before the next one."""
        ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def error_code(self, exc: BaseException) -> Any:
        """Code of a database error, as the adapter knows it, or None."""
        ...

    def close(self) -> None: ...

    # Progress, for a session whose capabilities include ``progress``.

    def prepare_progress(self) -> None:
        """Create what is missing of the control place, and commit, before the first ``begin()``."""
        ...

    def read_progress(self) -> TargetProgress:
        """Read the recorded pieces and discarded applications. Without a control place, nothing."""
        ...

    def record_progress(self, record: ProgressRecord) -> None:
        """Record a piece inside the open transaction, after every command of the piece ran."""
        ...

    def record_discard(self, application: str, discarded_by: str) -> None:
        """Record inside the open transaction that ``application`` was discarded."""
        ...

    def resume_state(self) -> dict:
        """Serializable state a new connection needs to read and run the rest of an artifact."""
        ...

    def restore(self, state: dict) -> None:
        """Bring back a ``resume_state()`` inside the open transaction, before the first command."""
        ...


def required_capability(mode: str, on_error: str, commit: str = 'single') -> list:
    """Capabilities a mode, an error policy and a commit unit need, with the reason, in check order."""

    needs = [('transactions', f'o modo {mode} precisa de transação')]
    if on_error == 'continue':
        needs.append(('savepoints', 'a política continue precisa de savepoint'))
    if commit != 'single':
        needs.append(('progress', f'o commit por {commit} grava o progresso no destino'))
    return needs


def check_capabilities(capabilities: Capabilities, adapter: str, mode: str, on_error: str, commit: str = 'single'):
    """Refuse a mode, policy or commit unit the target cannot honor, naming the missing capability."""

    for name, reason in required_capability(mode, on_error, commit):
        if not getattr(capabilities, name):
            raise CapabilityError(f"O destino '{adapter}' não suporta {_LABELS[name]}: {reason}.")


_LABELS = {'transactions': 'transações', 'savepoints': 'savepoints', 'progress': 'registro de progresso'}
