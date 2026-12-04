## Context

Depois da `registrar-checkpoints-da-geracao`:

- Toda geração com `--output file` grava `checkpoint.json` na raiz da execução. Por fase, ele guarda as marcas das tarefas, com início e fim em bytes no arquivo da fase, e, quando a fase fecha, o tamanho e o sha256 do arquivo inteiro. No sucesso, o status fica `success`.
- O sha256 de cada marca é acumulado desde o byte 0 da fase, não o sha256 do trecho.
- As marcas só cobrem tarefas. O que `run_initial()`, os comentários soltos e `reset_sequences()` emitem fica entre marcas ou em fases sem marca: as fases 01 e 04 da AcmeEdu não têm tarefa.

O `ArtifactApplier` lê cada artefato inteiro com `session.commands()` e roda tudo numa transação. O `DirectDatabaseOutput` já chama `commands()` em pedaços, com `first_line`, para continuar a numeração.

## Goals / Non-Goals

**Goals:**

- Confirmar a aplicação por artefato ou por trecho, quando pedido.
- Retomar uma aplicação que falhou do primeiro trecho não confirmado, com o destino e o relatório iguais aos de uma aplicação limpa.
- Nunca reaplicar nem pular um trecho, mesmo com uma queda entre o COMMIT e qualquer gravação local.
- Impedir que uma aplicação nova passe por cima de uma carga parcial sem ninguém perceber.
- Deixar a unidade de commit pronta para a aplicação paralela.

**Non-Goals:**

- Não aplicar em paralelo. Fica para a próxima change.
- Não mudar o dry-run nem o output direto, que continuam em transação única.
- Não retomar no meio de um trecho. Um trecho interrompido roda de novo inteiro.
- Não aceitar artefatos que mudaram entre as tentativas, nem mesmo depois do ponto confirmado.

## Decisions

1. Opção `--commit single|phase|task`, padrão `single`.

   `single` é o comportamento de hoje. `phase` confirma ao fim de cada artefato. `task` confirma ao fim de cada trecho do plano (decisão 2). Os valores seguem o inglês do resto da CLI (`stop|continue`, `file|direct|hybrid`). O dry-run só aceita `single`, porque termina em ROLLBACK. O `Migracao.py` aceita `--commit` só com `--apply` e `--output file`.

   Alternativas rejeitadas: uma flag booleana `--checkpoint`, que não deixa escolher `phase`; commit por trecho como padrão, que troca a garantia de destino intacto sem ninguém pedir.

2. Trecho é uma faixa de bytes `[início, fim)` de um artefato.

   Com `task`, cada marca do `checkpoint.json` vira um trecho (`task`) e cada intervalo não vazio fora de marcas vira outro (`between`). Com `phase`, ou num artefato onde o checkpoint não serve, o artefato inteiro é um trecho (`artifact`). Todo artefato tem ao menos um trecho, mesmo vazio.

   Cada trecho é lido isolado: o arquivo é aberto em binário, posicionado no início e lido em UTF-8 sem tradução de quebra de linha até o fim da faixa. A sessão recebe as linhas do trecho com `first_line`, como o output direto já faz. Detectar a fronteira dentro de um iterador sobre o arquivo inteiro não serve: o `split_sql` consome a linha inteira onde um comando termina e entrega de uma vez os comandos fechados nela, e a sessão já teria o efeito do primeiro comando do trecho seguinte quando o progresso fosse gravado.

   Alternativas rejeitadas: colar o intervalo fora de tarefas na tarefa seguinte, porque na aplicação paralela um `TRUNCATE` entre sequências precisa terminar antes de todas as tarefas do grupo; um trecho por tarefa sem os intervalos, que deixaria bytes sem dono.

3. Quando o checkpoint da geração serve, por artefato.

   Nos modos `phase` e `task`, o aplicador calcula o tamanho e o sha256 de cada artefato antes de conectar. No modo `task`, o checkpoint serve para um artefato quando o status é `success`, a fase tem `closed` com tamanho e sha256 iguais aos do arquivo, as marcas estão em ordem e sem sobreposição dentro do arquivo, e cada fronteira cai no início do arquivo, no fim ou logo depois de uma quebra de linha completa. Um artefato que falha em qualquer ponto vira um trecho só, e o motivo vai para o console e para o relatório. Os outros artefatos continuam por tarefa.

   O modo `single` não calcula sha256 e não paga a leitura a mais.

