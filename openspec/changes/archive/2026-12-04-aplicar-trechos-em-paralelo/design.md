## Context

Depois da `registrar-checkpoints-da-aplicacao` e da `carregar-com-copy-no-postgres`:

- Com `--commit task`, cada tarefa do `checkpoint.json` da geração é um trecho, lido isolado como faixa de bytes, confirmado com o seu registro em `hermes.aplicacao_trechos`. A chave `(aplicacao, artefato, trecho)` aceita inserções concorrentes.
- Cada registro guarda o estado da sessão, a posição (último comando, próxima linha, tamanho do `erros.txt`) e os contadores acumulados do artefato até o trecho.
- A retomada exige que os trechos confirmados formem um prefixo do plano.
- As marcas do `checkpoint.json` guardam nome, sequência, posições e unidades. As unidades contam inserts por entidade, mas não veem um `Insert` emitido fora de uma unidade, um `Native` nem a cópia nativa do `pg_dump`, que escreve o arquivo direto.
- Na geração, tarefas da mesma sequência são independentes: nenhuma usa resultado em memória de outra. Na aplicação, a fase de preparação desliga as triggers, e com elas as chaves estrangeiras; chaves primárias e únicas continuam valendo.

## Goals / Non-Goals

**Goals:**

- Aplicar ao mesmo tempo os trechos de tarefa que podem rodar juntos, em sessões próprias.
- Chegar ao mesmo destino, ao mesmo relatório e ao mesmo `erros.txt` da aplicação em sequência.
- Retomar uma aplicação paralela que falhou, inclusive no meio de um grupo.

**Non-Goals:**

- Não usar processos nesta change. O separador de comandos é Python; com threads, ele disputa o GIL, e o ganho vem das esperas do banco que se sobrepõem.
- Não paralelizar dentro de uma tarefa.
- Não paralelizar o dry-run, que continua numa transação.
- Não paralelizar trechos de uma execução gerada antes desta change.

## Decisions

1. `--workers N` no `Aplicar.py` e `--apply-workers N` no `Migracao.py`, padrão 1.

   Mais de um worker exige `--commit task`. O `--workers` do `Migracao.py` já é da geração; a aplicação ganha uma opção própria para as duas escolhas ficarem independentes. Cada worker é uma thread com a sua sessão e a sua conexão, aberta na primeira vez que ele recebe um trecho e mantida até o fim da aplicação. A sessão principal continua com os trechos que rodam sozinhos.

2. A geração registra o que cada tarefa grava.

   A marca de cada tarefa ganha `writes`: as entidades dos `Insert` que a tarefa emitiu e `native`, verdadeiro quando ela emitiu `Native` ou escreveu um arquivo direto, como a cópia nativa. O registro vale em sequência e em paralelo e vai junto com o segmento reaproveitado na retomada. Uma marca sem `writes`, de uma execução gerada antes desta change, faz o trecho rodar sozinho.

   Alternativa rejeitada: ler as tabelas do texto de cada trecho no plano, o que custaria uma segunda leitura léxica da fase de carga e não diria o que um `Native` faz.

3. Grupos e conflitos.

   Um grupo é uma sequência de trechos de tarefa seguidos, no mesmo artefato, da mesma sequência, todos com `writes` conhecido e sem `native`. Qualquer outro trecho (intervalo entre tarefas, artefato inteiro, tarefa com `Native` ou sem registro) roda sozinho na sessão principal e separa os grupos. Dentro de um grupo, um trecho começa quando cada trecho anterior que grava uma das suas tabelas já terminou. Os prontos saem na ordem do arquivo, até `N` ao mesmo tempo.

   Com essa regra, os inserts de cada tabela chegam ao destino na ordem do arquivo. Ids seriais, ordem física das linhas e qual linha fica numa chave duplicada com `--on-error continue` saem iguais aos da aplicação em sequência. Na AcmeEdu, `teachers` espera `students`, porque os dois gravam `people` e `phones`, e as outras quatro tarefas rodam junto.

   Alternativas rejeitadas: rodar juntas todas as tarefas da mesma sequência, que deixaria ids seriais intercalados e diferentes a cada aplicação; liberar tabelas compartilhadas quando o script dá o id, que manteria a variação numa chave duplicada com `continue`.

