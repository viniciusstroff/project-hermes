# application-checkpoints Specification

## Purpose
Define how an application commits by artifact or by piece of the generation checkpoint, records the progress of each piece on the target within its transaction, ends as partial after a failure, resumes from the first piece not committed and keeps a new application from running over an incomplete one.
## Requirements
### Requirement: Applier commits by the chosen unit
The applier SHALL accept a commit unit `single`, `phase` or `task`, `single` by default. With `single` it SHALL run every artifact in one transaction. With `phase` it SHALL commit after each artifact. With `task` it SHALL commit after each piece of the piece plan. The dry run and the direct output SHALL accept only `single`.

#### Scenario: Default unit
- **WHEN** `Aplicar.py` runs without `--commit`
- **THEN** every artifact runs in one transaction, as before

#### Scenario: Commit by phase
- **WHEN** `Aplicar.py` runs with `--commit phase`
- **THEN** the applier commits after the last command of each artifact

#### Scenario: Dry run with a commit unit
- **WHEN** `Aplicar.py` runs with `--dry-run --commit task`
- **THEN** it exits with an error before connecting, stating that the dry run ends in ROLLBACK and accepts only `single`

#### Scenario: Migracao.py with direct output
- **WHEN** `Migracao.py` runs with `--output direct --apply --commit task`
- **THEN** it exits with an error stating that `--commit` needs `--output file`

### Requirement: Pieces come from the generation checkpoint
With `task`, the applier SHALL build one piece per task mark of the run `checkpoint.json` and one piece per non-empty byte range outside the marks, covering each artifact from its first to its last byte. Each piece SHALL be read on its own, as a byte range of the artifact decoded as UTF-8 without line break translation, keeping the command and line numbering of the artifact. An artifact whose checkpoint is not usable SHALL be one piece, and the reason SHALL be shown and recorded in the report.

#### Scenario: Load phase with tasks
- **WHEN** `03_load_transformed_data.sql` has the marks `courses`, `students` and `teachers`, with comments before the first one
- **THEN** the plan has a piece for the comments followed by one piece per task, in file order

#### Scenario: Phase without tasks
- **WHEN** `01_prepare_target.sql` has no mark
- **THEN** the plan has one piece for the whole artifact

#### Scenario: Pieces read the same commands
- **WHEN** the commands of every piece of an artifact are read one piece after the other
- **THEN** they are the same commands, with the same line numbers, as reading the whole artifact

#### Scenario: Edited artifact
- **WHEN** an artifact differs in size or sha256 from the `closed` record of its phase in `checkpoint.json`
- **THEN** that artifact is one piece and the reason names the artifact
- **AND** the other artifacts keep their task pieces

#### Scenario: Boundary inside a line
- **WHEN** a mark starts or ends where the previous byte is not a line break, or between `\r` and `\n`
- **THEN** that artifact is one piece

### Requirement: Progress is recorded on the target within each piece
With `phase` or `task`, the applier SHALL record each piece on the target through the session of the target adapter, inside the transaction of the piece and before its commit, with the application, its fingerprint, the artifact, the piece number and range, the task, whether it is the last piece of the application, the session state, the next command and line and the counters of the artifact. After each commit, it SHALL write a mirror of the progress to `progresso.json` in the application folder, atomically and under a lock.

#### Scenario: PostgreSQL control table
- **WHEN** a PostgreSQL application with `--commit task` commits its first piece
- **THEN** `hermes.aplicacao_trechos` holds one row for that piece, written in the same transaction as its commands

#### Scenario: Control schema created by a DBA
- **WHEN** the schema `hermes` and its tables already exist and the load user may only insert and select on them
- **THEN** the application creates nothing and records its pieces

#### Scenario: Crash between commit and mirror
- **WHEN** the process stops after the commit of piece 4 and before `progresso.json` records it
- **THEN** the target holds piece 4 and a resume starts at piece 5

#### Scenario: Control tables outside constraint suspension
- **WHEN** a generation suspends constraints without a list of entities on a PostgreSQL target with the schema `hermes`
- **THEN** the tables of the schema `hermes` are not in the list

### Requirement: Failed piece applications end as partial
When an application with `phase` or `task` fails or is interrupted after at least one piece was committed, the report result SHALL be `partial` and the process SHALL exit with code 3. The summary SHALL show the resume command and, when the target suspends constraints and a piece of the prepare phase was committed before the finalize phase ended, warn that constraints may be suspended. Before the first piece, the console SHALL warn that the prepare phase becomes final at the first commit and that readers of the target see the load half done.

#### Scenario: Failure in the load phase
- **WHEN** a command of the piece `students` fails under `stop` after the pieces before it were committed
- **THEN** the piece `students` is rolled back and the pieces before it stay on the target
- **AND** the result is `partial`, the exit code is 3 and the summary shows `Aplicar.py <run> --resume <folder>`

#### Scenario: Failure in the first piece
- **WHEN** the first piece fails
- **THEN** the result is `failed`, as in a single transaction

### Requirement: A failed piece application resumes from the first piece not committed
`Aplicar.py --resume <folder>` SHALL reopen the application folder and continue the application from the first piece the target does not hold. It SHALL refuse when the application has no piece on the target, has finished or was discarded, when the recomputed fingerprint differs from the recorded one, when the pieces on the target are not a prefix of the plan or when the mirror holds a piece the target lacks. It SHALL restore the session state of the last committed piece, the counters and the numbering, and truncate `erros.txt` to its recorded size, so that the target and the report end as after a clean application.

