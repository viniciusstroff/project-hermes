## MODIFIED Requirements

### Requirement: Applier runs artifacts in phase order within one transaction
The applier SHALL apply the artifacts listed in the run manifest in phase order, reading each one with the artifact format of the target adapter recorded in the manifest and executing its commands through one session of that adapter. With the default commit unit `single`, it SHALL run them inside a single transaction. With the commit units `phase` and `task`, it SHALL commit by artifact or by piece, as the `application-checkpoints` capability defines.

#### Scenario: Full run is applied in order
- **WHEN** the applier receives a run directory generated without debug mode
- **THEN** it executes the commands of every listed artifact in phase order in one session and one transaction

#### Scenario: Debug run with a limited copy
- **WHEN** the run manifest records debug mode
- **THEN** the `copy_compatible_entities` artifact, with at most the debug limit of rows per entity, is applied in phase order like the others

#### Scenario: MongoDB artifacts
- **WHEN** the manifest records a `mongodb` target with `jsonl` artifacts and the target is a replica set
- **THEN** the applier reads one command per line and executes them in one session transaction

#### Scenario: Commit by piece
- **WHEN** the applier runs with the commit unit `task`
- **THEN** it executes the artifacts in phase order in one session and commits after each piece

### Requirement: Apply mode commits and dry run rolls back
In `apply` mode the applier SHALL end the transaction with `COMMIT` only when the application completes under its error policy. In `dry-run` mode the applier SHALL always end the transaction with `ROLLBACK`. With the commit units `phase` and `task`, a failure SHALL roll back only the piece in progress, and the result SHALL be `partial` when an earlier piece was committed.

#### Scenario: Apply completes
- **WHEN** an `apply` run executes every statement under its error policy
- **THEN** the transaction is committed and the report result is `committed`

#### Scenario: Apply stops on error
- **WHEN** an `apply` run with the `stop` policy and the commit unit `single` hits a failing statement
- **THEN** the transaction is rolled back
- **AND** the report result is `failed` and lists the failing statement

#### Scenario: Apply by piece stops on error
- **WHEN** an `apply` run with the `stop` policy and the commit unit `task` hits a failing statement after committing two pieces
- **THEN** the piece in progress is rolled back and the two pieces stay on the target
- **AND** the report result is `partial` and lists the failing statement

#### Scenario: Dry run completes
- **WHEN** a `dry-run` application finishes
- **THEN** the transaction is rolled back and the report result is `rolled_back`

#### Scenario: Process is interrupted
- **WHEN** the application is interrupted before the final `COMMIT`
- **THEN** the transaction in progress is rolled back

### Requirement: Each application writes its own report
Each application SHALL write `aplicacoes/<YYYYmmdd-HHMMSS>-<apply|dry-run>/relatorio.json` and `erros.txt` inside the run directory, without changing `manifest.json` or the artifacts in `comandos/`. The `relatorio.json` SHALL record in `source` where the commands came from: `artifacts` for the `ArtifactApplier` and `generation` for the direct output. It SHALL also record the application id, the commit unit, the pieces (total, committed and the last committed one) and the attempts. A resumed application SHALL reuse the folder of its first attempt.

#### Scenario: Dry run followed by apply
- **WHEN** a run directory receives a dry run and later an apply
- **THEN** each application has its own folder named with its timestamp and mode
- **AND** `manifest.json` and the files in `comandos/` are unchanged

#### Scenario: Report omits password
- **WHEN** the report records the target connection
- **THEN** it includes host, port, database and user
- **AND** it does not include the password

#### Scenario: Source of the commands
- **WHEN** the `ArtifactApplier` writes its report
- **THEN** `relatorio.json` has `"source": "artifacts"`

#### Scenario: Resumed application
- **WHEN** an application with the commit unit `task` is resumed
- **THEN** its report stays in the folder of the first attempt and lists both attempts

### Requirement: Applier refuses modes the target cannot honor
The applier SHALL check the capabilities declared by the target adapter before connecting, and the capabilities of the opened session before executing any command, and SHALL refuse a mode, policy or commit unit the target cannot honor, naming the missing capability. The commit units `phase` and `task` SHALL need the `progress` capability.

#### Scenario: Dry run without transactions
- **WHEN** a dry run is requested for a MongoDB target that is a standalone server
- **THEN** the application is refused
- **AND** the error states that the target does not support transactions

#### Scenario: Continue policy without savepoints
- **WHEN** `--on-error continue` is requested for a MongoDB target
- **THEN** the application is refused
- **AND** the error states that the target does not support savepoints

#### Scenario: Session with less than declared
- **WHEN** the opened session reports no transactions although the adapter declares them
- **THEN** the application ends with result `failed` naming the missing capability
- **AND** no command of the artifacts is executed

#### Scenario: Commit by piece without progress
- **WHEN** `--commit task` is requested for a target adapter that does not declare `progress`
- **THEN** the application is refused before connecting
- **AND** the error states that the target does not support progress records
