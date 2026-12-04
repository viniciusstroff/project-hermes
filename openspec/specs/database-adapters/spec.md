# database-adapters Specification

## Purpose
Define how source and target connections are declared by name and resolved to adapters, how adapters load their drivers, check the server version and declare capabilities, and how compatible entities, the optional pg_dump copy and the MongoDB adapter work.
## Requirements
### Requirement: Connections are declared by name
The client configuration SHALL declare each source as a group of keys `SOURCE_<NAME>_*` with a `SOURCE_<NAME>_ADAPTER` key, and the target as `TARGET_ADAPTER` plus `TARGET_*` keys. The source name is the lower-case `<NAME>`, and the remaining suffixes of each group are passed to the adapter as its parameters.

#### Scenario: Two sources of different databases
- **WHEN** the `.env` declares `SOURCE_V1_ADAPTER=postgres` and `SOURCE_LEGADO_ADAPTER=firebird` with their parameters
- **THEN** the context opens both sources
- **AND** `context.source('v1')` and `context.source('legado')` return engines backed by the PostgreSQL and Firebird adapters

#### Scenario: Missing adapter parameter
- **WHEN** a connection group lacks a parameter its adapter requires
- **THEN** the run stops before generation with an error naming the connection and the missing keys

#### Scenario: Unknown source name
- **WHEN** a migration asks for a source that the `.env` does not declare
- **THEN** the error names the requested source and lists the declared ones

### Requirement: Adapters are resolved by a registry and load drivers on demand
The adapter registry SHALL resolve the built-in names `postgres`, `firebird` and `mongodb`, SHALL import any other value in the form `package.module:Class`, and SHALL import a database driver only when an adapter that needs it connects.

#### Scenario: Only the used driver is required
- **WHEN** a client uses only PostgreSQL connections in an environment without `firebirdsql` and `pymongo`
- **THEN** generation and application run normally

#### Scenario: Third-party adapter by path
- **WHEN** the `.env` declares `TARGET_ADAPTER=hermes_extra.cassandra:CassandraTarget`
- **THEN** the registry imports that class and uses it as the target adapter
- **AND** it refuses the class with a clear error if a method of the target contract is missing

#### Scenario: Adapter without the requested role
- **WHEN** the `.env` declares `TARGET_ADAPTER=firebird`
- **THEN** the run stops with an error stating that the `firebird` adapter has no target role

### Requirement: Adapters detect the server version and enforce their supported range
Each adapter SHALL read the server version when it connects, SHALL declare the range it supports for each role, and SHALL stop the run before generation when the server is outside that range. Behavior that differs between versions SHALL stay inside the adapter.

#### Scenario: Supported versions
- **WHEN** the source is PostgreSQL 9.6 or 17 and the target is PostgreSQL 12 or newer
- **THEN** the run proceeds without version-specific configuration

#### Scenario: Unsupported version
- **WHEN** a source server is older than the range its adapter declares
- **THEN** the run stops before generation with an error naming the adapter, the server version and the supported range

#### Scenario: Version recorded in the manifest
- **WHEN** a run starts
- **THEN** `manifest.json` records, for each source and for the target, the adapter name and the server version, without passwords

#### Scenario: Target older than its range
- **WHEN** the target is PostgreSQL 11
- **THEN** the run stops before generation stating that the `postgres` adapter accepts targets from version 12

#### Scenario: Firebird version
- **WHEN** a Firebird source connects
- **THEN** the adapter reads `ENGINE_VERSION` and refuses a server older than 2.5
- **AND** a server that cannot report its version is refused with the connection named in the message

### Requirement: Drivers and client tools are installed per adapter
The core requirements SHALL NOT include database drivers. Each adapter SHALL list its driver in `requirements/<adapter>.txt`, and the Hermes image SHALL install the PostgreSQL client tools only when the `PG_CLIENT_VERSION` build argument names a major version.

#### Scenario: Client with PostgreSQL only
- **WHEN** a client installs `requirements.txt` and `requirements/postgres.txt`
- **THEN** generation and application run without `firebirdsql`

#### Scenario: Image without client tools
- **WHEN** the image is built without `PG_CLIENT_VERSION`
- **THEN** it has the drivers of every adapter and no `pg_dump` nor `psql`
- **AND** a source with `NATIVE_COPY=pg_dump` stops before generation stating that the binary does not run

