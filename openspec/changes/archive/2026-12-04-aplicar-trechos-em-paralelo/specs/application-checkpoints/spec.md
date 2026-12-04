## ADDED Requirements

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
