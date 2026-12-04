"""Pieces of the artifacts of a run: the unit an application commits.

A piece is a byte range ``[start, end)`` of an artifact, read on its own.
With the commit unit ``task``, each task mark of the generation checkpoint
is a piece and each non-empty range outside the marks is another one, so
the pieces cover every byte of the artifact. With ``single`` and ``phase``,
and in an artifact whose checkpoint cannot be used, the artifact is one
piece.
"""

import hashlib
import io
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass

from core.application import ArtifactReadError
from core.apply.execution import SINGLE, TASK
from core.checkpoint import generation_phases

_CHUNK = 1024 * 1024

# Kinds of piece.
ARTIFACT = 'artifact'
TASK_PIECE = 'task'
BETWEEN = 'between'


@dataclass(frozen=True)
class Piece:
    """Bytes ``[start, end)`` of an artifact. ``index`` counts the pieces of the artifact from 1."""

    file: str
    index: int
    kind: str
    start: int
    end: int
    task: str = None
    sequence: int = None
    last_in_file: bool = False
    # Line of the artifact where the piece starts, and what its task writes (from the generation checkpoint).
    first_line: int = 1
    writes: dict = None

    def label(self) -> str:
        task = f' ({self.task})' if self.task else ''
        return f'{self.file}, trecho {self.index}{task}'

    def as_dict(self) -> dict:
        return {
            'file': self.file, 'index': self.index, 'kind': self.kind, 'start': self.start, 'end': self.end,
            'task': self.task, 'sequence': self.sequence,
        }


