## ADDED Requirements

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
