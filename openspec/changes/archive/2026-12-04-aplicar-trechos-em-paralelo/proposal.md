## Why

A `registrar-checkpoints-da-aplicacao` deixou a aplicação confirmando por trecho, com o progresso de cada trecho gravado no destino e uma chave por trecho que aceita inserções de várias sessões. Ela foi desenhada como pré-requisito da aplicação paralela. A aplicação continua usando uma conexão só, enquanto a geração já roda as tarefas de uma mesma sequência ao mesmo tempo. Numa carga grande, o destino fica esperando o Python entre um comando e outro de uma única sessão.

## What Changes

- Nova opção `--workers N` no `Aplicar.py` e `--apply-workers N` no `Migracao.py`, que exigem `--commit task`. Com mais de um worker, os trechos de tarefa que podem rodar juntos vão para sessões próprias, em threads, cada um com o seu COMMIT e o seu registro de progresso.
- A geração passa a registrar, em cada marca do `checkpoint.json`, as tabelas que a tarefa grava e se ela emitiu `Native` ou escreveu um arquivo direto (cópia nativa).
- Dois trechos de tarefa rodam juntos só quando são da mesma sequência, gravam tabelas disjuntas e não têm `Native` nem cópia nativa. Uma tarefa que grava uma tabela de outra anterior espera a anterior terminar. Assim os ids seriais, a ordem das linhas e o resultado de uma chave duplicada com `--on-error continue` saem iguais aos da aplicação em sequência.
- O `erros.txt`, os contadores e a numeração de comandos saem iguais aos da aplicação em sequência: os erros de um trecho paralelo vão no registro de progresso dele e entram no `erros.txt` na ordem do arquivo.
- **BREAKING** no formato do progresso: os contadores de cada registro passam a ser do trecho, não acumulados no artefato, e o registro ganha o número de comandos, de linhas e os erros do trecho. A tabela `hermes.aplicacao_trechos` ganha a coluna `erros`.
- A retomada aceita, dentro de um grupo paralelo, qualquer subconjunto de trechos confirmados.

## Capabilities

### New Capabilities

Nenhuma.

### Modified Capabilities

- `application-checkpoints`: workers, grupos de trechos paralelos, conflito por tabela, erros e contadores do trecho no registro e retomada de um grupo pela metade.
- `generation-checkpoints`: as marcas registram o que a tarefa grava.
- `sql-artifact-application`: o relatório de uma aplicação paralela é igual ao da aplicação em sequência.

## Impact

- Código afetado: `core/parallel.py`, `core/context.py`, `core/checkpoint.py` (registro do que a tarefa grava), `core/apply/{pieces,progress,applier,report,execution,cli}.py`, `core/application.py`, `core/adapters/{postgres_session,mongodb}.py`, `Aplicar.py` e `Migracao.py`.
- Execuções geradas antes desta change não têm o registro do que cada tarefa grava: os trechos delas rodam em sequência, com aviso.
- Cada worker abre uma conexão com o destino.
- Só threads nesta change. O separador de comandos é Python e disputa o GIL; o ganho vem das esperas do banco que se sobrepõem.