4. O progresso vai para o destino, na mesma transação do trecho.

   O registro "trecho k confirmado" precisa entrar no mesmo COMMIT dos comandos do trecho k. Gravado em outro lugar, sobra uma janela entre os dois commits: os comandos confirmados e o progresso perdido fazem a retomada aplicar o trecho de novo, o que duplica linhas em silêncio numa tabela sem chave (as triggers estão suspensas) e falha com chave duplicada numa tabela com chave; o progresso gravado antes de um COMMIT que falha faz a retomada pular o trecho. Só o destino também avisa quem roda a partir de outra pasta ou de outra máquina que há uma carga parcial.

   No PostgreSQL:

   ```sql
   CREATE SCHEMA IF NOT EXISTS hermes;
   CREATE TABLE IF NOT EXISTS hermes.aplicacao_trechos (
       aplicacao text NOT NULL,
       impressao jsonb NOT NULL,
       artefato text NOT NULL,
       trecho integer NOT NULL,
       tarefa text,
       inicio bigint NOT NULL,
       fim bigint NOT NULL,
       ultimo boolean NOT NULL,
       estado jsonb NOT NULL,
       posicao jsonb NOT NULL,
       contadores jsonb NOT NULL,
       confirmado_em timestamptz NOT NULL DEFAULT clock_timestamp(),
       PRIMARY KEY (aplicacao, artefato, trecho)
   );
   CREATE TABLE IF NOT EXISTS hermes.aplicacoes_descartadas (
       aplicacao text PRIMARY KEY,
       descartada_por text NOT NULL,
       descartada_em timestamptz NOT NULL DEFAULT clock_timestamp()
   );
   ```

   - `aplicacao` é `<cliente>/<execução>/<pasta em aplicacoes/>`.
   - `impressao` é a impressão digital completa (decisão 8), para que a retomada funcione mesmo sem a pasta local.
   - `posicao` guarda o próximo comando, a próxima linha e o tamanho do `erros.txt` ao fim do trecho. `contadores` guarda os contadores acumulados do artefato até ali.
   - Uma linha por trecho, só INSERT. A chave também barra duas retomadas da mesma aplicação ao mesmo tempo: o INSERT da segunda espera o COMMIT da primeira e falha.
   - As linhas ficam depois do sucesso, para auditoria.
   - A sessão consulta `to_regclass` e só cria o que falta, com um COMMIT próprio antes do primeiro trecho. Um DBA pode criar o schema antes e dar ao usuário da carga só INSERT e SELECT.
   - As tabelas são sempre qualificadas pelo schema, porque o `pg_dump` deixa o `search_path` vazio.
   - O `_catalog_tables()` do adapter ignora o schema `hermes`, para que um `suspend_constraints()` sem lista não inclua as tabelas de controle.

   No MongoDB, as coleções `hermes_aplicacao_trechos` e `hermes_aplicacoes_descartadas`, com índice único nas mesmas chaves.

   O espelho `aplicacoes/<pasta>/progresso.json` é gravado depois de cada COMMIT (arquivo temporário, `fsync` e `os.replace`), sob `flock` na pasta da aplicação. O destino manda: o espelho pode estar um trecho atrás.

   Alternativas rejeitadas: só o arquivo local, pela janela descrita acima; gravar a intenção antes do COMMIT e consultar `txid_status()` na retomada, que só existe no PostgreSQL e não avisa outra máquina; `PREPARE TRANSACTION`, que exige `max_prepared_transactions` ligado e deixa transação órfã numa queda; trechos que apagam o que gravaram antes de reaplicar, porque `students` e `teachers` gravam nas mesmas `people` e `phones` sem chave que separe a parte de cada tarefa; uma linha por aplicação atualizada a cada trecho, que serializaria as sessões da aplicação paralela.