#### Scenario: Resume after a failure
- **WHEN** an application stopped in the piece `students` and the cause was fixed
- **THEN** `--resume` runs `students` and the pieces after it, the result is `committed` and the report lists two attempts
- **AND** the target, the counters and `erros.txt` match those of a clean application

#### Scenario: Artifact changed
- **WHEN** an artifact changed after the first attempt
- **THEN** the resume is refused before connecting, naming the artifact

#### Scenario: Different commit unit
- **WHEN** `--resume` comes with `--commit phase` for an application that used `task`
- **THEN** the resume is refused naming both units

#### Scenario: Target ahead of the mirror
- **WHEN** the target holds one piece more than `progresso.json`
- **THEN** the resume starts after the piece on the target and fixes the mirror

#### Scenario: Application folder missing
- **WHEN** the application folder does not exist and the target holds its pieces
- **THEN** the resume creates the folder from the rows on the target
- **AND** the report records that the errors of earlier attempts are not in `erros.txt`

#### Scenario: Session state restored
- **WHEN** a committed piece of the copy phase left `search_path` empty and the resume starts in the next piece of that phase
- **THEN** the new session has `search_path` empty before the first command

### Requirement: A new application refuses a target with an incomplete one
Every new application, in any commit unit, in the dry run and in the direct output, SHALL read the progress on the target in its first transaction and SHALL refuse to go on when an application on the target has pieces, none of them last, and was not discarded. The message SHALL name the application, its last committed piece and the resume command. With `--discard-incomplete`, the new application SHALL record each incomplete application as discarded in its first transaction and go on.

#### Scenario: New application over a partial load
- **WHEN** `Aplicar.py` runs on a target where an earlier application ended `partial`
- **THEN** it refuses before executing any command of the artifacts and shows the resume command

#### Scenario: Discard and apply
- **WHEN** `Aplicar.py` runs with `--discard-incomplete` on that target
- **THEN** `hermes.aplicacoes_descartadas` records the earlier application and the new application goes on

#### Scenario: Discard rolled back
- **WHEN** a dry run runs with `--discard-incomplete`
- **THEN** the discard is rolled back with the rest and the earlier application is still incomplete

#### Scenario: Target without control tables
- **WHEN** the target has no schema `hermes`
- **THEN** the check finds no incomplete application and creates nothing

### Requirement: Task pieces that do not conflict are applied in parallel
With more than one worker, which needs the commit unit `task`, the applier SHALL run in worker sessions, at the same time, the task pieces of a group: consecutive task pieces of the same artifact and sequence whose writes are recorded and hold no `Native` nor file written directly. A piece SHALL start only when every earlier piece of its group that writes one of its tables has finished. Every other piece SHALL run alone in the main session, between groups. Each worker SHALL commit each piece with its progress record, as the main session does.

#### Scenario: Tasks on different tables
- **WHEN** a group holds `courses`, `students` and `enrollments`, each writing its own tables, and the application runs with 4 workers
- **THEN** the three pieces run at the same time in three sessions, each committed with its progress record

#### Scenario: Tasks sharing a table
- **WHEN** `students` and `teachers` of the same group both write `phones`
- **THEN** `teachers` starts only after `students` committed

#### Scenario: Task with native SQL
- **WHEN** a task piece of the group emitted a `Native` operation
- **THEN** it runs alone in the main session and splits the group

#### Scenario: Workers without the task unit
- **WHEN** `Aplicar.py` runs with `--workers 4` and without `--commit task`
- **THEN** it exits with an error before connecting

### Requirement: A parallel application ends like a sequential one
The target, the report counters, the command numbering and `erros.txt` of an application with workers SHALL be the same as those of the same application with one worker. Results of parallel pieces SHALL be merged into the report and `erros.txt` in file order, as soon as every earlier piece of the group finished.

#### Scenario: Same target and report
- **WHEN** the same run is applied with 1 worker and with 4 workers on two copies of the target
- **THEN** both targets hold the same rows, serial ids included, and both reports have the same counters and the same `erros.txt`

#### Scenario: Error in a parallel piece
- **WHEN** a row of a parallel piece fails under `continue`
- **THEN** `erros.txt` names it with the command number and line of the artifact, in file order among the other errors

### Requirement: Progress records hold the results of their piece
Each progress record SHALL hold the counters, the number of commands and of lines of its own piece, and, for a parallel piece, its errors. The resume SHALL rebuild the counters of each artifact by adding its committed pieces.

#### Scenario: Control table of an earlier version
- **WHEN** `hermes.aplicacao_trechos` exists without the column `erros`
- **THEN** the PostgreSQL session adds the column when it prepares the control place

### Requirement: A parallel application resumes in the middle of a group
The pieces committed by a failed parallel application SHALL be accepted as a prefix of the plan plus any subset of the first incomplete group. The resume SHALL run the missing pieces of that group, merge the committed ones from their records without running them again and go on, ending with the same target and report as a clean application.

#### Scenario: Failure in the middle of a group
- **WHEN** `teachers` fails while `courses`, `students` and `enrollments` of the same group committed
- **THEN** the resume runs `teachers` and the pieces after the group, and the report and `erros.txt` match those of a clean application

