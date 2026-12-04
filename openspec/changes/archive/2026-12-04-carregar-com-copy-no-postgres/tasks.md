## 1. Renderer

- [x] 1.1 Add `OperationRenderer` and `renderer_for(target)` to `core/adapters/target_adapter.py`, wrapping `render()` for adapters without a renderer.
- [x] 1.2 Make `FileOutput` and `CheckpointedFileOutput` write through the renderer: `flush()` closes it, a full buffer does not, and the checkpointed output hashes or compares what the renderer gives out, flushing before it checks a position.
- [x] 1.3 Flush the output before and after each task run by `_run_inline` without a checkpoint.

## 2. Values

- [x] 2.1 Read the column types of the target (base type for domains) and the search path in `close_reads()` when the load is `copy`.
- [x] 2.2 Add `PostgresDialect.copy_value(value, column_type)`, with the COPY text escapes, refusing the combinations the COPY would read differently from the INSERT.

## 3. COPY Blocks

- [x] 3.1 Add `TARGET_LOAD` to the PostgreSQL adapter, with `load_modes` and `load`, and `load` to `FileOutput.describe()`.
- [x] 3.2 Create `core/adapters/postgres_copy.py` with `CopyRenderer`, `COPY_MIN_ROWS` and `COPY_BLOCK_ROWS`.
- [x] 3.3 Refuse `copy` in the MongoDB adapter, in the context factory for the direct and hybrid outputs and in `DirectDatabaseOutput`.

## 4. Application

- [x] 4.1 Make the PostgreSQL splitter read `COPY ... FROM stdin` blocks up to `\.`, refusing text after the semicolon and a block without terminator.
- [x] 4.2 Add `Command.count`, `CommandPartError` and `TargetSession.parts()`; make the PostgreSQL session run COPY blocks with `copy_expert`, map the row of an error to the artifact line and refuse binary and CSV formats.
- [x] 4.3 Make the stop policy name the failing row and count rows, and the continue policy weigh batches by rows and replay a failing block row by row.

## 5. Documentation

- [x] 5.1 Document `TARGET_LOAD`, the COPY blocks, the value checks and the counters in `docs/execucao.md`.
- [x] 5.2 Document the renderer, the block boundaries and the COPY application in `docs/arquitetura.md`.
- [x] 5.3 Mark item 11 of `docs/melhorias-futuras.md` with what was implemented, measured and what remains.

## 6. Verification

- [x] 6.1 Add tests for `copy_value`: each type, the escapes and each refused combination.
- [x] 6.2 Add tests for `CopyRenderer`: minimum rows, block size, key changes, other operations, `SqlLiteral`, the error raised by the operation that brought the value and a round trip through a COPY text decoder.
- [x] 6.3 Add tests for the outputs: a full buffer does not close a block, `flush()`, `open_phase()`, `include_file()` and `finish()` do; `describe()` has `load`.
- [x] 6.4 Add tests for the splitter and the session: COPY blocks with `;`, quotes and comments in the data, `\.` with `\r\n`, a block without terminator, the line of a failing row, binary refused, continue replaying rows, dry run.
- [x] 6.5 Add tests for parallel generation and resume with `copy`: same bytes with 1 and 4 workers, two tasks in a row on the same table, a resume with the same bytes as a clean run, a resume with another `TARGET_LOAD` refused.
- [x] 6.6 Add the refusals for the direct output, the hybrid output and MongoDB, and an optional integration test comparing INSERT and COPY on a real PostgreSQL.
- [x] 6.7 Run AcmeEdu with `insert` and with `copy`, compare the targets, measure the load phase and choose `COPY_MIN_ROWS`.
- [x] 6.8 Run `python3 -m unittest discover -s tests` and `openspec validate carregar-com-copy-no-postgres --strict`.
