## Why

A aplicação dos artefatos roda numa transação única: tudo ou nada. Numa carga grande, uma queda nos últimos minutos desfaz horas de escrita no destino, e a transação longa segura locks e acumula subtransações com a política `continue` durante a carga inteira.

A `registrar-checkpoints-da-geracao` deixou registrado, no `checkpoint.json`, onde cada tarefa começa e termina no arquivo da fase. Com isso, a aplicação pode confirmar por trecho e retomar do último trecho confirmado. É também o pré-requisito da aplicação paralela, que os non-goals das changes de paralelismo e de checkpoint da geração deixaram para depois.

## What Changes

- Nova opção `--commit single|phase|task` no `Aplicar.py` e no `Migracao.py --apply`. `single` é o padrão e mantém a transação única. `phase` confirma por artefato. `task` confirma por trecho: um por tarefa do `checkpoint.json` e um por intervalo entre tarefas. Onde o checkpoint da geração não serve, o artefato vira um trecho só.
- O progresso de cada trecho é gravado no destino, na mesma transação dos comandos do trecho, na tabela `hermes.aplicacao_trechos` (coleção no MongoDB). Um espelho legível fica em `aplicacoes/<pasta>/progresso.json`.
- Nova opção `--resume <pasta>` no `Aplicar.py`. Ela reabre a pasta da aplicação, confere a impressão digital e o progresso no destino e segue do primeiro trecho não confirmado, com o estado da sessão restaurado.
- Uma aplicação nova é recusada num destino com aplicação incompleta. A mensagem mostra o `--resume`. A opção `--discard-incomplete` registra a incompleta como descartada e segue.
- O relatório ganha o resultado `partial`, quando há trecho confirmado e a aplicação falhou, com código de saída 3. Ganha também a unidade de commit, os trechos e as tentativas.
- `begin()` da sessão passa a poder ser chamado de novo depois de `commit()`.
- **BREAKING** no contrato da sessão de destino: novos métodos de progresso e de estado, e a capacidade `progress`.
- Corrige o valor que o splitter do PostgreSQL usa para `RESET standard_conforming_strings` numa leitura que começa no meio de um artefato: ele passa a ser o valor do servidor, não o do início da chamada.

## Capabilities

### New Capabilities

- `application-checkpoints`: unidade de commit, plano de trechos, progresso no destino, retomada, recusa de aplicação nova sobre uma incompleta e resultado `partial`.

### Modified Capabilities

- `sql-artifact-application`: a transação única passa a ser o modo padrão, não o único; o relatório ganha `partial`; a checagem de capacidades cobre a unidade de commit.
- `database-adapters`: a capacidade `progress`, `begin()` repetível, os métodos de progresso e de estado da sessão e o valor de `RESET` no splitter.

## Impact

- Novos módulos `core/apply/pieces.py` (plano de trechos) e `core/apply/progress.py` (progresso, impressão digital e retomada).
- Código afetado: `core/application.py`, `core/apply/{applier,execution,report,run,cli}.py`, `core/checkpoint.py`, `core/adapters/{postgres,postgres_session,postgres_splitter,mongodb}.py`, `core/outputs/direct.py`, `Aplicar.py` e `Migracao.py`.
- O destino ganha o schema `hermes` com duas tabelas. O usuário da carga precisa poder criá-lo, ou um DBA cria antes e dá só INSERT e SELECT.
- No modo por trecho, uma falha deixa o destino parcialmente carregado: sem os dados antigos, que o `TRUNCATE` da fase 01 apagou, e com as restrições suspensas até a fase 04. É a troca pedida por quem escolhe o modo.
- O dry-run e o output direto continuam em transação única.
