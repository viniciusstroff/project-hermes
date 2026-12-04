# sql-artifact-application Specification

## Purpose
Define how the artifacts of a generated run are applied to the target through a session of the target adapter, in a single transaction by default or by piece as the application-checkpoints capability defines, with apply and dry-run modes, stop and continue error policies checked against the capabilities of the target and one report per application.
## Requirements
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

### Requirement: Applier refuses incomplete runs
The applier SHALL refuse a run directory before connecting to the target when the manifest status is not `success`, when the manifest does not record the target adapter or lists no artifact, when a listed artifact is missing or lies outside the run directory, or when an artifact format differs from the format of the target adapter.

#### Scenario: Generation failed
- **WHEN** the run manifest status is `failed` or `running`
- **THEN** the applier stops with an error naming the status
- **AND** no connection to the target is opened

#### Scenario: Listed artifact missing
- **WHEN** the manifest lists `comandos/02_copy_compatible_entities.sql` and the file does not exist
- **THEN** the applier stops with an error naming the missing artifact

#### Scenario: Format of another adapter
- **WHEN** the manifest lists a `jsonl` artifact and records a `postgres` target
- **THEN** the applier stops with an error naming the artifact and both formats

#### Scenario: Artifact outside the run
- **WHEN** a listed artifact path points outside the run directory
- **THEN** the applier stops without reading it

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

### Requirement: Continue policy records errors and keeps going
With the `continue` policy the applier SHALL roll back only the failing commands, record each failure and keep applying the remaining commands. The default policy SHALL be `stop` for `apply`, and for `dry-run` it SHALL be `continue` when the target supports savepoints and `stop` otherwise.

#### Scenario: One command fails inside a batch
- **WHEN** one command fails inside a batch under the `continue` policy
- **THEN** the other commands of that batch remain applied in the transaction
- **AND** the report records the file, command number, starting line, error code given by the adapter and message of the failing command

#### Scenario: Default policies
- **WHEN** no error policy is given
- **THEN** `apply` uses `stop`
- **AND** `dry-run` uses `continue` on PostgreSQL and `stop` on MongoDB

### Requirement: Applier controls transaction and session state
When the target adapter is PostgreSQL, the application SHALL skip transaction control statements and psql meta-commands found in artifacts, SHALL reset session settings after each artifact, and SHALL skip `setval` calls in dry-run mode, counting each skipped statement by reason in the report. These rules SHALL live in the PostgreSQL adapter and SHALL NOT apply to other adapters.

#### Scenario: Dump wraps large objects in a transaction
- **WHEN** a PostgreSQL artifact contains `BEGIN;` and `COMMIT;` statements
- **THEN** the applier does not execute them and counts them as skipped transaction control

#### Scenario: Dump contains psql meta-commands
- **WHEN** a PostgreSQL statement starts with a backslash meta-command such as `\restrict`
- **THEN** the applier does not send it to the server and counts it as a skipped meta-command

#### Scenario: Dump changes search_path
- **WHEN** the PostgreSQL copy artifact runs `SELECT pg_catalog.set_config('search_path', '', false);`
- **THEN** the session runs `RESET ALL` before the next artifact

#### Scenario: Dry run meets setval
- **WHEN** a PostgreSQL `dry-run` application reaches a statement that calls `setval`
- **THEN** the statement is not executed and is counted as a skipped sequence change

#### Scenario: Dump from a newer pg_dump
- **WHEN** a copy artifact written by `pg_dump` 17 runs `SET transaction_timeout = 0;` on a PostgreSQL 16 target
- **THEN** the statement is not executed and is counted as a skipped unknown setting
- **AND** a `SET` or `set_config` of a parameter the server has runs as before

### Requirement: Statements are split by PostgreSQL lexical rules
The PostgreSQL target session SHALL split `.sql` artifacts into commands, ending a statement only at a semicolon outside string literals, escape string literals, quoted identifiers, dollar-quoted strings and comments, and following the `standard_conforming_strings` setting of the server.

#### Scenario: Semicolons inside literals
- **WHEN** an artifact contains `INSERT INTO t VALUES ('a;b', E'c\';d', $x$e;f$x$);` followed by another statement
- **THEN** the splitter yields two statements and the first one keeps its literals intact

#### Scenario: Statement without final semicolon
- **WHEN** an artifact ends with a statement without a semicolon
- **THEN** the splitter yields it as the last statement

#### Scenario: Unterminated literal
- **WHEN** an artifact ends inside an unterminated string literal
- **THEN** the application fails with an error naming the file and the line where the literal starts

#### Scenario: Splitter belongs to the adapter
- **WHEN** code looks for the splitter in `core.apply`
- **THEN** it is not there, because it lives in the PostgreSQL adapter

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

