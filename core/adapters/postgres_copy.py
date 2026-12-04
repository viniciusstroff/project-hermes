"""Renderer of the COPY load of the PostgreSQL target (``TARGET_LOAD=copy``).

Consecutive inserts into the same entity and columns become one
``COPY ... FROM stdin`` block in text format, which the application runs
with the COPY protocol instead of one statement per row.

The renderer belongs to one output and keeps state between operations:

- each row is serialized when its operation arrives, so a value error is
  raised by the ``write()`` of that operation;
- the first rows of a sequence are held until ``min_rows``; a shorter
  sequence goes out as INSERT statements;
- a block ends at ``block_rows`` rows, at a change of entity or columns, at
  any operation that is not a plain ``Insert`` and in ``close()``, which the
  output calls at each phase, task and included file.
"""

from core.operations import Insert
from core.sql import SqlLiteral

COPY_BLOCK_ROWS = 1000
COPY_MIN_ROWS = 3
END_OF_DATA = '\\.\n'


class CopyRenderer:
    def __init__(self, adapter, block_rows: int = None, min_rows: int = None):
        # Read when the renderer is created, so a measurement can change the module constants.
        block_rows = COPY_BLOCK_ROWS if block_rows is None else block_rows
        min_rows = COPY_MIN_ROWS if min_rows is None else min_rows
        if min_rows < 1 or block_rows < min_rows:
            raise ValueError('min_rows precisa ser 1 ou mais, e block_rows pelo menos min_rows')
        self._adapter = adapter
        self._block_rows = block_rows
        self._min_rows = min_rows
        self._key = None
        # Rows of the sequence not yet in a block: (operation, COPY row).
        self._held = []
        # Rows of the open block; 0 when no block is open.
        self._rows = 0

    def feed(self, operation) -> list:
        if not _groupable(operation):
            # Rendered first: if it fails, nothing held is lost.
            rendered = self._adapter.render(operation)
            return self.close() + rendered

        row = self._adapter.copy_row(operation)
        key = (operation.entity, tuple(operation.values))
        out = [] if key == self._key else self.close()
        self._key = key
        if self._rows:
            out.append(row)
            self._rows += 1
        else:
            self._held.append((operation, row))
            if len(self._held) < self._min_rows:
                return out
            out.append(self._adapter.copy_header(operation))
            out.extend(held_row for _, held_row in self._held)
            self._rows = len(self._held)
            self._held = []
        if self._rows >= self._block_rows:
            out.append(END_OF_DATA)
            self._rows = 0
        return out

    def close(self) -> list:
        out = []
        if self._rows:
            out.append(END_OF_DATA)
            self._rows = 0
        for operation, _ in self._held:
            out.extend(self._adapter.render(operation))
        self._held = []
        self._key = None
        return out


def _groupable(operation) -> bool:
    """A plain Insert: with columns and without SQL written by hand, which only an INSERT carries."""

    return (
        isinstance(operation, Insert)
        and bool(operation.values)
        and not any(isinstance(value, SqlLiteral) for value in operation.values.values())
    )
