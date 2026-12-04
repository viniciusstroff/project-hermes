from typing import Any, Iterator, Mapping, Protocol


class OperationRenderer(Protocol):
    """Renders the operations of one output, keeping state between them.

    ``feed`` may hold commands back, as a COPY block does with its first
    rows, and raises a value error for the operation that brought the value.
    ``close`` gives what is held and ends any open block: the output calls
    it whenever what comes next may come from somewhere else (a phase, a
    task, an included file).
    """

    def feed(self, operation) -> list[str]: ...

    def close(self) -> list[str]: ...


class _PlainRenderer:
    """Renderer of an adapter without one: each operation alone, nothing held."""

    def __init__(self, target):
        self._target = target

    def feed(self, operation) -> list:
        return self._target.render(operation)

    def close(self) -> list:
        return []


def renderer_for(target) -> OperationRenderer:
    """A new renderer for one output: the adapter's own, or one around ``render()``."""

    renderer = getattr(target, 'renderer', None)
    return renderer() if callable(renderer) else _PlainRenderer(target)


class TargetAdapter(Protocol):
    """Contract for a migration target.

    The adapter renders the operations of ``core.operations`` into the
    commands of its artifact format and reads reference data with the queries
    of ``core.queries``. To apply the artifacts, it declares its
    ``capabilities`` and opens a ``TargetSession`` (``core.application``).
    """

    name: str
    """Adapter name, compared with the adapter declared by ``Native`` operations."""

    artifact_format: Any
    """``ArtifactFormat`` of the files written for this target."""

    capabilities: Any
    """``Capabilities`` declared for the application. A session may report less."""

    required_parameters: tuple
    """Connection parameters checked before connecting, such as ``('host', 'name', 'user')``."""

    @classmethod
    def connect(cls, config) -> 'TargetAdapter':
        """Open the target from a ``ConnectionConfig``, importing the driver only here."""
        ...

    def render(self, operation) -> list[str]:
        """Commands of one operation, each ending in a line break. Empty when it means nothing here."""
        ...

    def read(self, query) -> Iterator[Mapping[str, Any]]:
        """Rows of a ``SourceQuery`` or ``NativeQuery`` read from the target."""
        ...

    def session(self):
        """``TargetSession`` over the connection of the adapter, for one application."""
        ...

    def close_reads(self) -> None:
        """Read what rendering still needs, then refuse any later read of the target."""
        ...

    def close(self) -> None:
        """Close any resources owned by this adapter."""
        ...