### Requirement: Target connection comes from the target keys
`Aplicar.py` SHALL take the target adapter from the run manifest and its connection parameters from `TARGET_*` environment variables, with the same names used in the client `.env`, and SHALL NOT read libpq variables.

#### Scenario: Apply a MongoDB run
- **WHEN** `Aplicar.py` runs on a run directory whose manifest records a `mongodb` target, with `TARGET_URI` set
- **THEN** it connects through the MongoDB adapter and shows the target and mode before starting

#### Scenario: Target keys missing
- **WHEN** the parameters required by the target adapter are not set
- **THEN** `Aplicar.py` exits with code 2 naming the missing `TARGET_*` keys

#### Scenario: Libpq variables are ignored
- **WHEN** only `PGHOST`, `PGDATABASE`, `PGUSER` and `PGPASSWORD` are set
- **THEN** `Aplicar.py` exits with code 2 naming the missing `TARGET_*` keys

#### Scenario: Target adapter differs from the manifest
- **WHEN** `TARGET_ADAPTER` names an adapter other than the one recorded in the manifest
- **THEN** `Aplicar.py` exits with code 2 naming both adapters

### Requirement: Applier reads artifacts without translating line breaks
The `ArtifactApplier` and `split_sql_file()` SHALL read artifacts without translating line breaks. A carriage return inside a literal SHALL reach the target as it is in the artifact, and a `--` comment SHALL end at `\n` or `\r`, as in the PostgreSQL lexer.

#### Scenario: CRLF inside a literal
- **WHEN** an artifact holds `INSERT INTO notes VALUES ('linha 1\r\nlinha 2');`
- **THEN** the command executed on the target holds `\r\n` inside the literal

#### Scenario: Lone carriage return inside a literal
- **WHEN** an artifact holds a literal with a lone `\r`
- **THEN** the command executed on the target holds the lone `\r`

#### Scenario: Comment ended by a carriage return
- **WHEN** an artifact holds `-- comentário` followed by `\r` and a command on the same physical line
- **THEN** the splitter ends the comment at the `\r` and reads the command, as the PostgreSQL server does

### Requirement: PostgreSQL applies COPY blocks in text format
The PostgreSQL splitter SHALL read a `COPY ... FROM stdin` statement and the data lines after it, up to a line holding only `\.`, as one command, without reading the data lexically. Text after the semicolon on the line of the statement and input ending before the terminator SHALL be read errors. The PostgreSQL session SHALL run the block with the COPY protocol and SHALL refuse the binary and CSV formats.

#### Scenario: Data that looks like SQL
- **WHEN** a COPY block holds rows with `;`, `'`, `$$`, `--` and `/*`
- **THEN** the splitter yields one command with those rows as data and splits the statements after `\.` as usual

#### Scenario: Block without terminator
- **WHEN** an artifact ends inside a COPY block
- **THEN** the application fails naming the file and the line of the COPY statement

#### Scenario: Binary format
- **WHEN** an artifact holds `COPY t FROM stdin WITH (FORMAT binary);`
- **THEN** the application fails stating that only the text format is accepted

### Requirement: Errors in a COPY block name the row
Under the `stop` policy, a COPY block that fails on a row SHALL be reported with the line of that row in the artifact when the server names the row, and with the line of the COPY statement otherwise. Under the `continue` policy, a failing block SHALL be replayed row by row, each row with its own savepoint, recording the failing rows and keeping the others.

#### Scenario: Stop on a row
- **WHEN** the third row of a COPY block starting on line 10 breaks a unique key under `stop`
- **THEN** the report points to line 13

#### Scenario: Continue on a row
- **WHEN** one row of a COPY block of 1,000 rows fails under `continue`
- **THEN** the other 999 rows are applied and `erros.txt` names the failing row

### Requirement: Report counters count rows
The `executed` counter of each file SHALL count rows: one per command for statements and one per data row for COPY blocks, so that the same run reports the same counters with `insert` and with `copy`.

#### Scenario: Same counters
- **WHEN** the same migration is generated with `TARGET_LOAD=insert` and with `TARGET_LOAD=copy` and both runs are applied
- **THEN** the load phase of both reports has the same `executed` counter

### Requirement: Failing parallel pieces name their place in the piece
When a command of a piece run by a worker ends the application, the failure SHALL name the artifact, the piece, the task, the command number within the piece and the line of the artifact.

#### Scenario: Stop in a parallel piece
- **WHEN** the twelfth command of the piece `students` fails under `stop` in a worker
- **THEN** the report failure reads `03_load_transformed_data.sql, trecho 4 (students), comando 12 do trecho, linha <line>`

