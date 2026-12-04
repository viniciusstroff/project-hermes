## Why

A fase de carga grava um `INSERT` por linha, e a aplicação executa um comando de cada vez. Na AcmeEdu, o separador de comandos leva 0,45 s dos 2,8 s da fase `03` no `Aplicar.py`. O resto vai em `execute`, política de erro e relatório, comando a comando. O item 11 de `docs/melhorias-futuras.md` pede que a carga em massa do banco seja tentada antes de pensar num executor em outra linguagem. No PostgreSQL, essa carga é o `COPY`.

## What Changes

- Nova chave `TARGET_LOAD=insert|copy` no `.env` do cliente, com `insert` como padrão. Ela vale para o adapter PostgreSQL. O MongoDB recusa `copy`, porque a sessão dele já agrupa os inserts em `insert_many`.
- Com `copy`, inserts seguidos na mesma entidade e nas mesmas colunas viram um bloco `COPY ... FROM stdin`, em formato texto, dentro do mesmo `.sql`. Sequências curtas continuam como `INSERT`. O bloco fecha na fronteira de tarefa, de fase e de qualquer operação que não seja um `Insert` simples.
- O agrupamento fica num renderizador com estado, um por output. O erro de valor continua subindo no `write()` da operação culpada.
- O `COPY` lê cada valor pela função de entrada do tipo da coluna, e o `INSERT` usa cast de atribuição. Quando os dois leriam o mesmo valor de jeitos diferentes, por exemplo `1.5` numa coluna `integer`, a geração falha com a tabela, a coluna e o tipo na mensagem. Para isso o adapter lê os tipos das colunas do destino no `close_reads()`.
- A sessão PostgreSQL passa a aplicar blocos `COPY ... FROM stdin` em formato texto. Um erro aponta a linha do artefato. Com `continue`, o bloco que falha é refeito linha a linha. O relatório conta linhas em `executed`.
- O output direto e o híbrido recusam `copy`.
- O `FileOutput.describe()` grava `load`, que entra na impressão digital da geração: uma retomada com outro `TARGET_LOAD` é recusada.

## Capabilities

### New Capabilities

Nenhuma.

### Modified Capabilities

- `database-adapters`: `TARGET_LOAD`, os modos de carga declarados pelo adapter e a recusa no MongoDB.
- `configurable-migration-output`: blocos `COPY` no file output, `load` no manifesto e recusa no output direto e no híbrido.
- `sql-artifact-application`: o separador e a sessão aplicam blocos `COPY` em formato texto, e o relatório conta linhas.
- `generation-checkpoints`: a impressão digital inclui o modo de carga.
- `parallel-generation`: o bloco fecha na fronteira de tarefa, para os segmentos saírem iguais à geração em sequência.
- `direct-database-output`: recusa `TARGET_LOAD=copy`.

## Impact

- Novo módulo `core/adapters/postgres_copy.py` (renderizador com estado).
- Código afetado: `core/adapters/{target_adapter,postgres,postgres_splitter,postgres_session,mongodb}.py`, `core/dialects/postgres.py`, `core/outputs/{file,direct}.py`, `core/checkpoint.py`, `core/parallel.py`, `core/context.py`, `core/application.py` e `core/apply/execution.py`.
- O `pg_dump` continua com `--column-inserts`: um `COPY` dele traz a tabela inteira para a memória do separador. Fica para uma change com leitura em streaming.
- Clientes que usam `MultiTargetMigration` intercalam tabelas linha a linha e formam blocos curtos. Na AcmeEdu, 4.645 das 4.655 sequências de `INSERT` da fase `03` têm uma linha só.
