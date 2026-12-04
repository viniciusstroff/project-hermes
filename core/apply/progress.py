"""Progress of an application by pieces: fingerprint, mirror, incomplete applications and commits.

The progress of each piece goes to the target, inside the transaction of
the piece, through the session of the target adapter. The target is the
source of truth: a record written anywhere else would leave a window between
two commits, where a crash makes a resume apply a piece twice or skip it.
``progresso.json`` in the application folder is a readable mirror, written
after each commit, that may be one piece behind the target.
"""

import datetime
import json
import os
from dataclasses import asdict, dataclass, field

from core.application import ProgressRecord
from core.apply.execution import COMMITTED, ApplicationError, CommitFailedError, SINGLE

try:
    import fcntl
except ImportError:  # Windows: no lock.
    fcntl = None

PROGRESS_FILE = 'progresso.json'
LOCK_FILE = 'progresso.lock'

FINGERPRINT_LABELS = {
    'run': 'execução',
    'adapter': 'adapter de destino',
    'artifacts': 'artefatos',
    'plan': 'plano de trechos',
    'commit': 'unidade de commit',
    'on_error': 'política de erro',
}


class ApplicationResumeError(Exception):
    """A resume refused before connecting to the target."""


class ProgressConflictError(ApplicationError):
    """A resume refused after reading the target, before any command of the artifacts."""


class IncompleteApplicationError(ApplicationError):
    """The target holds an application that committed pieces and did not finish."""


# ---------------------------------------------------------------------------
# Identity and fingerprint
# ---------------------------------------------------------------------------


def run_id(run_dir: str) -> str:
    """``<client>/<run>``, from the layout ``runs/<client>/<run>``."""

    run_dir = os.path.abspath(run_dir)
    return f'{os.path.basename(os.path.dirname(run_dir))}/{os.path.basename(run_dir)}'


def application_id(run_dir: str, application_dir: str) -> str:
    """``<client>/<run>/<application folder>``, the name of an application on the target."""

    return f'{run_id(run_dir)}/{os.path.basename(os.path.abspath(application_dir))}'


def compute_fingerprint(run, plan, commit: str, on_error: str) -> dict:
    """What, if it changed, would make a resume apply something other than the first attempt."""

    return {
        'run': run_id(run.run_dir),
        'adapter': run.target_adapter,
        'artifacts': {name: dict(digest) for name, digest in sorted(plan.digests.items())},
        'plan': plan.sha256(),
        'commit': commit,
        'on_error': on_error,
    }


def fingerprint_differences(stored: dict, current: dict) -> list:
    """Labels of what changed between two fingerprints, naming the artifacts that changed."""

    changes = []
    for key, label in FINGERPRINT_LABELS.items():
        before, after = stored.get(key), current.get(key)
        if before == after:
            continue
        if key == 'artifacts' and isinstance(before, dict) and isinstance(after, dict):
            names = sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))
            changes.append(f"{label} ({', '.join(names)})")
        elif key in ('commit', 'on_error'):
            changes.append(f'{label} ({before} na primeira tentativa, {after} agora)')
        else:
            changes.append(label)
    return changes


# ---------------------------------------------------------------------------
# Incomplete applications on the target
# ---------------------------------------------------------------------------


def check_incomplete(target_progress, session, application: str, run_dir: str, discard: bool) -> list:
    """Refuse a new application over an incomplete one, or record each incomplete one as discarded.

    The discard goes into the open transaction: a rollback undoes it with the
    rest. Returns the discarded applications.
    """

    incomplete = target_progress.incomplete()
    if not incomplete:
        return []
    if not discard:
        raise IncompleteApplicationError(_incomplete_message(target_progress, incomplete, run_dir))
    for name in incomplete:
        session.record_discard(name, application)
    return incomplete


def _incomplete_message(target_progress, incomplete: list, run_dir: str) -> str:
    lines = []
    for name in incomplete:
        pieces = target_progress.of(name)
        last = pieces[-1]
        task = f' ({last.task})' if last.task else ''
        lines.append(
            f'{name}: último trecho confirmado {last.file}, trecho {last.piece}{task}. '
            f'Retome com: python3 Aplicar.py {_run_path(run_dir, name)} --resume {name.rsplit("/", 1)[1]}'
        )
    return (
        'O destino tem uma aplicação por trechos que não terminou e deixou uma carga parcial. '
        + ' '.join(lines)
        + ' Para começar outra aplicação mesmo assim, use --discard-incomplete.'
    )


def _run_path(run_dir: str, application: str) -> str:
    client, run, _ = application.split('/')
    runs = os.path.dirname(os.path.dirname(os.path.abspath(run_dir)))
    path = os.path.join(runs, client, run)
    relative = os.path.relpath(path)
    return relative if not relative.startswith('..') else path