4. Sessões e estado.

   Um trecho de grupo só tem `Insert` e `Comment`, então não muda configuração de sessão. Antes de cada trecho, o worker abre a transação e restaura o estado que a sessão principal tinha no início do grupo. No último trecho de um artefato, o worker roda `end_artifact()` antes de capturar o estado, como a sessão principal faria. Depois do grupo, a sessão principal continua com o estado que tinha, e roda `end_artifact()` se o grupo fechou o artefato.

5. Numeração e relatório.

   - A linha em que cada trecho começa sai do plano: na leitura que já calcula o sha256 de cada artefato, o aplicador conta as quebras de linha até cada fronteira, com as mesmas regras do separador (`\n`, `\r\n` e `\r`).
   - O worker numera os comandos a partir do início do trecho e conta executados, pulados e erros num coletor próprio.
   - A sessão principal junta os resultados na ordem do arquivo, assim que todos os trechos anteriores do grupo terminam: soma os contadores no relatório, renumera os comandos com o total dos trechos anteriores e escreve os erros no `erros.txt`. O resultado é o mesmo da aplicação em sequência.
   - Um erro que encerra um trecho paralelo diz a posição no trecho: `03_load_transformed_data.sql, trecho 4 (students), comando 12 do trecho, linha 4510`.

6. O registro de progresso passa a ser do trecho.

   Os contadores de cada registro passam a ser só do trecho, e a posição guarda os comandos e as linhas do trecho, mais o tamanho do `erros.txt` para os trechos que rodam na sessão principal. Os erros de um trecho paralelo vão no registro dele (coluna `erros`), na mesma transação, porque o `erros.txt` só os recebe na junção, depois do COMMIT. Na retomada, os contadores de um artefato são a soma dos trechos confirmados.

   A sessão PostgreSQL acrescenta a coluna `erros` a uma tabela de controle criada antes desta change, quando ela falta.

   Alternativa rejeitada: um arquivo local de erros por trecho, gravado antes do COMMIT. A retomada sem a pasta local perderia os erros, e o destino deixaria de ser a fonte de verdade.

7. Falha e interrupção.

   Um trecho de grupo que falha desfaz só a sua transação. A aplicação para de distribuir trechos, espera os que estão rodando terminar, junta o que dá na ordem do arquivo e termina como `partial` (ou `failed`, sem nenhum trecho confirmado). Os erros do trecho que falhou vão para o fim do `erros.txt`, com a posição no trecho. Numa interrupção, a sessão principal cancela as consultas em andamento dos workers (`cancel()` da sessão, quando o adapter tem), espera as threads e grava o relatório.

8. Retomada de um grupo pela metade.

   Os trechos confirmados formam um prefixo do plano mais qualquer subconjunto do primeiro grupo incompleto. A retomada corta o `erros.txt` no tamanho registrado pelo último trecho da sessão principal antes desse ponto, junta de novo, a partir dos registros, os trechos paralelos confirmados que vêm depois dele e continua: os trechos do grupo que faltam rodam, e os confirmados entram na junção sem rodar de novo.

## Risks / Trade-offs

- Cada worker abre uma conexão -> o destino precisa aceitar `N + 1` conexões da carga.
- O GIL limita o ganho do separador -> medir; com `TARGET_LOAD=copy`, o separador não lê os dados.
- Uma chave única que duas tarefas de tabelas diferentes não dividem nunca conflita; duas tarefas que dividem uma tabela rodam em ordem -> sem espera de lock entre trechos de um grupo.
- Erros de um trecho com `--on-error continue` ficam no registro de progresso -> uma tarefa com milhares de linhas recusadas grava um registro grande. Documentar.
- O cancelamento de uma consulta depende do adapter -> o MongoDB não cancela; a interrupção espera o trecho terminar.

## Migration Plan

1. Registrar o que cada tarefa grava na geração.
2. Contar as linhas no plano e montar os grupos.
3. Passar os registros para contadores do trecho, com comandos, linhas e erros.
4. Criar o executor de grupos em threads, com a junção na ordem do arquivo, a falha e a interrupção.
5. Aceitar na retomada um grupo pela metade.
6. Ligar as opções no `Aplicar.py` e no `Migracao.py`, provar com a AcmeEdu e documentar.

Rollback: reverter os commits. Com um worker, a aplicação segue o caminho em sequência.

## Open Questions

- Processos em vez de threads, quando o separador for o gargalo medido num cliente.
- Grupos entre sequências diferentes que gravam tabelas disjuntas.
