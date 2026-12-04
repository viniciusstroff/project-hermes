## 1. Generation

- [ ] 1.1 Record in each task mark what the task writes: the entities of its inserts and whether it emitted `Native` or wrote a file directly, with one worker and with several, keeping it in reused segments.

## 2. Plan

- [ ] 2.1 Count the line breaks up to each piece boundary in the pass that computes the sha256 of an artifact, and give each piece its first line.
- [ ] 2.2 Group consecutive task pieces of the same artifact and sequence with known writes and no native write, with the earlier pieces each one conflicts with.

## 3. Records

- [ ] 3.1 Make progress records hold the counters, commands and lines of their piece and the errors of a parallel piece; add the column `erros` to the PostgreSQL control table, also to an existing one.
- [ ] 3.2 Make the resume add the counters of the committed pieces and take the command numbering from their command counts.

## 4. Parallel Application

- [ ] 4.1 Add a piece collector that counts and keeps the errors of a piece run by a worker, and a piece label in the location of a failing command.
- [ ] 4.2 Run the groups in worker threads, each with its own session, restoring the state of the group start and committing each piece with its record.
- [ ] 4.3 Merge the results of parallel pieces in file order into the report and `erros.txt`; stop dispatching on a failure, wait for the running pieces and end as partial; cancel running queries on an interruption.
- [ ] 4.4 Resume an application whose first incomplete group has a subset of committed pieces.

## 5. Command Line

- [ ] 5.1 Add `--workers` to `Aplicar.py` and `--apply-workers` to `Migracao.py`, refusing more than one worker without `--commit task` and with the dry run.

## 6. Documentation

- [ ] 6.1 Document the workers, the groups, the conflict rule and the record format in `docs/execucao.md` and `docs/arquitetura.md`, and update `docs/melhorias-futuras.md`.

## 7. Verification

- [ ] 7.1 Add tests for the writes recorded by the generation, the line counts and the groups.
- [ ] 7.2 Add tests comparing applications with 1 and 4 workers: target, counters, `erros.txt`, with `stop` and `continue`, and the order of tasks sharing a table.
- [ ] 7.3 Add tests for failures and interruptions in a group and their resumes.
- [ ] 7.4 Run AcmeEdu with 1 and 4 workers, compare the targets, kill an application in the middle of a group and resume.
- [ ] 7.5 Run `python3 -m unittest discover -s tests` and `openspec validate aplicar-trechos-em-paralelo --strict`.
