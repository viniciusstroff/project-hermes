## ADDED Requirements

### Requirement: Direct output refuses the COPY load
The direct and hybrid outputs SHALL refuse a target adapter whose load mode is `copy`, before connecting to the target, stating that the direct output runs each command before `write()` returns.

#### Scenario: Direct output with COPY
- **WHEN** `Migracao.py` runs with `--output direct --apply` and `TARGET_LOAD=copy`
- **THEN** it exits with an error before running any command on the target

#### Scenario: Hybrid output with COPY
- **WHEN** `Migracao.py` runs with `--output hybrid --dry-run` and `TARGET_LOAD=copy`
- **THEN** it exits with the same error
