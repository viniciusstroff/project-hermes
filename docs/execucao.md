# Execução

## Ambiente

### Dependências Python

```bash
pip install -r requirements.txt -r requirements/postgres.txt -r requirements/firebird.txt -r requirements/mongodb.txt
```

O `requirements.txt` tem só o core (`python-dotenv`). Os drivers ficam em `requirements/<adapter>.txt`: `psycopg2-binary` no `postgres.txt`, `firebirdsql` no `firebird.txt` e `pymongo` no `mongodb.txt`. Instale só os dos adapters que o cliente usa. O driver de cada banco só é importado quando uma conexão daquele adapter abre.

### Versões dos servidores

Cada adapter lê a versão do servidor ao conectar e confere a faixa que aceita. Fora dela, a execução para antes da geração, com o adapter, a versão encontrada e a mínima na mensagem. A versão de cada conexão vai para o `manifest.json`.

| Adapter | Origem | Destino |
|---|---|---|
| `postgres` | 9.6 ou mais novo | 12 ou mais novo |
| `firebird` | 2.5 ou mais novo | não se aplica |
| `mongodb` | 4.4 ou mais novo | 4.4 ou mais novo |

### MongoDB

O adapter `mongodb` lê `<PREFIXO>_URI`, obrigatória e fora do manifesto. O banco vem de `<PREFIXO>_NAME` ou da própria URI. Na origem, cada entidade é uma coleção e o `_id` só vem quando é pedido. Os artefatos do destino são `.jsonl`, uma operação por linha em Extended JSON relaxado, que guarda data, `Decimal128` e binário.

A aplicação no MongoDB roda numa transação, que só existe em replica set (ou atrás de um `mongos`). Num servidor solto, o aplicador recusa o apply e o dry run antes de executar qualquer comando. O MongoDB não tem savepoint, então a política `continue` é recusada e o dry run usa `stop`. Os inserts seguidos na mesma coleção vão em lotes de 1000 (`insert_many`). Um erro no lote aparece no relatório com o número e a linha do comando que falhou.

O servidor desfaz uma transação mais velha que o `transactionLifetimeLimitSeconds`, 60 segundos por padrão. O valor vai para o relatório da aplicação. Para uma carga grande, aumente o limite antes de aplicar, por exemplo com `db.adminCommand({setParameter: 1, transactionLifetimeLimitSeconds: 3600})`.

Um `pg_dump` mais novo que o destino grava parâmetros que o destino não conhece, como o `SET transaction_timeout` do 17. Na aplicação, a sessão PostgreSQL lê os parâmetros do servidor e pula esses comandos, contados como `unknown_setting` no relatório.

### Conectividade SSH

A V1 geralmente está em um servidor remoto. Abrir os tunnels necessários antes de rodar:

```bash
ssh -L 172.17.0.1:3050:10.0.2.XXX:3050 \
    -L 172.17.0.1:3396:10.0.2.XXX:5432 \
    usuario@servidor
```

- Porta `3050` → Firebird V1
- `3396` (ou a configurada no `.env`) → PostgreSQL V1

O Hermes só abre as conexões declaradas no `.env` do cliente. Um cliente sem origem Firebird não declara nenhum `SOURCE_<NOME>_ADAPTER=firebird`. O túnel da porta 3050 deixa de ser necessário. Pedir `context.source('fb')` sem essa origem declarada gera um erro com o nome pedido e a lista das origens que existem.

---

## Rodando a migração

### Via entry point unificado (recomendado)

```bash
# Migração completa
python3 Migracao.py Acme

# Modo debug: 100 registros por consulta, inclusive na cópia das entidades compatíveis
python3 Migracao.py Acme --debug 100

# Debug com quantidade diferente
python3 Migracao.py Acme --debug 500

# Gera e valida no destino, sem deixar alteração
python3 Migracao.py Acme --dry-run

# Gera e aplica no destino
python3 Migracao.py Acme --apply

# Gera e aplica confirmando cada trecho, para poder retomar depois de uma falha
python3 Migracao.py Acme --apply --commit task

# Grava os arquivos e valida no destino durante a geração
python3 Migracao.py Acme --output hybrid --dry-run

# Carrega no destino durante a geração, sem arquivos de comandos
python3 Migracao.py Acme --output direct --apply

# Gera as tarefas independentes em 4 processos
python3 Migracao.py Acme --workers 4 --worker-mode process

# Retoma uma geração que falhou, sem gerar de novo as tarefas concluídas
python3 Migracao.py Acme --resume 20261126-101500
```

