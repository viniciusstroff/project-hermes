## ADDED Requirements

### Requirement: Failing parallel pieces name their place in the piece
When a command of a piece run by a worker ends the application, the failure SHALL name the artifact, the piece, the task, the command number within the piece and the line of the artifact.

#### Scenario: Stop in a parallel piece
- **WHEN** the twelfth command of the piece `students` fails under `stop` in a worker
- **THEN** the report failure reads `03_load_transformed_data.sql, trecho 4 (students), comando 12 do trecho, linha <line>`
