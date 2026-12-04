import shutil

from core.adapters.target_adapter import renderer_for


class FileOutput:
    """Writes the commands of each operation into one artifact file per phase.

    The target adapter renders each operation (``render(operation)``) and gives
    the artifact format, whose extension names the files:
    ``comandos/<NN>_<phase>.<extension>``. Paths come from the artifact manager,
    which also lists them in the manifest.

    The operations go through a renderer of this output, which may hold
    commands back to group them (COPY blocks). ``flush()`` closes it; a full
    buffer only writes what is ready.
    """

    def __init__(self, artifacts, target, buffer_size: int = 500):
        self.artifacts = artifacts
        self.target = target
        self.format = target.artifact_format
        self.buffer_size = buffer_size
        self.file = None
        self._write_buffer = []
        self._renderer = renderer_for(target)

    def open_phase(self, phase: str):
        self.flush()
        if self.file:
            self.file.close()
        # newline='': a carriage return inside a value is written as it is.
        self.file = open(
            self.artifacts.command_path(phase, self.format.extension), 'w+', encoding='utf-8', newline='',
        )

    def write(self, operation):
        # Rendering may fail (a value the target cannot store): the error goes
        # up to the migration that emitted the operation.
        self._accept(self._renderer.feed(operation))

    def include_file(self, path: str):
        self.flush()
        # newline='': copied byte for byte, \r\n and lone \r included.
        with open(path, encoding='utf-8', newline='') as source:
            shutil.copyfileobj(source, self.file)

    def end_block(self):
        """End the block the renderer holds, if any, without writing to the file yet."""

        self._accept(self._renderer.close())

    def flush(self):
        """Close the renderer and write everything to the file."""

        self._accept(self._renderer.close())
        self._drain()

    def _accept(self, texts: list):
        self._write_buffer.extend(texts)
        if len(self._write_buffer) >= self.buffer_size:
            self._drain()

    def _drain(self):
        if self._write_buffer:
            self.file.write(''.join(self._write_buffer))
            self._write_buffer = []

    def finish(self, success: bool):
        # Artifacts are kept for audit: a failed run keeps its partial files.
        # Flushing the file too lets the generation report read the final sizes.
        self.flush()
        if self.file:
            self.file.flush()

    def describe(self) -> dict:
        return {'type': 'file', 'format': self.format.name, 'load': getattr(self.target, 'load', 'insert')}

    def close(self):
        self.flush()
        if self.file:
            self.file.close()
            self.file = None
