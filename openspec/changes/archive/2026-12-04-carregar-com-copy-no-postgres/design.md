## Context

- O `PostgresTargetAdapter.render(operation)` devolve os comandos de uma operação por vez. O `FileOutput` junta até 500 comandos num buffer e grava no arquivo da fase.
- O `CheckpointedFileOutput` acumula a posição e o sha256 de cada fase durante a escrita. `begin_task()` e `end_task()` descarregam o buffer, e na retomada o modo de pulo compara cada operação renderizada com os bytes do artefato.
- Com mais de um worker, cada tarefa escreve num `FileOutput` próprio, o segmento, que o processo principal junta com `include_file()`.
- A sessão PostgreSQL separa os comandos com `split_sql` e recusa `COPY ... FROM stdin`. Por isso o `pg_dump` roda com `--column-inserts`.
- A sessão MongoDB já adia inserts seguidos e os grava num `insert_many`.

Na AcmeEdu, o `03_load_transformed_data.sql` tem 10.831 `INSERT`. Eles formam 4.655 sequências de mesma tabela e mesmas colunas. Dessas, 4.645 têm uma linha, porque o `MultiTargetMigration` de alunos e professores intercala `people`, `students`, `phones` e `guardians` linha a linha. As outras 10 somam 6.186 linhas; só `enrollments` tem 6.000.

## Goals / Non-Goals

**Goals:**

- Carregar sequências de inserts com `COPY` no PostgreSQL, quando pedido.
- Chegar ao mesmo destino que o `INSERT`, ou falhar na geração quando isso não for garantido.
- Manter as garantias atuais: erro de valor no `write()` da operação, artefatos iguais em sequência e em paralelo, retomada byte a byte, relatório que aponta a linha do erro.

**Non-Goals:**

- Não mudar o `pg_dump`. Continua com `--column-inserts`.
- Não aceitar `copy` no output direto nem no híbrido.
- Não reordenar operações para formar blocos maiores. Fica para depois de medir num cliente.
- Não aceitar `COPY` em formato binário ou CSV na aplicação.

## Decisions

1. `TARGET_LOAD=insert|copy` no `.env`, padrão `insert`.

   É uma escolha do destino do cliente, como `SOURCE_<NOME>_NATIVE_COPY`. O adapter declara `load_modes` e valida o valor no `connect()`. O PostgreSQL aceita os dois. O MongoDB aceita só `insert` e recusa `copy` dizendo que a sessão dele já agrupa os inserts. O `FileOutput.describe()` grava `load`. A chave `output` da impressão digital da geração muda junto, então uma retomada com outro `TARGET_LOAD` é recusada; a chave dos parâmetros de conexão também muda, porque o hash já cobre todo `TARGET_*`.

   Alternativa rejeitada: `--load` na linha de comando. Cada retomada teria de repetir a opção, e a escolha pertence ao destino, não a uma execução.

2. Formato `COPY` em texto dentro do `.sql`.

   O bloco é `COPY <entidade> (<colunas>) FROM stdin;`, uma linha por registro com campos separados por tab, `\N` para nulo, `\\`, `\n`, `\r` e `\t` escapados, e o terminador `\.`. O arquivo continua aplicável por `psql -f`.

   Alternativas rejeitadas: `INSERT` com várias linhas em `VALUES`, porque o separador continua lendo cada literal e uma falha não diz qual linha quebrou; juntar vários `INSERT` num `execute` só, porque o PostgreSQL não diz qual comando de uma string múltipla falhou; `execute_values` do psycopg2, que exigiria desmontar o texto do `INSERT` de volta em valores.

3. Um renderizador com estado por output.

   `renderer_for(target)` devolve o renderizador do adapter (`target.renderer()`) ou um invólucro do `render()` de quem não tem um. Ele tem `feed(operation)`, que devolve os comandos prontos, e `close()`, que fecha o bloco em andamento. O `CopyRenderer`:

   - serializa a linha na hora, então um valor inválido falha no `write()` da operação que o trouxe;
   - retém as primeiras linhas de uma sequência até `COPY_MIN_ROWS`; se a sequência acabar antes, elas saem como `INSERT`;
   - abre o bloco ao chegar em `COPY_MIN_ROWS` e o fecha em `COPY_BLOCK_ROWS` linhas, na troca de entidade ou de colunas, numa operação que não é `Insert`, num `Insert` com `SqlLiteral` (que sai como `INSERT`) e em `close()`.

   O `FileOutput.flush()` chama `close()`. Buffer cheio grava o texto sem fechar o bloco, então o tamanho do bloco não depende do buffer. O renderizador nunca fica guardado no adapter, que as threads dividem.

   Alternativas rejeitadas: renderizar o buffer em lote no `flush()`, porque o erro de valor apareceria no `write()` de outra operação e o bloco ficaria preso ao tamanho do buffer; uma operação `BulkInsert` emitida pelo motor, que mudaria `core/operations.py` para todos os adapters e não resolveria a intercalação.

