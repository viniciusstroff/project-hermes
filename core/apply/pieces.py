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


def plan_pieces(run, commit: str) -> PiecePlan:
    """Pieces of the artifacts of ``run`` for the commit unit ``commit``."""

    if commit == SINGLE:
        pieces = [_whole(artifact.name, os.path.getsize(artifact.path)) for artifact in run.artifacts]
        return PiecePlan(commit, tuple(pieces), {})

    digests = {artifact.name: file_digest(artifact.path) for artifact in run.artifacts}
    phases = generation_phases(run.run_dir) if commit == TASK else None
    pieces = []
    notes = []
    for artifact in run.artifacts:
        digest = digests[artifact.name]
        marks = []
        if commit == TASK:
            marks, reason = _usable_marks(phases, artifact, digest)
            if reason:
                notes.append((artifact.name, reason))
        pieces.extend(_artifact_pieces(artifact.name, digest['size'], marks))
    return PiecePlan(commit, tuple(pieces), digests, tuple(notes))


def file_digest(path: str) -> dict:
    digest = hashlib.sha256()
    size = 0
    with open(path, 'rb') as artifact:
        for chunk in iter(lambda: artifact.read(_CHUNK), b''):
            digest.update(chunk)
            size += len(chunk)
    return {'size': size, 'sha256': digest.hexdigest()}


def _whole(file: str, size: int) -> Piece:
    return Piece(file, 1, ARTIFACT, 0, size, last_in_file=True)


def _artifact_pieces(file: str, size: int, marks: list) -> list:
    if not marks:
        return [_whole(file, size)]
    ranges = []
    position = 0
    for mark in marks:
        if mark['start'] > position:
            ranges.append((BETWEEN, position, mark['start'], None, None))
        ranges.append((TASK_PIECE, mark['start'], mark['end'], mark['name'], mark.get('sequence')))
        position = mark['end']
    if size > position:
        ranges.append((BETWEEN, position, size, None, None))
    last = len(ranges)
    return [
        Piece(file, index, kind, start, end, task, sequence, last_in_file=index == last)
        for index, (kind, start, end, task, sequence) in enumerate(ranges, 1)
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
