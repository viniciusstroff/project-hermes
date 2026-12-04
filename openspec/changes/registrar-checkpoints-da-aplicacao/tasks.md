## 1. Prerequisites

- [ ] 1.1 Make the PostgreSQL splitter take the value a `RESET standard_conforming_strings` gives from the session, the value of the server, instead of the value at the start of the call.
- [ ] 1.2 Move `_CountedLines` from the direct output to `core/apply/execution.py` and add `read_range(path, start, end)`, which reads a byte range of an artifact as UTF-8 lines without line break translation.
- [ ] 1.3 Make the applier read each artifact as one piece through `read_range`, keeping its command and line numbering, with no change in behavior.

## 2. Piece Plan

- [ ] 2.1 Add `generation_phases(run_dir)` to `core/checkpoint.py` as the only reader of the `checkpoint.json` format outside it.
- [ ] 2.2 Create `core/apply/pieces.py` with `plan_pieces(run, commit)`: one piece per artifact for `single` and `phase`; for `task`, one piece per mark and per non-empty range outside the marks, with the checks of the checkpoint per artifact and the fallback reason.

## 3. Session Contract

- [ ] 3.1 Make `begin()` callable again after `commit()`: a one-time `_open()` in the PostgreSQL session and one client session with a transaction per `begin()` in the MongoDB session.
- [ ] 3.2 Add the `progress` capability, `ProgressRecord`, `TargetProgress` and the session methods `prepare_progress`, `read_progress`, `record_progress`, `record_discard`, `resume_state` and `restore` to `core/application.py`, and the commit unit to the capability check.
- [ ] 3.3 Implement progress and session state in the PostgreSQL session, and make `_catalog_tables()` skip the schema `hermes`.
- [ ] 3.4 Implement progress in the MongoDB session.

## 4. Commit by Piece

- [ ] 4.1 Add the commit units and the `partial` result to `core/apply/execution.py`.
- [ ] 4.2 Create `core/apply/progress.py` with the fingerprint, the mirror `progresso.json` under a lock, the check of incomplete applications and the transaction strategies for `single` and for pieces.
- [ ] 4.3 Make the report record the application, the commit unit, the pieces and the attempts, and reopen its folder.
- [ ] 4.4 Make the applier commit by piece, refuse a target with an incomplete application and discard it with `discard_incomplete`.
- [ ] 4.5 Make the direct output refuse a target with an incomplete application and accept the discard.

## 5. Resume

- [ ] 5.1 Resume an application: check the fingerprint against the mirror and the target, restore the session state, the counters and the numbering, truncate `erros.txt` and fix a mirror one piece behind.
- [ ] 5.2 Recreate the application folder from the target when it is missing.

## 6. Command Line

- [ ] 6.1 Add `--commit`, `--resume` and `--discard-incomplete` to `Aplicar.py`, refusing the dry run with a commit unit other than `single` and with `--resume`.
- [ ] 6.2 Add `--commit` and `--discard-incomplete` to `Migracao.py`; `--commit` needs `--apply` and `--output file`.
- [ ] 6.3 Show the warning of the piece mode, the summary of a `partial` result with the resume command and the constraint warning, and exit with code 3.

## 7. Documentation

- [ ] 7.1 Document the commit units, the resume, the control tables and how to create them beforehand, and the limits in `docs/execucao.md`.
- [ ] 7.2 Document the piece plan, the progress contract and the session state in `docs/arquitetura.md`.
- [ ] 7.3 Mark items 12 and 13 of `docs/melhorias-futuras.md` with what was implemented and what remains.

## 8. Verification

- [ ] 8.1 Add tests for `read_range`, the piece plan and each fallback reason, and for the equivalence between reading by pieces and reading the whole artifact.
- [ ] 8.2 Add tests for the commit by piece, the `partial` result, the refusal of an incomplete application and the discard.
- [ ] 8.3 Add tests that interrupt the application at each command and between each commit and the mirror, resume it and compare the target, the counters and `erros.txt` with a clean application, with `stop` and `continue`.
- [ ] 8.4 Add tests for the resume refusals, the target ahead of the mirror and the missing folder.
- [ ] 8.5 Add tests for the PostgreSQL and MongoDB session contracts, and optional integration tests against a real PostgreSQL.
- [ ] 8.6 Add `AcmeEdu/provar_aplicacao.py`: apply with `single` and with `--commit task`, kill the application between the commands of a piece and its commit, check the refusals, resume and compare the target with the reference.
- [ ] 8.7 Run `python3 -m unittest discover -s tests` and `openspec validate registrar-checkpoints-da-aplicacao --strict`.