4. Fronteiras de tarefa, sha256 e segmentos.

   - Com checkpoint, `begin_task()` e `end_task()` já chamam `flush()`. O trecho de cada tarefa começa e termina com o bloco fechado, e as posições e o sha256 contam o terminador.
   - No paralelo, o segmento começa num `FileOutput` novo, sem bloco aberto, e fecha no `finish()`. O `include_file()` principal chama `flush()` antes de copiar. Como o renderizador é determinístico a partir do estado fechado, o segmento tem os mesmos bytes do trecho em sequência.
   - O `_run_inline` de `core/parallel.py` passa a chamar `flush()` antes e depois de cada tarefa também quando o output não tem checkpoint. Sem isso, duas tarefas seguidas na mesma tabela juntariam linhas num bloco só em sequência e não em paralelo.
   - No `CheckpointedFileOutput`, o texto que o renderizador devolve passa pelo hash ou pela comparação do modo de pulo quando sai, não quando a operação chega. `resumed_task()` e o fechamento de uma fase chamam `flush()` antes de conferir a posição, porque linhas retidas deixam a posição atrasada.

5. O valor no `COPY` precisa ser lido como no `INSERT`.

   O `INSERT` escreve número e booleano sem aspas: a constante tem tipo próprio e chega à coluna por cast de atribuição. O `COPY` entrega texto à função de entrada do tipo da coluna. Para texto, data, hora, uuid e nulo, os dois dão o mesmo resultado. Para os outros, nem sempre:

   - `1.5` ou `Decimal('2.00')` numa coluna `integer`: o `INSERT` arredonda, o `COPY` recusa;
   - `1` numa coluna `boolean` ou `5` numa `jsonb` ou `interval`: o `INSERT` recusa, o `COPY` aceita;
   - `1e+20` numa coluna de texto: o `INSERT` grava `100000000000000000000`, o `COPY` grava `1e+20`.

   Com `copy`, o adapter lê no `close_reads()` o tipo de cada coluna do destino (o tipo base, para domínios) e o `search_path`. O `copy_value(valor, tipo)` do dialeto aceita só as combinações em que os dois leem igual: `bool` em coluna booleana ou de texto, `int` em coluna numérica ou de texto, `float` em `numeric`, `float4` e `float8`, `Decimal` nessas e, sem casas decimais nem expoente, nas inteiras, binário em `bytea` ou texto. Qualquer outra combinação, e uma coluna que o catálogo não tem para esses tipos, faz a geração falhar com a tabela, a coluna e o tipo, sem o valor.

   Alternativa rejeitada: aceitar e documentar a divergência. O mesmo `.env` com `insert` e com `copy` poderia dar destinos diferentes sem erro.

6. Aplicação.

   - O separador reconhece `COPY ... FROM stdin`, junta as linhas seguintes até `\.` e entrega o comando com as linhas de dados. Texto depois do `;` na linha do `COPY` e um bloco sem terminador são erros de leitura.
   - A sessão monta um `Command` com os dados no `payload` e `count` igual ao número de linhas, e o executa com `copy_expert`. Formato binário ou CSV sai com erro.
   - Com `stop`, um erro com a linha no `CONTEXT` do PostgreSQL (`COPY people, line 3`) aponta a linha do artefato, por um `CommandPartError`. Sem a linha, aponta o comando `COPY`.
   - Com `continue`, o lote volta ao savepoint e é refeito item a item. Um bloco `COPY` é refeito linha a linha, cada uma num `COPY` próprio com savepoint, pelas partes que `session.parts(command)` devolve. O lote do `ContinuePolicy` conta linhas.
   - O relatório conta linhas em `executed`, para `insert` e `copy` darem os mesmos números.

   Alternativa rejeitada: um savepoint em volta de cada bloco no `stop`, que custaria duas idas ao servidor por bloco no caminho normal.

7. Output direto e híbrido recusam `copy`.

   A recusa fica na factory do contexto e no `DirectDatabaseOutput`. No híbrido, o arquivo sairia em `COPY` e o banco receberia `INSERT`, com numeração diferente entre relatório e arquivo. No direto, o output perderia a garantia de rodar cada comando antes de o `write()` voltar.

## Risks / Trade-offs

- A intercalação do `MultiTargetMigration` limita o ganho -> medir na AcmeEdu e num cliente; reordenar por entidade fica para outra change.
- O `CONTEXT` do PostgreSQL vem traduzido conforme `lc_messages` -> a sessão aceita `line` e `linha`; sem linha reconhecida, o erro aponta o bloco.
- O `COPY` não dispara regras (`CREATE RULE`) de `INSERT` -> documentar.
- Com `continue`, uma linha ruim custa até `COPY_BLOCK_ROWS` comandos de uma linha com savepoint -> o mesmo custo do lote de `INSERT` hoje.
- Um bloco `COPY` escrito à mão num `Native` fica inteiro na memória do separador -> documentar.
- `executed` passa a contar linhas, não comandos -> documentar.

## Migration Plan

1. Passar o `FileOutput` e o `CheckpointedFileOutput` pelo renderizador, com o `flush()` no `_run_inline`, sem mudar os artefatos.
2. Criar o `copy_value` e a leitura dos tipos.
3. Criar o `CopyRenderer` e o `TARGET_LOAD`.
4. Criar as recusas no output direto, no híbrido e no MongoDB.
5. Ensinar o separador e a sessão a aplicar blocos `COPY`.
6. Provar com a AcmeEdu, escolher `COPY_MIN_ROWS` e documentar.

Rollback: reverter os commits. Sem `TARGET_LOAD=copy`, a geração e a aplicação ficam como antes.

## Open Questions

- Reordenar inserts por entidade dentro de uma tarefa, com as restrições suspensas, formaria blocos maiores. Vale a pena depois da medição num cliente?
- O `pg_dump` sem `--column-inserts` precisa de leitura em streaming do bloco. Entra numa change própria?