# ---------------------------------------------------------------------------
# Mirror
# ---------------------------------------------------------------------------


class ApplicationProgress:
    """``progresso.json`` of an application folder, held under a lock while the application goes on."""

    def __init__(self, directory: str, data: dict, lock):
        self.directory = directory
        self.data = data
        self._lock = lock

    @property
    def path(self) -> str:
        return os.path.join(self.directory, PROGRESS_FILE)

    @property
    def attempts(self) -> list:
        return [dict(attempt) for attempt in self.data['attempts']]

    @property
    def pieces(self) -> list:
        return [ProgressRecord(**piece) for piece in self.data['pieces']]

    @classmethod
    def start(cls, directory: str, application: str, fingerprint: dict) -> 'ApplicationProgress':
        lock = lock_directory(directory)
        data = {
            'version': 1, 'application': application, 'fingerprint': fingerprint, 'status': 'running',
            'failure': None, 'attempts': [], 'pieces': [],
        }
        progress = cls(directory, data, lock)
        progress.begin_attempt()
        return progress

    @classmethod
    def reopen(cls, directory: str, application: str, fingerprint: dict) -> 'ApplicationProgress':
        """Lock the folder of a resumed application and load its mirror, or a new one when the folder lost it.

        The attempt starts with ``begin_attempt()``, once the resume goes on.
        """

        lock = lock_directory(directory)
        try:
            data = read_mirror(directory)
        except BaseException:
            unlock(lock)
            raise
        if data is None:
            data = {
                'version': 1, 'application': application, 'fingerprint': fingerprint, 'status': 'running',
                'failure': None, 'attempts': [], 'pieces': [],
            }
        return cls(directory, data, lock)

    def replace_pieces(self, records: list):
        """Take the pieces the target holds, which may be one ahead of the mirror."""

        self.data['pieces'] = [asdict(record) for record in records]
        self.save()

    def confirm(self, record: ProgressRecord):
        self.data['pieces'].append(asdict(record))
        self.save()

    def note(self, text: str):
        self.data['attempts'][-1].setdefault('notes', []).append(text)
        self.save()

    def finish(self, result: str, failure: str = None):
        self.data['status'] = result
        self.data['failure'] = failure
        attempt = self.data['attempts'][-1]
        attempt['finished_at'] = _now()
        attempt['result'] = result
        self.save()

    def save(self):
        temporary = self.path + '.tmp'
        with open(temporary, 'w', encoding='utf-8') as progress_file:
            json.dump(self.data, progress_file, indent=2, ensure_ascii=False)
            progress_file.write('\n')
            progress_file.flush()
            os.fsync(progress_file.fileno())
        os.replace(temporary, self.path)

    def release(self):
        unlock(self._lock)
        self._lock = None

    def begin_attempt(self):
        self.data['status'] = 'running'
        self.data['failure'] = None
        self.data['attempts'].append({'started_at': _now(), 'finished_at': None, 'result': None})
        self.save()


def read_mirror(directory: str):
    """Data of ``progresso.json`` in an application folder, or None when there is none."""

    path = os.path.join(directory, PROGRESS_FILE)
    if not os.path.exists(path):
        return None
    with open(path, encoding='utf-8') as progress_file:
        return json.load(progress_file)


def lock_directory(directory: str):
    os.makedirs(directory, exist_ok=True)
    handle = open(os.path.join(directory, LOCK_FILE), 'a+')
    if fcntl is not None:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise ApplicationResumeError(f'A aplicação em {directory} está em uso por outro processo.') from None
    return handle


def unlock(handle):
    if handle is None:
        return
    if fcntl is not None:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        except OSError:
            pass
    handle.close()


# ---------------------------------------------------------------------------
# Resume point
# ---------------------------------------------------------------------------


@dataclass
class ResumePoint:
    """What a resume takes from the pieces the target holds.

    ``confirmed`` names the pieces already on the target as ``(file,
    index)``. The pieces before the first missing one form the prefix:
    ``counters`` adds their counters per file and ``commands`` their
    commands, where the numbering of the next piece of the file goes on.
    ``state`` comes from the last of them. ``errors_offset`` is the size of
    the errors file after the last prefix piece run by the main session,
    and ``remerge`` lists the parallel prefix pieces after it, with the
    command number their errors start from: their errors are written again.
    ``group_done`` maps the pieces committed after the first missing one,
    all in its group, to their records: they are merged without running.
    """

    confirmed: set = field(default_factory=set)
    counters: dict = field(default_factory=dict)
    commands: dict = field(default_factory=dict)
    state: dict = None
    errors_offset: int = None
    remerge: list = field(default_factory=list)
    group_done: dict = field(default_factory=dict)
    last: ProgressRecord = None