5. Aplicação incompleta e descarte.

   Uma aplicação está incompleta quando tem linhas em `hermes.aplicacao_trechos`, nenhuma com `ultimo` e nenhuma linha em `hermes.aplicacoes_descartadas`. Uma aplicação que falha antes do primeiro COMMIT não deixa linha, e está certo: nada dela ficou no destino.

   Toda aplicação nova, em qualquer modo e também no dry-run e no output direto, lê o progresso do destino na primeira transação e é recusada quando há aplicação incompleta. A mensagem nomeia a aplicação, o último trecho confirmado e o comando `--resume`. Com `--discard-incomplete`, a aplicação nova grava em `hermes.aplicacoes_descartadas` cada incompleta e segue. O descarte entra na primeira transação dela: no modo `single` e no dry-run, um ROLLBACK desfaz também o descarte e o destino volta ao estado da carga parcial.

   Um destino sem as tabelas de controle não tem aplicação incompleta. A leitura não cria nada.

6. Estado da sessão no ponto de retomada.

   SETs de sessão sobrevivem ao COMMIT na mesma conexão, mas a retomada abre outra conexão. Ao fim de cada trecho, antes de gravar o progresso, a sessão devolve `resume_state()`, gravado na linha do trecho. No último trecho de um artefato, a captura vem depois do `end_artifact()`.

   No PostgreSQL, o estado é a flag de `standard_conforming_strings` do splitter e as configurações com `source = 'session'` em `pg_settings`, menos `client_encoding`, que a sessão controla. `restore(state)` roda `set_config(nome, valor, false)` para cada uma e repõe a flag. O valor de `pg_settings` é o que o `set_config` aceita de volta, inclusive o `search_path` vazio do `pg_dump`. No MongoDB, o estado é vazio.

   Alternativas rejeitadas: reexecutar os SETs lidos do artefato, que erra quando a política `continue` desfez um deles; reler o prefixo do artefato na retomada, cujo custo cresce com o prefixo.

7. `begin()` repetível.

   `begin()` passa a significar "inicia uma transação" e é chamado de novo depois de cada COMMIT. No PostgreSQL, o preparo único (encoding, `SHOW standard_conforming_strings`, `SHOW ALL`) vai para um `_open()` idempotente. Chamado de novo no meio de um artefato, o preparo leria em `standard_conforming_strings` o valor que um SET do artefato deixou, e o `end_artifact()` voltaria ao valor errado. No MongoDB, a sessão do cliente é aberta uma vez e cada `begin()` chama `start_transaction()`.

8. Impressão digital e retomada.

   `python3 Aplicar.py <execução> --resume <pasta>` reabre `aplicacoes/<pasta>/`. A retomada fica só no `Aplicar.py`: o `--resume` do `Migracao.py` já é da geração, e retomar a aplicação não precisa da origem nem do script do cliente.

   A impressão digital guarda o id da execução, o adapter de destino, o tamanho e o sha256 de cada artefato, o sha256 do plano de trechos, a unidade de commit e a política de erro. A retomada:

   - recalcula a impressão digital e a compara com a do espelho, antes de conectar, quando o espelho existe;
   - conecta e lê as linhas da aplicação no destino; recusa quando não há linha, quando a aplicação terminou ou foi descartada, quando a impressão digital das linhas difere da recalculada, quando as linhas não formam um prefixo do plano ou quando o espelho tem um trecho que o destino não tem;
   - aceita o destino um trecho à frente do espelho e corrige o espelho;
   - restaura o estado da sessão do último trecho confirmado, os contadores dos artefatos e a numeração de comandos e linhas, e corta o `erros.txt` no tamanho registrado.

   Sem a pasta local, a retomada a cria de novo a partir das linhas do destino. Os erros das tentativas anteriores não voltam ao `erros.txt`, e o relatório registra isso na tentativa.

   `--commit` e `--on-error` são opcionais na retomada. Quando vêm, precisam ser iguais aos da primeira tentativa. Mudança no código do core entre as tentativas só gera aviso: os artefatos e o plano já garantem os mesmos comandos.

