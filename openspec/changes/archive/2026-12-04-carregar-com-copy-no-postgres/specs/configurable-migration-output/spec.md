## MODIFIED Requirements

### Requirement: Manifest records output description
Each output adapter SHALL describe itself through `describe()` as a JSON-serializable dictionary, and the run manifest SHALL store that description under the `output` key, including the artifact format and the load mode of file outputs.

#### Scenario: Default manifest records file output
- **WHEN** a migration runs with the default context and a PostgreSQL target
- **THEN** `manifest.json` contains `"output": {"type": "file", "format": "sql", "load": "insert"}`

#### Scenario: Mirror description lists its outputs
- **WHEN** a `MirrorOutput` wraps two file outputs for a MongoDB target
- **THEN** its description is `{"type": "mirror", "outputs": [{"type": "file", "format": "jsonl", "load": "insert"}, {"type": "file", "format": "jsonl", "load": "insert"}]}`

#### Scenario: COPY load
- **WHEN** a migration runs with `TARGET_LOAD=copy` and a PostgreSQL target
- **THEN** `manifest.json` contains `"output": {"type": "file", "format": "sql", "load": "copy"}`

## ADDED Requirements

### Requirement: File output groups inserts into COPY blocks
With `TARGET_LOAD=copy`, the file output SHALL write consecutive inserts into the same entity and columns as one `COPY ... FROM stdin` block in text format, once the sequence reaches the minimum number of rows, and SHALL write shorter sequences as INSERT statements. A block SHALL end at the maximum number of rows, at a change of entity or columns, at any operation that is not a plain `Insert` and when the output flushes, which happens at each phase, task and included file. A full write buffer SHALL NOT end a block. A value error SHALL be raised by the `write()` of the operation that brought the value.

#### Scenario: Long sequence
- **WHEN** a task writes 6,000 inserts into `enrollments` with the same columns
- **THEN** the artifact holds COPY blocks of at most the maximum rows, each ended by `\.`

#### Scenario: Short sequence
- **WHEN** fewer inserts than the minimum go into the same entity before another entity
- **THEN** they are written as INSERT statements

#### Scenario: Comment in the middle
- **WHEN** a `Comment` comes between inserts into the same entity
- **THEN** the open block ends before the comment

#### Scenario: Value error
- **WHEN** an insert in the middle of a sequence brings a value the target cannot read as the INSERT would
- **THEN** that `write()` raises the error and the rows before it are not lost from the sequence