@dataclass(frozen=True)
class PiecePlan:
    """Pieces of a run in application order.

    ``digests`` has the size and sha256 of each artifact, computed for the
    commit units ``phase`` and ``task``. ``notes`` lists, per artifact, why
    the checkpoint of the generation could not be used.
    """

    commit: str
    pieces: tuple
    digests: dict
    notes: tuple = ()

    def of(self, file: str) -> list:
        return [piece for piece in self.pieces if piece.file == file]

    def sha256(self) -> str:
        """Hash of the boundaries of every piece, to tell whether a resume reads the same plan."""

        text = json.dumps([piece.as_dict() for piece in self.pieces], sort_keys=True)
        return hashlib.sha256(text.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class Group:
    """Task pieces that may run at the same time, in worker sessions.

    ``waits[i]`` lists the indexes of the earlier pieces of the group that
    piece ``i`` waits for, because they write one of its tables: the inserts
    of each table reach the target in file order.
    """

    pieces: tuple
    waits: tuple

    @property
    def file(self) -> str:
        return self.pieces[0].file


def plan_steps(plan: PiecePlan, workers: int = 1) -> list:
    """The pieces of the plan as steps: a ``Piece`` runs alone in the main session, a ``Group`` in workers.

    A group gathers consecutive task pieces of the same artifact and
    sequence whose task writes are known and hold no native write. Any
    other piece runs alone and splits the groups. With one worker every
    piece runs alone.
    """

    steps = []
    run = []

    def close_run():
        if len(run) > 1:
            steps.append(_group(run))
        else:
            steps.extend(run)
        run.clear()

    for piece in plan.pieces:
        if workers > 1 and _runs_in_parallel(piece):
            if run and (run[-1].file, run[-1].sequence) != (piece.file, piece.sequence):
                close_run()
            run.append(piece)
            continue
        close_run()
        steps.append(piece)
    close_run()
    return steps


def unknown_writes(plan: PiecePlan) -> list:
    """Task pieces without the record of what their task writes: they run alone."""

    return [piece for piece in plan.pieces if piece.kind == TASK_PIECE and piece.writes is None]


def _runs_in_parallel(piece: Piece) -> bool:
    return piece.kind == TASK_PIECE and piece.writes is not None and not piece.writes.get('native')


def _group(pieces: list) -> Group:
    tables = [set(piece.writes.get('entities') or ()) for piece in pieces]
    waits = tuple(
        tuple(earlier for earlier in range(index) if tables[earlier] & tables[index])
        for index in range(len(pieces))
    )
    return Group(tuple(pieces), waits)


def plan_pieces(run, commit: str) -> PiecePlan:
    """Pieces of the artifacts of ``run`` for the commit unit ``commit``."""

    if commit == SINGLE:
        pieces = [_whole(artifact.name, os.path.getsize(artifact.path)) for artifact in run.artifacts]
        return PiecePlan(commit, tuple(pieces), {})

    phases = generation_phases(run.run_dir) if commit == TASK else None
    digests = {}
    pieces = []
    notes = []
    for artifact in run.artifacts:
        candidates = _candidate_boundaries(phases, artifact) if commit == TASK else ()
        digest, lines = scan_artifact(artifact.path, candidates)
        digests[artifact.name] = digest
        marks = []
        if commit == TASK:
            marks, reason = _usable_marks(phases, artifact, digest)
            if reason:
                notes.append((artifact.name, reason))
        pieces.extend(_artifact_pieces(artifact.name, digest['size'], marks, lines))
    return PiecePlan(commit, tuple(pieces), digests, tuple(notes))


def file_digest(path: str) -> dict:
    return scan_artifact(path)[0]


def scan_artifact(path: str, boundaries=()):
    """Size and sha256 of an artifact, and the line where each of ``boundaries`` starts.

    Lines end at ``\\n``, ``\\r\\n`` or ``\\r``, as the target sessions read them, so a
    piece read from a boundary numbers its commands as the whole artifact would.
    """

    wanted = sorted({boundary for boundary in boundaries if boundary > 0})
    lines = {0: 1}
    digest = hashlib.sha256()
    size = 0
    breaks = 0
    after_cr = False
    with open(path, 'rb') as artifact:
        for chunk in iter(lambda: artifact.read(_CHUNK), b''):
            digest.update(chunk)
            start = 0
            while wanted and wanted[0] <= size + len(chunk):
                cut = wanted.pop(0) - size
                counted, after_cr = _line_breaks(chunk[start:cut], after_cr)
                breaks += counted
                lines[size + cut] = breaks + 1
                start = cut
            counted, after_cr = _line_breaks(chunk[start:], after_cr)
            breaks += counted
            size += len(chunk)
    return {'size': size, 'sha256': digest.hexdigest()}, lines


def _line_breaks(data: bytes, after_cr: bool):
    """Line breaks in ``data``, a \\r\\n split between two calls counted once, and whether it ends in \\r."""

    if not data:
        return 0, after_cr
    count = data.count(b'\n') + data.count(b'\r') - data.count(b'\r\n')
    if after_cr and data[:1] == b'\n':
        count -= 1
    return count, data[-1:] == b'\r'


def _candidate_boundaries(phases, artifact) -> list:
    """Boundaries of the marks of an artifact, before they are checked against it."""

    if phases is None:
        return []
    info = phases['phases'].get(artifact.phase) or {}
    boundaries = []
    for mark in info.get('marks') or []:
        for key in ('start', 'end'):
            if isinstance(mark.get(key), int):
                boundaries.append(mark[key])
    return boundaries


def _whole(file: str, size: int) -> Piece:
    return Piece(file, 1, ARTIFACT, 0, size, last_in_file=True)


def _artifact_pieces(file: str, size: int, marks: list, lines: dict) -> list:
    if not marks:
        return [_whole(file, size)]
    ranges = []
    position = 0
    for mark in marks:
        if mark['start'] > position:
            ranges.append((BETWEEN, position, mark['start'], None, None, None))
        ranges.append((TASK_PIECE, mark['start'], mark['end'], mark['name'], mark.get('sequence'), mark.get('writes')))
        position = mark['end']
    if size > position:
        ranges.append((BETWEEN, position, size, None, None, None))
    last = len(ranges)
    return [
        Piece(file, index, kind, start, end, task, sequence, last_in_file=index == last, first_line=lines[start],
              writes=writes)
        for index, (kind, start, end, task, sequence, writes) in enumerate(ranges, 1)
    ]


def _usable_marks(phases, artifact, digest: dict):
    """Task marks of an artifact, in file order, and why they cannot be used (None when they can)."""

    if phases is None:
        return [], 'a execução não tem um checkpoint.json da geração legível'
    if phases['status'] != 'success':
        return [], f"o checkpoint da geração tem status {phases['status']!r}"
    info = phases['phases'].get(artifact.phase)
    closed = (info or {}).get('closed')
    if not closed:
        return [], 'o checkpoint da geração não registra a fase fechada'
    if closed.get('size') != digest['size']:
        return [], f"o arquivo tem {digest['size']} bytes e o checkpoint registra {closed.get('size')}"
    if closed.get('sha256') != digest['sha256']:
        return [], 'o sha256 do arquivo difere do registrado no checkpoint'

    try:
        marks = sorted(info.get('marks') or [], key=lambda mark: (mark['start'], mark['end']))
        position = 0
        for mark in marks:
            if not (position <= mark['start'] <= mark['end'] <= digest['size']):
                return [], f"a tarefa {mark['name']!r} se sobrepõe a outra ou sai do arquivo"
            position = mark['end']
    except (KeyError, TypeError):
        return [], 'o checkpoint da geração tem uma marca incompleta'

    boundaries = sorted({value for mark in marks for value in (mark['start'], mark['end'])} - {0, digest['size']})
    with open(artifact.path, 'rb') as data:
        for boundary in boundaries:
            data.seek(boundary - 1)
            if not _line_starts_at(data.read(2)):
                return [], f'uma fronteira de tarefa cai no meio de uma linha, no byte {boundary}'
    return marks, None


def _line_starts_at(pair: bytes) -> bool:
    """Whether a line starts after the first of these two bytes: a \n, or a \r not followed by \n."""

    previous, following = pair[:1], pair[1:2]
    return previous == b'\n' or (previous == b'\r' and following != b'\n')


class _ByteRange(io.RawIOBase):
    """Raw reader that stops after ``size`` bytes of an open binary file."""

    def __init__(self, raw, size: int, path: str, end: int):
        self._raw = raw
        self._left = size
        self._path = path
        self._end = end

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        if self._left <= 0:
            return 0
        view = memoryview(buffer)[:self._left]
        count = self._raw.readinto(view)
        if not count:
            raise ArtifactReadError(f'{self._path}: o arquivo terminou antes do byte {self._end}.')
        self._left -= count
        return count


@contextmanager
def read_range(path: str, start: int, end: int):
    """Lines of the bytes ``[start, end)`` of an artifact, as text.

    The bytes are decoded as UTF-8 without line break translation, as the
    applier reads a whole artifact: lines end at ``\\n``, ``\\r\\n`` or ``\\r``
    and keep their line endings. ``start`` and ``end`` must fall at the
    start of a line.
    """

    if not 0 <= start <= end:
        raise ValueError(f'faixa de bytes inválida: [{start}, {end})')
    with open(path, 'rb', buffering=0) as raw:
        raw.seek(start)
        reader = io.BufferedReader(_ByteRange(raw, end - start, path, end), buffer_size=_CHUNK)
        text = io.TextIOWrapper(reader, encoding='utf-8', newline='')
        try:
            yield text
        finally:
            text.close()