Com `--apply` ou `--dry-run`, o `Migracao.py` aplica a execução que acabou de gerar no banco das chaves `TARGET_*` do `.env`, o mesmo que a geração consulta. A aplicação só começa se a geração terminou com status `success`. Ela funciona como o `Aplicar.py`, descrito em [Aplicando os SQLs no destino](#aplicando-os-sqls-no-destino). O `--on-error`, o `--commit` e o `--discard-incomplete` também valem aqui. A retomada de uma aplicação fica só no `Aplicar.py`, porque o `--resume` do `Migracao.py` é da geração.

Com `--output direct` ou `hybrid`, os comandos rodam no destino durante a geração e nada é aplicado depois. Ver [Executando no destino durante a geração](#executando-no-destino-durante-a-geração).

### Via Docker

```bash
# App + PostgreSQL local de destino
docker compose -f docker-compose.yml -f docker-compose.postgres.yml up -d

# Migração completa dentro do container
docker exec -it project-hermes python3 Migracao.py Acme

# Debug
docker exec -it project-hermes python3 Migracao.py Acme --debug 100

# Debug com dry run no target-db
docker exec -it project-hermes python3 Migracao.py Acme --debug 100 --dry-run
```

Por padrão, a imagem instala os drivers de todos os adapters e não traz o `pg_dump`. Quem usa a cópia nativa (`SOURCE_<NOME>_NATIVE_COPY=pg_dump`) constrói a imagem com o cliente de uma versão principal:

```bash
PG_CLIENT_VERSION=17 docker compose build
```

O `pg_dump` precisa ser da versão do servidor de origem ou mais novo. Um cliente novo exporta de servidores antigos: o 17 exporta de um 9.6. A conferência é feita ao conectar.

O contrato Docker do destino usa o hostname interno `target-db` na rede `hermes-net`.
Para alterar a porta exposta no host sem mudar o contrato interno, ajuste `TARGET_DB_PUBLISHED_PORT`.
Por exemplo, `TARGET_DB_PUBLISHED_PORT=5434` publica o PostgreSQL como `localhost:5434`,
mas o container da aplicação continua acessando `target-db:5432`.


## Gerando em paralelo

O script do cliente marca os métodos de carga com `@task` (ver [novo-cliente.md](novo-cliente.md#passo-5--respeitar-a-ordem-das-inserções)). Com `--workers` maior que 1, as tarefas da mesma sequência geram ao mesmo tempo:

| Opção | Padrão | Efeito |
|---|---|---|
| `--workers N` | 1 | quantas tarefas geram ao mesmo tempo; com 1, a geração roda em sequência como antes |
| `--worker-mode thread` | sim | threads no mesmo processo; funciona com todos os adapters |
| `--worker-mode process` | não | processos por `fork`; só em Linux e recusado com MongoDB |

Cada tarefa abre as próprias conexões com a origem e grava num segmento em `tarefas/`. O processo principal junta os segmentos ao arquivo da fase na ordem da sequência e da declaração, assim que as tarefas anteriores terminam. Cada segmento é apagado depois de entrar. O `03_load_transformed_data` sai igual ao da geração em sequência. Com `--output direct` ou `hybrid`, os comandos de cada segmento rodam no destino quando ele entra na fase. As entidades de `compatible_entities()` também viram tarefas (`copy:<entidade>`).

O terminal mostra uma linha por tarefa concluída, no lugar do rodapé de progresso. O `relatorio-geracao.json` lista as tarefas com worker, início, fim e duração. Cada fase mostra a duração ao lado da soma das tarefas: quando a soma passa da duração, as tarefas rodaram juntas.

### Quando ajuda

- Threads sobrepõem a espera da origem: valem quando a origem está longe, como pelo túnel SSH. O trabalho de Python (estratégias e renderização) não roda junto por causa do GIL.
- Processos usam vários núcleos: valem quando o tempo está em CPU.
- Na AcmeEdu, que gera em cerca de 1 s contra um banco local, nenhum dos dois ganhou tempo de forma clara. Meça com o `relatorio-geracao.json` numa carga real antes de escolher.

### Cuidados

- Cada worker abre uma conexão com cada origem que usa. Com `--workers 4`, a origem recebe até 4 conexões a mais.
- Uma tarefa que falha cancela as outras e a geração termina `failed` com o nome dela. Os segmentos que não entraram na fase ficam em `tarefas/`.
- No modo processo, cada worker é uma cópia do processo principal na memória.

## Retomando uma geração que falhou

Com o output `file`, a geração grava `checkpoint.json` na pasta da execução. Depois de cada tarefa (os métodos com `@task` e cada entidade de `compatible_entities()`), o arquivo da fase é descarregado no disco e o checkpoint registra onde a tarefa terminou e o sha256 do arquivo até ali.

Se a geração falhar, por exemplo porque a conexão com a origem caiu, ela continua na mesma pasta:

```bash
python3 Migracao.py Acme --resume 20261126-101500

# Gera de novo uma tarefa concluída e o que vem depois dela na fase
python3 Migracao.py Acme --resume 20261126-101500 --rerun students
```

A retomada roda os hooks de novo. As tarefas confirmadas não rodam: os comandos delas já estão no arquivo. O que fica fora de tarefas é gerado de novo e comparado byte a byte com o que está no arquivo. O que a tentativa anterior gravou depois da última tarefa confirmada é cortado. A geração segue dali. Os arquivos ficam iguais aos de uma geração limpa.

A retomada é recusada, sem mudar nada na pasta, quando:

- a execução já terminou com `success`, não tem `checkpoint.json` ou está em uso por outro processo;
- mudou algo que deixaria o resultado diferente de uma geração limpa: o código do core, as conexões e as versões dos servidores, o limite de debug, o output, os mapas de referência ou o catálogo do destino;
- a contagem de linhas da origem de uma tarefa concluída mudou. A conferência não pega atualização de linhas: a premissa continua sendo a origem parada durante a janela;
- o script gera, antes do ponto confirmado, algo diferente do que está no arquivo;
- o output é `direct` ou `hybrid`, porque a transação no destino já foi desfeita na falha.

Uma tarefa concluída cujo código mudou desde a primeira tentativa não roda de novo sozinha: o log avisa e sugere `--rerun <nome>`. Use `--debug` na retomada só se a primeira tentativa também usou, com o mesmo limite.

O checkpoint vale por tarefa. Uma tarefa interrompida recomeça do zero. Um cliente que não declara tarefas gera a fase de carga inteira de novo. Os hooks devem só emitir operações: um hook que grava em disco ou em outro sistema repete esse efeito na retomada.

Cada geração nova tem a própria pasta. Se outra já usou o mesmo segundo, a pasta ganha `-2`, `-3` e assim por diante.

O `AcmeEdu/provar_retomada.py` prova a retomada contra bases reais: interrompe uma geração com `SIGKILL`, retoma e compara os arquivos com uma geração limpa. Ver [AcmeEdu/README.md](../AcmeEdu/README.md#prova-da-retomada).

## Arquivos gerados

Após a execução, os artefatos ficam em `runs/<cliente>/<YYYYmmdd-HHMMSS>/`:

| Arquivo | Função |
|---|---|
| `manifest.json` | Metadados da execução: modo debug, output, conexões sem senha com a versão de cada servidor e a lista de artefatos com fase, caminho e formato |
| `logs/migration.log` | Log da geração feita pelo Python |
| `logs/migration.jsonl` | O mesmo log em JSON Lines, um evento por linha, com fase, unidade e nível |
| `relatorio-geracao.json` | Linhas lidas, inserts, duração e perdas de dado de cada unidade e de cada fase |
| `checkpoint.json` | Tarefas confirmadas de cada fase, impressão digital e tentativas, para a retomada |
| `comandos/00_setup.sql` | Arquivo inicial da execução |
| `comandos/01_prepare_target.sql` | Limpeza da V2 e desativação de triggers |
| `comandos/02_copy_compatible_entities.sql` | Cópia das entidades de `compatible_entities()`, linha a linha ou pelo `pg_dump` |
| `comandos/03_load_transformed_data.sql` | `INSERT`s principais |
| `comandos/04_finalize_target.sql` | `setval` e reativação de triggers |
| `aplicacoes/<YYYYmmdd-HHMMSS>-<modo>/` | Relatório de cada aplicação no destino, criado pelo `Aplicar.py` |

A extensão dos arquivos de `comandos/` vem do adapter de destino. Com destino PostgreSQL, ela é `.sql`.

### Relatório da geração

Cada `TableMigration`, `ExpandMigration`, `MultiTargetMigration` e entidade copiada linha a linha é uma unidade. O `relatorio-geracao.json` traz, para cada unidade, a origem, a fase, as linhas lidas, os inserts por entidade de destino, a duração e a situação (`done` ou `interrupted`). Por fase, traz a duração e os totais. Uma cópia com `pg_dump` aparece na fase `copy_compatible_entities` com as entidades, a duração e o tamanho do arquivo. No fim vem o tamanho de cada artefato de `comandos/`. Numa execução que falhou, o relatório traz também a mensagem do erro.

O relatório é gravado no sucesso e na falha, antes do `manifest.json`. Uma falha no meio de uma unidade deixa essa unidade como `interrupted`, com as linhas lidas até ali.

O relatório também conta as perdas de dado: valores da origem que uma estratégia trocou por `NULL` ou pelo `fallback`. Hoje contam três estratégias:

| Estratégia | Motivo | Quando conta |
|---|---|---|
| `Lookup` | `lookup_miss` | a chave não está no mapa |
| `DateConvert` | `invalid_date` | o texto não segue o formato, como `31/02/2001` |
| `EmailExtract` | `email_not_found` | o texto não tem e-mail |

Valor nulo ou vazio na origem não conta: a origem já não tinha o dado. Cada grupo de perda (entidade, coluna, estratégia e motivo) guarda o total e até 20 valores originais de exemplo, com até 100 caracteres cada. Esses exemplos são dados da origem, como datas de nascimento e trechos de texto livre. O relatório tem a mesma sensibilidade dos arquivos de `comandos/`.

O fim do `migration.log` resume a execução, com uma linha por unidade e um aviso por grupo de perda:

```text
[26/11/2026 16:08:50] ----- Resumo da geração -----
[26/11/2026 16:08:50] students (v1): 1500 linhas lidas, 4580 inserts, 0.26 s
[26/11/2026 16:08:50] enrollments (v1): 6000 linhas lidas, 6000 inserts, 0.43 s
[26/11/2026 16:08:50] [AVISO] people.birth_date: 50 datas inválidas (ex.: '31/02/2001')
```

O `migration.jsonl` tem uma linha JSON por evento, com `ts`, `run_id`, `level` (`info`, `warning` ou `error`), `phase`, `unit`, `event`, `message` e `data`. Cada linha do `migration.log` vira um evento `log`. As métricas acrescentam `phase_started`, `phase_finished`, `unit_started`, `unit_finished` e `data_loss`. Para ver só os erros de uma execução:

```bash
jq -c 'select(.level == "error")' runs/AcmeEdu/20261126-160849/logs/migration.jsonl
```

---

## Aplicando os SQLs no destino

O `Aplicar.py` aplica os artefatos de uma execução já gerada, na ordem das fases. Por padrão, tudo roda numa única transação: ou a carga inteira entra, ou nada entra. Para confirmar aos poucos e poder retomar, veja [Aplicando por trechos](#aplicando-por-trechos).

```bash
export TARGET_HOST=localhost TARGET_PORT=5432 TARGET_NAME=tenant TARGET_USER=tenant TARGET_PASS=tenant

# Valida: executa tudo e termina em ROLLBACK
python3 Aplicar.py runs/Acme/20261124-153000 --dry-run

# Aplica: termina em COMMIT se nenhum comando falhar
python3 Aplicar.py runs/Acme/20261124-153000
```

Dentro do container, o destino local é o `target-db` e as variáveis vão pelo `docker exec`:

```bash
docker exec -it -e TARGET_HOST=target-db -e TARGET_NAME=tenant -e TARGET_USER=tenant -e TARGET_PASS=tenant \
    project-hermes python3 Aplicar.py runs/Acme/20261124-153000 --dry-run
```

O adapter de destino e a lista de artefatos vêm do `manifest.json` da execução. A conexão vem das variáveis `TARGET_*`, com os mesmos nomes do `.env` do cliente. O adapter diz quais são obrigatórias: no PostgreSQL, `TARGET_HOST`, `TARGET_NAME` e `TARGET_USER`. Um `TARGET_ADAPTER` diferente do manifesto é recusado. As variáveis da libpq (`PGHOST` e as outras) não são lidas. Antes de conectar, o script mostra o destino e o modo.

O fluxo recomendado é rodar o dry run, ler os erros e só depois aplicar.

### Modos

| Modo | Fim da transação | Política de erro padrão |
|---|---|---|
| `apply` (padrão) | `COMMIT` se a aplicação chegar ao fim, `ROLLBACK` se falhar | `stop` |
| `dry-run` | sempre `ROLLBACK` | `continue` se o destino tem savepoint, senão `stop` |

O aplicador confere as capacidades do adapter antes de conectar e de novo na sessão aberta. Os dois modos precisam de transação. A política `continue` precisa de savepoint. Se o destino não tem a capacidade, a aplicação é recusada com o nome dela na mensagem. O PostgreSQL tem as duas.

### Políticas de erro

Com `--on-error stop`, o primeiro comando com erro desfaz tudo. O relatório aponta o arquivo, a posição do comando e a mensagem do banco.

Com `--on-error continue`, só os comandos que falharam são desfeitos. Cada erro vai para o relatório e a aplicação segue. No dry run isso mostra todos os erros de uma vez. No `apply`, a carga é confirmada sem as linhas que falharam, então use com cuidado.

O `continue` agrupa os comandos em lotes de 1000 com um savepoint por lote. Quando um comando falha, o lote volta ao savepoint e é reexecutado comando a comando.

### O que o adapter PostgreSQL não executa

As regras abaixo ficam na sessão do adapter PostgreSQL (`core/adapters/postgres_session.py`). Outro adapter tem as próprias.

- metacomandos do `psql`, como `\restrict` e `\unrestrict`, que o `pg_dump` grava;
- `BEGIN`, `COMMIT` e os outros comandos de controle de transação, que o `pg_dump` grava em volta de large objects;
- no dry run, os `SELECT ... setval(...)`, porque o `ROLLBACK` não desfaz uma sequence.

Cada comando pulado aparece contado no relatório. Um `COPY ... FROM stdin` em formato texto é aplicado com as linhas de dados que vêm depois dele, até `\.`; em formato binário ou CSV, ele encerra a aplicação com erro. Ver [Carga com COPY no PostgreSQL](#carga-com-copy-no-postgresql).

Depois de cada arquivo a sessão PostgreSQL executa `RESET ALL`. Assim o `search_path` vazio que o `pg_dump` configura não chega ao `03` nem ao `04`, como acontecia quando cada arquivo rodava numa sessão de `psql`.

### Relatório

Cada aplicação cria uma pasta dentro da execução. O `manifest.json` e os arquivos de `comandos/` não mudam.

```text
runs/Acme/20261124-153000/aplicacoes/
  20261124-160000-dry-run/
    relatorio.json
    erros.txt
  20261124-161500-apply/
    relatorio.json
    erros.txt
```

O `relatorio.json` traz o nome da aplicação (`<cliente>/<execução>/<pasta>`), modo, política de erro, unidade de commit, adapter e destino sem senha, início, fim, resultado (`committed`, `rolled_back`, `failed` ou `partial`) e o motivo da falha. Por arquivo, traz linhas executadas, comandos com erro, comandos pulados por motivo e duração. `executed` conta um por comando e um por linha de dados de um bloco `COPY`, então a mesma execução dá os mesmos números com `TARGET_LOAD=insert` e com `copy`. Numa aplicação por trechos, traz também os trechos (total, confirmados e o último), as tentativas e as notas, como o motivo de um artefato virar um trecho só.

O `erros.txt` tem um bloco por comando que falhou, com arquivo, número do comando, linha inicial, código do erro dado pelo adapter (o `SQLSTATE` no PostgreSQL), mensagem e o comando truncado em 500 caracteres. Ele é gravado à medida que os erros acontecem, então dá para acompanhar uma carga longa:

```text
== 03_load_transformed_data.sql, comando 2, linha 2, código 23505
duplicate key value violates unique constraint "b_pkey"
DETAIL:  Key (id)=(1) already exists.
-- comando:
INSERT INTO b VALUES (1, 'duplicado')
```

Durante a aplicação, o terminal mostra o início de cada arquivo, uma linha a cada 50 mil comandos e as contagens no fim de cada arquivo.

### Código de saída

| Código | Situação |
|---|---|
| 0 | terminou em `COMMIT` ou, no dry run, em `ROLLBACK` |
| 1 | a aplicação falhou sem deixar trecho no destino, a execução estava incompleta, o destino não tem a capacidade pedida, recusou a conexão ou tem uma aplicação incompleta, ou a retomada foi recusada antes de conectar |
| 2 | faltou uma variável `TARGET_*` obrigatória, o `TARGET_ADAPTER` difere do manifesto ou algum argumento é inválido |
| 3 | a aplicação por trechos falhou e deixou trechos confirmados no destino (`partial`) |
| 130 | interrompida com Ctrl+C; a transação em andamento foi desfeita |

Um dry run com erros termina com código 0. Confira a linha `Comandos com erro` no fim da saída ou o `erros.txt`.

### Cuidados

- Com `--commit single`, o destino fica bloqueado durante toda a aplicação, porque o `TRUNCATE` segura o lock até o fim da transação. Rode só em janela sem uso concorrente, como já acontece com a carga.
- O aplicador recusa execuções com status diferente de `success`, sem o adapter de destino no manifesto, com algum artefato listado ausente ou com formato diferente do adapter. No modo debug o `02_copy_compatible_entities.sql` também existe, com no máximo o limite de linhas por entidade.
- Num `apply` que falha, os `setval` que já rodaram continuam valendo, porque sequences não voltam no `ROLLBACK`. As tabelas voltam ao estado anterior e a próxima carga ajusta as sequences de novo.
- No dry run, o `nextval` dos defaults de coluna avança as sequences. A carga real corrige isso pelos `setval` do `04` e também pelos do `pg_dump` quando a cópia nativa está ligada.
- Um erro perto do fim descarta a carga inteira. Em cargas longas, rode o dry run antes, de preferência numa cópia do destino, ou aplique por trechos.

## Carga com COPY no PostgreSQL

Com `TARGET_LOAD=copy` no `.env` do cliente, a geração junta inserts seguidos na mesma tabela e nas mesmas colunas num bloco `COPY ... FROM stdin`, e a aplicação carrega o bloco pelo protocolo `COPY` do PostgreSQL, em vez de um comando por linha. O padrão é `TARGET_LOAD=insert`.

```text
COPY enrollments (id, student_id, class_id, enrolled_at) FROM stdin;
1	17	3	2024-02-05
2	18	3	\N
\.
```

- O bloco começa a partir de 3 linhas seguidas e tem no máximo 1000. Sequências mais curtas saem como `INSERT`.
- Ele fecha na troca de tabela ou de colunas, em qualquer operação que não seja um insert simples (comentário, limpeza, `Native`, insert com `SqlLiteral`) e no fim de cada tarefa e de cada fase. Por isso as gerações em sequência e em paralelo saem com os mesmos bytes, e a retomada da geração continua funcionando.
- Os campos vêm em formato texto, separados por tab, com `\N` para nulo e `\\`, `\n`, `\r` e `\t` escapados. O arquivo continua aplicável por `psql -f`.

O `COPY` lê cada valor pela função de entrada do tipo da coluna, e o `INSERT` usa cast de atribuição. Para texto, data, hora, uuid e nulo os dois dão o mesmo resultado. Para número, booleano e binário, nem sempre: `1.5` numa coluna `integer` é arredondado pelo `INSERT` e recusado pelo `COPY`; `1` numa coluna `boolean` é recusado pelo `INSERT` e aceito pelo `COPY`. Para garantir o mesmo destino nos dois modos, a geração com `copy` lê os tipos das colunas do destino e falha quando o valor seria lido de outro jeito, com a tabela, a coluna e o tipo na mensagem:

```text
students.status_id (Decimal): the COPY load would read a Decimal into a int4 column differently from the INSERT literal; convert the value in the migration or use TARGET_LOAD=insert
```

A saída é converter o valor na migração (um `Transform` que entregue `int`, por exemplo) ou voltar para `TARGET_LOAD=insert`.

Na aplicação, um erro numa linha do bloco aponta a linha do artefato quando o servidor informa a linha no `CONTEXT` (`COPY enrollments, line 3`). Sem essa informação, o erro aponta o comando `COPY`. Com `--on-error continue`, o bloco que falha é refeito linha a linha, cada uma com o seu savepoint, e só as linhas com erro ficam de fora.

Cuidados:

- `TARGET_LOAD=copy` só vale com `--output file`. O output direto e o híbrido recusam, porque executam cada comando antes de o `write()` voltar. O MongoDB também recusa, porque a sessão dele já agrupa os inserts em `insert_many`.
- O `COPY` não dispara regras (`CREATE RULE`) de `INSERT`. Triggers continuam disparando, ou ficam suspensas, como no `INSERT`.
- Trocar o `TARGET_LOAD` entre uma geração que falhou e a retomada é recusado: o modo de carga faz parte da impressão digital.
- O ganho depende de quantos inserts seguidos vão para a mesma tabela. Uma migração que grava em várias tabelas por linha da origem, como o `MultiTargetMigration` de alunos da AcmeEdu, forma blocos curtos.
- O `pg_dump` da cópia nativa continua com `--column-inserts`.

## Aplicando por trechos

Com `--commit phase` ou `--commit task`, a aplicação confirma o destino aos poucos. Uma falha desfaz só o trecho em andamento, e a aplicação continua depois do último trecho confirmado.

```bash
# Confirma cada trecho: um por tarefa da geração e um por intervalo entre tarefas
python3 Aplicar.py runs/Acme/20261124-153000 --commit task

# Confirma cada artefato
python3 Aplicar.py runs/Acme/20261124-153000 --commit phase

# Retoma do primeiro trecho que não foi confirmado
python3 Aplicar.py runs/Acme/20261124-153000 --resume 20261124-161500-apply
```

O dry run e o output direto continuam numa transação só e aceitam apenas `--commit single`.

### Trechos

Com `task`, os trechos vêm do `checkpoint.json` da geração. Cada tarefa vira um trecho, e cada intervalo fora das tarefas vira outro: a limpeza da fase `01`, os comentários entre tarefas, os ajustes de sequence da fase `04`. Uma fase sem tarefa é um trecho só.

Um artefato também vira um trecho só quando o checkpoint não serve para ele: a geração não terminou com `success`, o arquivo tem tamanho ou sha256 diferente do registrado, as marcas se sobrepõem ou uma fronteira cai no meio de uma linha. Os outros artefatos continuam por tarefa. O motivo aparece no console e nas `notes` do relatório.

Nos modos `phase` e `task`, o aplicador lê cada artefato uma vez antes de conectar, para calcular o sha256.

### Progresso no destino

Cada trecho grava o seu progresso no destino, na mesma transação dos comandos dele. Assim uma queda entre o `COMMIT` e qualquer gravação local nunca faz a retomada aplicar um trecho duas vezes nem pular um trecho. O destino também é o único lugar que avisa outra máquina de que há uma carga parcial.

No PostgreSQL, o progresso fica no schema `hermes`, criado na primeira aplicação por trechos:

- `hermes.aplicacao_trechos`: uma linha por trecho confirmado, com a aplicação, a impressão digital, o artefato, o número e a faixa de bytes do trecho, a tarefa, se é o último, o estado da sessão, os comandos e as linhas do trecho, os contadores do trecho e, para um trecho aplicado em paralelo, os erros dele. As linhas ficam depois do sucesso, para auditoria;
- `hermes.aplicacoes_descartadas`: as aplicações incompletas descartadas e quem as descartou.

O usuário da carga precisa poder criar o schema. Se não puder, um DBA cria antes e dá só leitura e inserção:

```sql
CREATE SCHEMA hermes;
CREATE TABLE hermes.aplicacao_trechos (
    aplicacao text NOT NULL, impressao jsonb NOT NULL, artefato text NOT NULL, trecho integer NOT NULL,
    tarefa text, inicio bigint NOT NULL, fim bigint NOT NULL, ultimo boolean NOT NULL,
    estado jsonb NOT NULL, posicao jsonb NOT NULL, contadores jsonb NOT NULL,
    erros jsonb NOT NULL DEFAULT '[]'::jsonb,
    confirmado_em timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (aplicacao, artefato, trecho)
);
CREATE TABLE hermes.aplicacoes_descartadas (
    aplicacao text PRIMARY KEY, descartada_por text NOT NULL,
    descartada_em timestamptz NOT NULL DEFAULT clock_timestamp()
);
GRANT USAGE ON SCHEMA hermes TO tenant;
GRANT SELECT, INSERT ON hermes.aplicacao_trechos, hermes.aplicacoes_descartadas TO tenant;
```

No MongoDB, o progresso fica nas coleções `hermes_aplicacao_trechos` e `hermes_aplicacoes_descartadas`, com índices únicos nas mesmas chaves.

A pasta da aplicação ganha um `progresso.json`, gravado depois de cada `COMMIT`, com os trechos confirmados e as tentativas. Ele é uma cópia para leitura: o destino manda, e o arquivo pode estar um trecho atrás.

### Falha e retomada

Uma falha depois de algum trecho confirmado termina com resultado `partial` e código de saída 3. O resumo mostra quantos trechos foram confirmados, o último deles e o comando de retomada:

```text
Resultado: partial. ROLLBACK do trecho em andamento; os trechos confirmados continuam no destino.
Motivo: 03_load_transformed_data.sql, comando 6001, linha 6012: ...
Trechos confirmados: 6 de 12; o último foi 03_load_transformed_data.sql, trecho 2 (courses).
[AVISO] As restrições do destino podem estar suspensas: a preparação foi confirmada e a finalização não terminou.
Para retomar: python3 Aplicar.py runs/Acme/20261124-153000 --resume 20261124-161500-apply
```

Corrija a causa e rode o comando de retomada. Antes de conectar, a retomada confere se os artefatos e o plano de trechos são os mesmos da primeira tentativa. Depois de conectar, confere os trechos da aplicação no destino, restaura o estado da sessão do último trecho confirmado (o `search_path` vazio do `pg_dump`, por exemplo) e segue do trecho seguinte. Os contadores, a numeração dos comandos e o `erros.txt` voltam ao ponto do último trecho confirmado, então o relatório final fica igual ao de uma aplicação sem falha, com as tentativas listadas.

A retomada é recusada quando:

- a aplicação já terminou ou foi descartada;
- um artefato mudou desde a primeira tentativa; a mensagem nomeia o artefato;
- `--commit` ou `--on-error` vêm diferentes dos da primeira tentativa (os dois são opcionais na retomada);
- o destino não tem trecho da aplicação, ou não tem um trecho que o `progresso.json` registra; nesse caso o destino não é o mesmo ou foi restaurado;
- outra retomada da mesma pasta está rodando.

Sem trecho confirmado, a falha não deixou nada da aplicação no destino: aplique de novo, sem `--resume`.

Se a pasta da aplicação sumiu, a retomada a cria de novo a partir do destino. Os erros das tentativas anteriores não voltam ao `erros.txt`, e o relatório registra isso.

### Aplicação incompleta no destino

Toda aplicação nova, por trechos ou não, no dry run e no output direto, lê o progresso do destino antes do primeiro comando. Se houver uma aplicação por trechos que não terminou, ela é recusada, e a mensagem mostra o comando de retomada. Para começar outra aplicação mesmo assim, use `--discard-incomplete`: a aplicação incompleta fica registrada como descartada, na transação da aplicação nova. Num dry run ou numa aplicação `single` que falha, o descarte volta junto com o resto.

### Cuidados

- O `TRUNCATE` da fase `01` fica definitivo no primeiro `COMMIT`. Depois de uma falha, o destino fica sem os dados antigos, com a carga pela metade e com as restrições suspensas até a fase `04` terminar. Quem ler o destino durante a aplicação também vê a carga pela metade. Rode em janela sem uso.
- O destino recebe uma aplicação por vez. Duas aplicações novas ao mesmo tempo, de máquinas diferentes, passam as duas pela checagem antes de confirmar qualquer trecho.
- Se a máquina ou a rede cair, o servidor pode segurar a transação do trecho até perceber a conexão morta, e a retomada espera o lock. No PostgreSQL, encerre a sessão antiga com `pg_terminate_backend` antes de retomar.
- O estado restaurado na retomada cobre as configurações de sessão. Um `Native` do cliente que use `SET ROLE`, tabela temporária ou prepared statement no meio de uma fase não é restaurado.
- Com `--on-error continue`, o `COMMIT` de cada trecho zera as subtransações da política. O limite passa a ser a maior tarefa, não a carga inteira.
- No MongoDB, cada trecho precisa caber no `transactionLifetimeLimitSeconds` do servidor.

### Aplicando em paralelo

Com `--commit task`, o `--workers N` do `Aplicar.py` (ou o `--apply-workers N` do `Migracao.py`) aplica ao mesmo tempo, em até `N` conexões, os trechos de tarefa que podem rodar juntos:

```bash
python3 Aplicar.py runs/Acme/20261124-153000 --commit task --workers 4
python3 Migracao.py Acme --apply --commit task --apply-workers 4
```

Dois trechos rodam juntos quando são tarefas seguidas da mesma fase e da mesma sequência, nenhuma delas emitiu `Native` ou escreveu um arquivo direto (a cópia nativa) e elas gravam tabelas diferentes. Uma tarefa que grava uma tabela de outra anterior espera a anterior confirmar. Na AcmeEdu, `teachers` espera `students`, porque as duas gravam `people` e `phones`, e as outras quatro tarefas da carga rodam junto. Todo o resto (a limpeza da fase `01`, os intervalos entre tarefas, a fase `04`) roda na conexão principal, entre um grupo e outro.

Com essa regra, os inserts de cada tabela chegam ao destino na ordem do arquivo, e o resultado é o mesmo da aplicação com um worker: ids seriais, ordem das linhas, linha que fica numa chave duplicada com `--on-error continue`, contadores, numeração de comandos e `erros.txt`. Os resultados dos trechos paralelos entram no relatório e no `erros.txt` na ordem do arquivo, assim que os trechos anteriores terminam.

A geração registra no `checkpoint.json` o que cada tarefa grava. Os trechos de uma execução gerada antes disso rodam um de cada vez, com aviso no console e nas `notes` do relatório.

Um comando que encerra um trecho paralelo aparece com a posição no trecho:

```text
Motivo: 03_load_transformed_data.sql, trecho 4 (students), comando 12 do trecho, linha 4510: ...
```

A falha de um trecho desfaz só a transação dele. A aplicação para de distribuir trechos, espera os que estão rodando confirmarem e termina como `partial`. A retomada aceita que, no grupo em que a aplicação parou, só alguns trechos estejam confirmados: ela roda os que faltam e junta os confirmados sem rodar de novo. O `--workers` pode mudar entre uma tentativa e a retomada.

Cuidados:

- Cada worker abre uma conexão com o destino: a carga usa até `N + 1` conexões.
- Os workers são threads. O separador de comandos é Python e disputa o processador entre elas; o ganho vem das esperas do banco que se sobrepõem. Com `TARGET_LOAD=copy`, o separador não lê os dados dos blocos.
- Com `--on-error continue`, os erros de um trecho paralelo ficam no registro dele em `hermes.aplicacao_trechos`, até entrarem no `erros.txt`. Uma tarefa com muitas linhas recusadas grava um registro grande.
- Na AcmeEdu, a fase `03` com `--commit task` levou 4,8 s com um worker e 3,2 s com quatro, e 2,4 s com quatro e `TARGET_LOAD=copy`. A tarefa mais longa (`enrollments`, 6.000 linhas) e a espera de `teachers` por `students` limitam o ganho.

---

## Executando no destino durante a geração

O `--output` escolhe para onde vão os comandos:

| `--output` | Arquivos em `comandos/` | Comandos no destino |
|---|---|---|
| `file` (padrão) | sim | depois da geração, só com `--apply` ou `--dry-run` |
| `direct` | não | durante a geração |
| `hybrid` | sim | durante a geração |

`--apply` e `--dry-run` dizem como a transação termina no destino, em qualquer output. Com `file`, elas aplicam os arquivos depois da geração, como o `Aplicar.py`. Com `direct` ou `hybrid`, elas são obrigatórias: não existe padrão que escreva no destino sem ninguém pedir. O `--on-error` vale nos três, com os mesmos padrões do aplicador. A escolha não vai para o `.env`, para que uma execução nunca escreva no destino sem estar na linha de comando.

```bash
# Valida contra o destino e grava os arquivos para auditoria
python3 Migracao.py AcmeEdu --output hybrid --dry-run

# Mesma validação, parando no primeiro erro
python3 Migracao.py AcmeEdu --output hybrid --dry-run --on-error stop

# Carga, sem os arquivos de comandos
python3 Migracao.py AcmeEdu --output direct --apply
```

Cada operação vai para o destino antes de a geração seguir, pela mesma sessão do adapter que o `Aplicar.py` usa, com as mesmas regras de comandos pulados. Numa transação só: no `apply` ela termina em `COMMIT`, no `dry-run` em `ROLLBACK`. Numa falha ou interrupção, nada fica no destino. Com `stop`, o primeiro comando com erro derruba a geração na hora, com a fase, o número do comando e a linha que ele teria no arquivo. O relatório vai para `aplicacoes/<timestamp>-<modo>/`, como no aplicador, com `"source": "generation"` no `relatorio.json`. O manifesto descreve o output com o modo, a política e a pasta do relatório.

A sessão de escrita usa uma conexão própria, aberta só quando a fase `prepare_target` começa, depois de os mapas de referência carregarem. No PostgreSQL, ela desliga o `idle_in_transaction_session_timeout` da sessão, porque passa a geração inteira esperando o Python entre um comando e outro.

### Quando usar

- `hybrid --dry-run` mostra os erros contra o destino numa execução só e ainda deixa os arquivos para auditar ou aplicar depois.
- `direct --apply` evita gravar o `03_load_transformed_data` em disco, que num cliente grande ocupa gigabytes. Sem arquivos, não dá para auditar nem reaplicar a carga depois. Para isso, use `hybrid`.
- O tempo não cai. Na AcmeEdu, num PostgreSQL local, `direct --apply` levou 5,2 s e gerar e aplicar em sequência levou 3,7 s. O ganho é a falha antecipada e o disco, não a velocidade.

### Cuidados

- O destino fica bloqueado pelo `TRUNCATE` desde a fase `prepare_target` até o fim da geração, não só durante a aplicação. A janela sem uso concorrente passa a incluir o tempo de geração.
- Uma conexão ociosa derrubada pela rede (túnel SSH, proxy, firewall) desfaz a carga inteira no fim. Ainda não foi medido se o túnel usado para chegar ao destino faz isso numa geração longa. Até lá, prefira rodar de dentro da rede do destino.
- No MongoDB, o servidor desfaz uma transação mais velha que o `transactionLifetimeLimitSeconds`, 60 segundos por padrão. Com o output direto, esse tempo cobre a geração inteira. O limite aparece no console quando a sessão abre e no relatório. Aumente o parâmetro antes de uma carga.
- O script do cliente não deve ler o destino pelo driver (`context.target.connection`) no meio da geração: a leitura espera o lock da conexão de escrita. O `read()` do adapter já recusa leituras depois que os mapas carregam.
- `--debug` com `--output direct --apply` grava uma carga parcial no destino, como `--debug --apply` sobre arquivos.
- Um `Native` sem `;` no fim roda sozinho no output direto. No arquivo, ele se junta ao comando seguinte. Termine os comandos de um `Native` com `;`.

---

## Resetar o banco V2 local antes de reexecutar

Útil para simular o ambiente de produção a partir de um dump de homologação. Com o `Aplicar.py`, uma carga que falha não deixa dados no destino. O reset só é preciso para refazer uma carga confirmada.

```bash
dropdb -h localhost -p 4003 -U tenant-demo tenant-demo
createdb -h localhost -p 4003 -U tenant-demo tenant-demo
pg_restore -h localhost -p 4003 -U tenant-demo -W -F t -d tenant-demo --no-owner --no-privileges ../acme_database.tar
```


## Debug com breakpoint (VS Code + Docker)

```bash
docker exec -it project-hermes python3 -m debugpy --listen 0.0.0.0:5678 --wait-for-client Migracao.py Acme
```

Em seguida pressione `F5` no VS Code (configuração `launch.json` já existente no projeto).

---

## Transferindo arquivos para o servidor

```bash
# Enviando as queries geradas (compactadas)
scp "$RUN_DIR"/Acme.zip seu_usuario@servidor:

# Obtendo os logs de volta
scp seu_usuario@servidor-demo:/tmp/Acme_logs.zip .
```

Para rodar o `Aplicar.py` no servidor, ele precisa de Python 3 com o driver do destino (`requirements/<adapter>.txt`) e de uma cópia do `Aplicar.py` e da pasta `core/`. A pasta da execução pode vir de outra máquina, porque o aplicador resolve os arquivos a partir dela e não pelos caminhos do manifesto. Se o servidor não tiver Python, rode o `Aplicar.py` de uma máquina com acesso ao destino.