9. Relatório e console.

   - Resultado novo `partial`: houve trecho confirmado e a aplicação falhou ou foi interrompida. Sem trecho confirmado, continua `failed`. Código de saída 3 para `partial`.
   - `relatorio.json` ganha `application`, `commit`, `pieces` (total, confirmados e o último) e `attempts`. Com `phase` ou `task`, o relatório é reescrito ao fim de cada tentativa na mesma pasta.
   - Ao começar no modo por trecho, o console avisa que o `TRUNCATE` da fase 01 fica definitivo no primeiro COMMIT e que leitores do destino veem a carga pela metade.
   - Num `partial` com `capabilities.suspend_constraints`, se algum trecho da fase `prepare_target` foi confirmado e a fase `finalize_target` não terminou, o console e o relatório avisam que as restrições podem estar suspensas. O aplicador não lê os comandos para saber.
   - O resumo de um `partial` mostra o comando de retomada.

10. Valor de `RESET` no splitter.

    O `_StatementSplitter` usa o valor de `standard_conforming_strings` do início da chamada como o valor que um `RESET` devolve. Numa chamada que começa no meio de um artefato, com o valor `off` herdado de um SET anterior, um `RESET` deixaria o splitter em `off` enquanto o servidor volta ao valor dele. O output direto já está exposto a isso. `split_sql` ganha `reset_standard_conforming_strings`, e a sessão passa o valor do servidor.

## Risks / Trade-offs

- Destino parcial depois de uma falha no modo por trecho: sem os dados antigos, com restrições suspensas e visível para leitores -> aviso no início, aviso no resumo e documentação pedindo janela sem uso. É a troca de quem escolhe o modo.
- Estado que `pg_settings` não mostra: `SET ROLE`, `SET SESSION AUTHORIZATION`, tabela temporária, prepared statement -> o core não gera nenhum deles; um `Native` do cliente pode. Documentar.
- Comando sem `;` no fim de uma tarefa -> no modo por trecho, ele fecha na fronteira, como no output direto; no `single`, junta com o seguinte. Nos dois casos é erro do script.
- Queda da máquina ou da rede -> o backend órfão segura a transação do trecho até o keepalive do TCP, e a retomada espera o lock. Documentar o `pg_terminate_backend`.
- Duas máquinas aplicando no mesmo destino ao mesmo tempo, as duas como aplicação nova -> as duas passam pela checagem de incompleta antes de confirmar qualquer trecho. O `TRUNCATE` da segunda espera o lock da primeira. Documentar que o destino recebe uma aplicação por vez.
- Custo de uma leitura a mais dos artefatos, de um `fsync` e de um COMMIT por trecho -> medir num cliente grande.
- Política `continue` -> o COMMIT zera as subtransações, mas um trecho com mais de 64 lotes ainda passa do cache de subtransações enquanto roda. O limite passa a ser a maior tarefa, não a carga inteira.
- MongoDB -> cada trecho precisa caber no `transactionLifetimeLimitSeconds`, o que melhora muito em relação à carga inteira. Um resultado de COMMIT desconhecido se resolve pela leitura do destino na retomada.

## Migration Plan

1. Corrigir o valor de `RESET` do splitter.
2. Ler cada artefato como um trecho, sem mudar o comportamento.
3. Criar o plano de trechos e o `begin()` repetível.
4. Criar o contrato de progresso e implementá-lo nas sessões PostgreSQL e MongoDB.
5. Criar o commit por trecho, a recusa de incompleta e o descarte.
6. Criar a retomada.
7. Ligar as opções no `Aplicar.py` e no `Migracao.py`.
8. Provar com a AcmeEdu e documentar.

Rollback: reverter os commits. As tabelas do schema `hermes` podem ser apagadas sem efeito na carga.

## Open Questions

- A aplicação paralela vai precisar de uma numeração de comandos que não dependa da leitura em ordem. Fica para a change dela.
- Vale aceitar, numa versão futura, artefatos que mudaram só depois do ponto confirmado?
