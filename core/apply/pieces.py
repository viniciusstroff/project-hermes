"""Pieces of the artifacts of a run: the unit an application commits.

A piece is a byte range ``[start, end)`` of an artifact, read on its own.
"""

import io
from contextlib import contextmanager

from core.application import ArtifactReadError

_CHUNK = 1024 * 1024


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
