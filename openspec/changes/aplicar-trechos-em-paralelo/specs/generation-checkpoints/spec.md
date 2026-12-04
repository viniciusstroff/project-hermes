## ADDED Requirements

### Requirement: Task marks record what the task writes
Each task mark of the checkpoint SHALL record in `writes` the entities of the `Insert` operations the task emitted and whether it emitted a `Native` operation or wrote a file directly, both with one worker and with several, and a reused segment SHALL keep that record.

#### Scenario: Task with inserts only
- **WHEN** the task `students` emits inserts into `people`, `students`, `phones` and `guardians`
- **THEN** its mark records those four entities and `native` false

#### Scenario: Native copy
- **WHEN** the native copy task writes the `pg_dump` output
- **THEN** its mark records `native` true
