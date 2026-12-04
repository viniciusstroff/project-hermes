## MODIFIED Requirements

### Requirement: Adapters declare capabilities
Each target adapter SHALL declare whether it supports transactions, savepoints, constraint suspension and progress records, and the core SHALL decide what it can do from these capabilities instead of from the adapter name.

#### Scenario: MongoDB capabilities depend on the deployment
- **WHEN** the MongoDB target is a replica set
- **THEN** the adapter declares transactions and progress records as supported and savepoints as unsupported
- **AND** when the MongoDB target is a standalone server, it declares transactions and progress records as unsupported

#### Scenario: PostgreSQL capabilities
- **WHEN** the target is PostgreSQL
- **THEN** the adapter declares transactions, savepoints, constraint suspension and progress records as supported

### Requirement: Target sessions read commands from lines
The `commands()` method of a target session SHALL read commands from any iterable of lines, in the format of the adapter, numbering them from a given first line, so that the same rules apply to an artifact file and to text rendered in memory. A setting reset in a later call SHALL go back to the value of the server, not to the value at the start of that call.

#### Scenario: Applier reads a file
- **WHEN** the `ArtifactApplier` passes the open artifact file to `commands()`
- **THEN** the commands and their line numbers are the same as before

#### Scenario: Rendered text starts in the middle of a phase
- **WHEN** a caller passes the text of one operation with first line 120
- **THEN** the first command of that text has line 120

#### Scenario: PostgreSQL setting changed by an earlier call
- **WHEN** one call to `commands()` reads `SET standard_conforming_strings = off;` and a later call on the same session reads a string with a backslash
- **THEN** the later call reads the string with the setting off
- **AND** after `end_artifact()` the session reads with the value of the server again

#### Scenario: PostgreSQL reset in a later call
- **WHEN** one call reads `SET standard_conforming_strings = off;` and a later call on the same session reads `RESET standard_conforming_strings;` followed by a string with a backslash
- **THEN** the later call reads the string with the value of the server

## ADDED Requirements

### Requirement: Target sessions begin again after a commit
The `begin()` method of a target session SHALL start a transaction and SHALL be callable again after `commit()`, on the same connection, without repeating the one-time preparation of the session and without losing the settings of the artifact in progress.

#### Scenario: PostgreSQL session begins twice
- **WHEN** a PostgreSQL session commits a piece that ran `SET standard_conforming_strings = off;` and begins again
- **THEN** it does not read the server settings again
- **AND** `end_artifact()` still goes back to the value of the server

#### Scenario: MongoDB session begins twice
- **WHEN** a MongoDB session commits and begins again
- **THEN** it starts a new transaction in the same client session

### Requirement: Target sessions record progress and session state
A target session that declares `progress` SHALL create its control place on request, outside the transaction of a piece, creating only what is missing; SHALL read the recorded pieces and discarded applications, returning nothing when the control place does not exist; SHALL record a piece and a discarded application inside the open transaction; and SHALL return and restore a serializable session state that lets a new connection read and run the rest of an artifact as the old connection would.

#### Scenario: PostgreSQL control place
- **WHEN** a PostgreSQL session prepares its control place on a target without the schema `hermes`
- **THEN** it creates the schema `hermes` and the tables `aplicacao_trechos` and `aplicacoes_descartadas`, with their keys, and commits

#### Scenario: Reading without a control place
- **WHEN** a session reads the progress on a target without the control place
- **THEN** it returns no piece and creates nothing

#### Scenario: PostgreSQL session state
- **WHEN** a piece ran `SELECT pg_catalog.set_config('search_path', '', false);` and `SET standard_conforming_strings = off;`
- **THEN** the session state holds both settings and the splitter flag
- **AND** a new session that restores the state reads and runs the next command with both

#### Scenario: MongoDB control place
- **WHEN** a MongoDB session prepares its control place
- **THEN** it creates the collections `hermes_aplicacao_trechos` and `hermes_aplicacoes_descartadas` with unique indexes on the same keys as the PostgreSQL tables