#### Scenario: Image with a newer client
- **WHEN** the image is built with `PG_CLIENT_VERSION=17` and the source server is PostgreSQL 9.6
- **THEN** the native copy runs, because a newer `pg_dump` exports from an older server

### Requirement: Adapters declare capabilities
Each target adapter SHALL declare whether it supports transactions, savepoints, constraint suspension and progress records, and the core SHALL decide what it can do from these capabilities instead of from the adapter name.

#### Scenario: MongoDB capabilities depend on the deployment
- **WHEN** the MongoDB target is a replica set
- **THEN** the adapter declares transactions and progress records as supported and savepoints as unsupported
- **AND** when the MongoDB target is a standalone server, it declares transactions and progress records as unsupported

#### Scenario: PostgreSQL capabilities
- **WHEN** the target is PostgreSQL
- **THEN** the adapter declares transactions, savepoints, constraint suspension and progress records as supported

### Requirement: Compatible entities are copied through the adapters
The migration SHALL list the entities that pass without transformation in `compatible_entities()` as `CopyEntity(entity, source=..., target=None)`, each one bound to a named source and optionally renamed, and the core SHALL copy them in the `copy_compatible_entities` phase by reading each one from its source adapter and emitting one `Insert` per row.

#### Scenario: Copy between different databases
- **WHEN** `compatible_entities()` returns `holidays` with a PostgreSQL source and a MongoDB target
- **THEN** every `holidays` row is written to the `holidays` collection

#### Scenario: Entity not listed
- **WHEN** a source table exists but is not returned by `compatible_entities()` nor read by a migration
- **THEN** nothing from it reaches the target

#### Scenario: Renamed entity
- **WHEN** `compatible_entities()` returns `CopyEntity('public.cidades_v1', source='v1', target='public.cidades')`
- **THEN** every row of `public.cidades_v1` is written to `public.cidades`

#### Scenario: Debug mode
- **WHEN** debug mode sets a limit of 5
- **THEN** each compatible entity is copied row by row with at most 5 rows, even when a native copy is enabled

### Requirement: PostgreSQL native copy is optional and version-checked
The PostgreSQL source adapter SHALL offer `pg_dump` as an optional native copy for the same entity list when the target is also PostgreSQL, and SHALL refuse to run it when the major version of the `pg_dump` binary is older than the source server.

#### Scenario: Native copy enabled
- **WHEN** `SOURCE_V1_NATIVE_COPY=pg_dump` is set, the target is PostgreSQL and the `pg_dump` binary is as new as the source server
- **THEN** the `copy_compatible_entities` artifact comes from `pg_dump` limited to the listed entities

#### Scenario: Binary older than the server
- **WHEN** native copy is enabled with `pg_dump` 9.6 and the source server is PostgreSQL 17
- **THEN** the run stops before generation with an error naming both versions

#### Scenario: Native copy with another target
- **WHEN** native copy is enabled and the target adapter is not `postgres`
- **THEN** the run stops before generation with an error naming the `NATIVE_COPY` key and the target adapter

#### Scenario: Renamed entity with native copy
- **WHEN** native copy is enabled and one compatible entity of that source is renamed
- **THEN** `pg_dump` copies the entities that keep their name
- **AND** the renamed entity is copied row by row, before the included `pg_dump` output

### Requirement: MongoDB adapter reads and writes documents
The MongoDB adapter SHALL act as source and target: it SHALL translate a `SourceQuery` into `find`, run a `NativeQuery` as an aggregation pipeline, write operations as Extended JSON lines and apply them in a session transaction.

#### Scenario: Neutral query on MongoDB
- **WHEN** a `SourceQuery('tb_aluno', fields=('cod_aluno', 'cpf'), order_by=('cod_aluno',), limit=100)` runs on the MongoDB source
- **THEN** the adapter returns at most 100 documents ordered by `cod_aluno` with only the two fields

#### Scenario: Types preserved in the artifact
- **WHEN** an `Insert` with a date, a `Decimal` and binary data is rendered by the MongoDB target
- **THEN** the `.jsonl` line keeps the three types in Extended JSON
- **AND** the applied document has the same values and types

#### Scenario: Operations without meaning
- **WHEN** `SuspendConstraints`, `ResumeConstraints` or `ResetIdentity` reach the MongoDB target
- **THEN** no command is written for them

