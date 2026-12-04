## MODIFIED Requirements

### Requirement: Resume refuses an incompatible run
The checkpoint SHALL record a fingerprint of the run: a hash of the source files of `core/`, adapters and server versions, connection descriptions without passwords plus a hash of the URI, debug limit, output type, format and load mode, a hash of the loaded reference maps and the target catalog used to render `SuspendConstraints`. A resume with a different fingerprint SHALL be refused, naming what changed. The number of workers SHALL NOT be part of the fingerprint.

#### Scenario: Reference map changed
- **WHEN** a row of the reference map `student_statuses` changed in the target between the failure and the resume
- **THEN** the resume is refused, naming the reference maps

#### Scenario: Different number of workers
- **WHEN** a generation fails with 4 workers and resumes with 2
- **THEN** the resume goes on

#### Scenario: Different load mode
- **WHEN** a generation fails with `TARGET_LOAD=insert` and resumes with `TARGET_LOAD=copy`
- **THEN** the resume is refused, naming the output

## ADDED Requirements

### Requirement: Resume replays COPY blocks byte for byte
With `TARGET_LOAD=copy`, the artifacts of a resumed generation SHALL have the same bytes as those of a clean generation, and the skip mode SHALL compare the text the renderer gives out, closing any open block before it checks the position of a confirmed task.

#### Scenario: Resume with COPY blocks
- **WHEN** a generation with `TARGET_LOAD=copy` fails in the third task and resumes
- **THEN** the phase artifacts have the same bytes as those of a clean generation
