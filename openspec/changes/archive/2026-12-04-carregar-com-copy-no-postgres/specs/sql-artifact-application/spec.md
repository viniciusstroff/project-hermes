## ADDED Requirements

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