#### Scenario: Connection keys
- **WHEN** a MongoDB connection declares `TARGET_URI` and `TARGET_NAME`
- **THEN** the adapter connects with the URI and uses the named database, or the database of the URI when `TARGET_NAME` is empty
- **AND** the manifest records the database without the URI

#### Scenario: Nested field on MongoDB
- **WHEN** a `SourceQuery` asks a MongoDB source for `endereco.cidade`
- **THEN** each row has the value at that path under the key `endereco.cidade`

#### Scenario: Batched inserts keep their command numbers
- **WHEN** the third insert of a batch of consecutive inserts into one collection fails with a duplicate key
- **THEN** the application ends with result `failed` naming that command and its line
- **AND** the report records the MongoDB error code `11000`
- **AND** nothing of the application stays in the target

#### Scenario: Transaction time limit
- **WHEN** a MongoDB session opens
- **THEN** the report records the `transactionLifetimeLimitSeconds` of the server when the user can read it

### Requirement: The same migration runs on different adapters
A migration that uses only `SourceQuery`, operations and strategies SHALL run without changes when its source or its target adapter is replaced in the `.env`.

#### Scenario: Reference client across databases
- **WHEN** the `AcmeEdu` migration runs from PostgreSQL to MongoDB and from MongoDB to PostgreSQL with the same data
- **THEN** both runs end committed with no failing command
- **AND** the check script finds the same people, phones and enrollments in both targets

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

### Requirement: Target sessions can wait between commands
The `session()` method of a target adapter SHALL accept `waits_between_commands`, false by default. When it is true, the session SHALL keep its transaction open while the caller takes time between commands, turning off the idle limits of the adapter that would end it.

#### Scenario: PostgreSQL session for the direct output
- **WHEN** a PostgreSQL session is opened with `waits_between_commands=True`
- **THEN** it sets `idle_in_transaction_session_timeout` to zero when the transaction begins
- **AND** it sets it again after each `RESET ALL`

#### Scenario: Session for the applier
- **WHEN** a session is opened without `waits_between_commands`
- **THEN** it changes no idle limit

#### Scenario: MongoDB session
- **WHEN** a MongoDB session is opened with `waits_between_commands=True`
- **THEN** it behaves as without the option, because the transaction limit of the server is not an idle limit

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

### Requirement: Target adapters declare their load modes
Each target adapter SHALL declare the load modes it accepts and SHALL read the chosen one from `TARGET_LOAD`, `insert` by default. The PostgreSQL adapter SHALL accept `insert` and `copy`. The MongoDB adapter SHALL accept only `insert` and SHALL refuse `copy` when connecting, stating that its session already batches inserts.

#### Scenario: Default load
- **WHEN** the client `.env` has no `TARGET_LOAD`
- **THEN** the target adapter loads with `insert`

#### Scenario: Unknown load
- **WHEN** `TARGET_LOAD=bulk` is set for a PostgreSQL target
- **THEN** the connection is refused naming `TARGET_LOAD` and the accepted values

#### Scenario: COPY on MongoDB
- **WHEN** `TARGET_LOAD=copy` is set for a MongoDB target
- **THEN** the connection is refused, stating that the MongoDB session already batches inserts

### Requirement: The PostgreSQL target reads column types for the COPY load
With `TARGET_LOAD=copy`, the PostgreSQL target adapter SHALL read, when target reads close, the base type of each column of the target tables and the search path, and SHALL render a value into a COPY row only when the column would read it as the INSERT literal would. Otherwise rendering SHALL fail naming the table, the column and the Python type, without the value.

#### Scenario: Fraction into an integer column
- **WHEN** an `Insert` brings `Decimal('2.50')` for an `integer` column with `TARGET_LOAD=copy`
- **THEN** the generation fails naming the table, the column and `Decimal`

#### Scenario: Integer without decimals
- **WHEN** an `Insert` brings `Decimal('2')` for an `integer` column with `TARGET_LOAD=copy`
- **THEN** the COPY row holds `2`

#### Scenario: Text and dates
- **WHEN** an `Insert` brings text, a date or `None` for any column with `TARGET_LOAD=copy`
- **THEN** the COPY row holds the same text the INSERT literal would, escaped for the COPY text format, or `\N`