def resume_point(plan, records: list, application: str, steps: list = ()) -> ResumePoint:
    """Check the records against the plan and turn them into a resume point.

    The records must be a prefix of the plan plus, after the first missing
    piece, only pieces of its group (``steps`` gives the groups).
    """

    order = {(piece.file, piece.index): position for position, piece in enumerate(plan.pieces)}
    for record in records:
        position = order.get((record.file, record.piece))
        piece = plan.pieces[position] if position is not None else None
        if piece is None or (record.start, record.end) != (piece.start, piece.end):
            where = piece.label() if piece is not None else 'nenhum trecho'
            raise ProgressConflictError(
                f'Os trechos da aplicação {application} no destino não seguem o plano: o destino tem '
                f'{record.file}, trecho {record.piece}, onde o plano tem {where}.'
            )
    records = sorted(records, key=lambda record: order[(record.file, record.piece)])
    confirmed = {(record.file, record.piece) for record in records}
    missing = next((position for position, piece in enumerate(plan.pieces)
                    if (piece.file, piece.index) not in confirmed), len(plan.pieces))
    group = _group_of(steps, plan.pieces[missing]) if missing < len(plan.pieces) else None
    allowed = {(piece.file, piece.index) for piece in group.pieces} if group is not None else set()

    point = ResumePoint(confirmed=confirmed)
    prefix = []
    for record in records:
        key = (record.file, record.piece)
        if order[key] < missing:
            prefix.append(record)
        elif key in allowed:
            point.group_done[key] = record
        else:
            raise ProgressConflictError(
                f'Os trechos da aplicação {application} no destino não seguem o plano: o destino tem '
                f'{record.file}, trecho {record.piece}, depois de {plan.pieces[missing].label()}, que falta.'
            )

    for record in prefix:
        offset = point.commands.get(record.file, 0)
        if record.position.get('errors_offset') is not None:
            point.errors_offset = record.position['errors_offset']
            point.remerge = []
        elif record.errors:
            point.remerge.append((record, offset))
        point.counters[record.file] = add_counters(point.counters.get(record.file), record.counters)
        point.commands[record.file] = offset + record.position.get('commands', 0)
    if prefix:
        point.last = prefix[-1]
        point.state = prefix[-1].state
    return point


def _group_of(steps, piece):
    for step in steps:
        pieces = getattr(step, 'pieces', None)
        if pieces and any((other.file, other.index) == (piece.file, piece.index) for other in pieces):
            return step
    return None


def add_counters(total: dict, piece: dict) -> dict:
    """Counters of a file after one more piece."""

    total = total or {'executed': 0, 'errors': 0, 'skipped': {}, 'duration_seconds': 0.0}
    skipped = dict(total['skipped'])
    for reason, count in (piece.get('skipped') or {}).items():
        skipped[reason] = skipped.get(reason, 0) + count
    return {
        'executed': total['executed'] + piece.get('executed', 0),
        'errors': total['errors'] + piece.get('errors', 0),
        'skipped': skipped,
        'duration_seconds': round((total['duration_seconds'] or 0) + (piece.get('duration_seconds') or 0), 3),
    }


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------


class SingleTransaction:
    """Everything in one transaction, ended by the mode: COMMIT in apply, ROLLBACK in dry run."""

    commit = SINGLE

    def __init__(self, session, mode):
        self._session = session
        self._mode = mode
        self.committed = 0

    def after_piece(self, piece, record_for):
        pass

    def finish(self) -> str:
        return self._mode.end_transaction(self._session)


class PieceTransactions:
    """One transaction per piece: record its progress, commit, mirror it and begin the next one."""

    def __init__(self, session, progress: ApplicationProgress, report, commit: str, last_piece, committed: int = 0):
        self.commit = commit
        self._session = session
        self._progress = progress
        self._report = report
        self._last_piece = last_piece
        self.committed = committed

    def after_piece(self, piece, record_for):
        record = record_for(piece, last=piece == self._last_piece)
        self._session.record_progress(record)
        try:
            self._session.commit()
        except Exception as exc:
            raise CommitFailedError(f'COMMIT de {piece.label()} falhou: {str(exc).strip()}') from exc
        self.committed += 1
        self._report.record_piece(piece)
        self._progress.confirm(record)
        if not record.last:
            self._session.begin()

    def finish(self) -> str:
        # The last piece committed everything.
        return COMMITTED


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec='seconds')
