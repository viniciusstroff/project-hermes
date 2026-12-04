## ADDED Requirements

### Requirement: COPY blocks end at task boundaries
With `TARGET_LOAD=copy`, no COPY block SHALL cross the boundary of a task, with or without a checkpoint, so that the artifacts of a sequential and of a parallel generation keep the same bytes.

#### Scenario: Two tasks on the same table
- **WHEN** two tasks in a row insert into the same table with the same columns, with 1 worker and with 4 workers
- **THEN** each task has its own blocks and both runs have the same bytes
