# AcmeEdu

Cliente fictício para rodar o Hermes de ponta a ponta sem dado real. A AcmeEdu é uma instituição de ensino com uma V1 legada e uma V2 nova, as duas em Docker. A migração exercita os recursos do core usados pelos clientes reais: `TableMigration`, `MultiTargetMigration`, strategies de limpeza, mapa de referência lido da V2, cópia de entidade compatível, limpeza, suspensão de triggers e ajuste de sequences por operações. O `AcmeEdu.py` não tem SQL: só `SourceQuery`, operações e strategies. Por isso o mesmo script roda com a V1 e a V2 em PostgreSQL, MongoDB ou Firebird (só origem), como a [matriz de prova](#matriz-de-prova) mostra.

Nada aqui representa uma instituição real. Nomes, CPFs, telefones e e-mails são gerados. Os e-mails usam o domínio reservado `.example`.

## Rodando

Na raiz do repositório:

```bash
# Hermes e as bases da AcmeEdu, todos na rede hermes-net
docker compose up -d
docker compose -f AcmeEdu/docker-compose.yml up -d
cp AcmeEdu/.env.example AcmeEdu/.env

# Teste rápido: 100 linhas por consulta, terminando em ROLLBACK
docker exec project-hermes python3 Migracao.py AcmeEdu --debug 100 --dry-run

# Carga completa: gera, aplica e confere
docker exec project-hermes python3 Migracao.py AcmeEdu --apply
docker exec project-hermes python3 AcmeEdu/conferir.py
```

Para aplicar uma execução já gerada com o `Aplicar.py`:

```bash
docker exec -e TARGET_HOST=acmeedu-v2 -e TARGET_NAME=acmeedu_v2 -e TARGET_USER=acmeedu -e TARGET_PASS=acmeedu \
    project-hermes python3 Aplicar.py runs/AcmeEdu/<timestamp> --dry-run
```

No host, as bases ficam em `localhost:5441` (V1) e `localhost:5442` (V2), com usuário e senha `acmeedu`. A conferência roda fora do Docker com as variáveis sobrescritas:

```bash
SOURCE_V1_HOST=localhost SOURCE_V1_PORT=5441 TARGET_HOST=localhost TARGET_PORT=5442 python3 AcmeEdu/conferir.py
```

Os scripts de `banco/` só rodam na primeira subida, com o volume vazio. Para recriar as bases:

```bash
docker compose -f AcmeEdu/docker-compose.yml down -v
docker compose -f AcmeEdu/docker-compose.yml up -d
```

A AcmeEdu declara o destino e uma origem só, `v1`. Ela não usa Firebird, então o Hermes não tenta essa conexão nem importa o `firebirdsql`.

## As bases

| Arquivo | Conteúdo |
|---|---|
| `banco/v1_esquema.sql` | V1 legada, PostgreSQL 9.6 |
| `banco/v1_dados.sql` | dados gerados por aritmética sobre o número da linha, sem `random()`, então a base sai sempre igual |
| `banco/v2_esquema.sql` | V2, PostgreSQL 16, com a tabela de domínio `student_statuses` já preenchida e a extensão `amcheck` |

A V1 roda no 9.6, a versão da V1 real. A cópia de `holidays` é linha a linha por padrão. Com `SOURCE_V1_NATIVE_COPY=pg_dump` no `.env`, ela vai pelo `pg_dump` da imagem do Hermes, construída com `PG_CLIENT_VERSION` (9.6 ou mais novo). A versão é conferida ao conectar. Um `pg_dump` 17 grava `SET transaction_timeout`, que o destino 16 não conhece e a aplicação pula.

A V1 tem sujeira proposital:

- nomes em maiúsculas, com espaço sobrando ou com apóstrofo (`D'ÁVILA`);
- CPF com máscara, sem máscara, vazio ou nulo;
- telefone só com dígitos, com máscara ou com `+55`;
- datas em texto, vazias ou impossíveis (`31/02/2001`, `20230230`);
- e-mail no meio de outro texto (`Email: Aluno5@AcmeEdu.Example / tel. recado`);
- códigos de uma letra, alguns em minúscula;
- observações com `;`, aspas e barra invertida, algumas terminando em barra;
- observações e um feriado com `\r\n` e `\r` sozinho no meio do texto.

Volume: 6 cursos, 25 professores, 48 disciplinas, 120 turmas, 1500 alunos, 6000 matrículas e 12 feriados.

## Da V1 para a V2

A V2 usa nomes em inglês, sem prefixo, com chave `id`. O script ajusta as sequences com `reset_identity(..., column='id')`. O adapter acha cada sequence pelo `pg_get_serial_sequence`.

| V2 | V1 | Mudança |
|---|---|---|
| `courses` | `tb_curso` | renomeação; modalidade `P`/`E` vira 1/2 e `ativo` `S`/`N` vira boolean |
| `people` | dados pessoais de `tb_aluno` e `tb_professor` | agrupamento: uma linha por pessoa |
| `students` | dados acadêmicos de `tb_aluno` | separação; situação vira `status_id` pelo mapa lido de `student_statuses` |
| `teachers` | `tb_professor` | separação; titulação em texto livre vira 1, 2 ou 3 |
| `phones` | `fone` do aluno, `fone1` e `fone2` do professor | separação e agrupamento, sem telefone repetido para a mesma pessoa |
| `guardians` | colunas de responsável em `tb_aluno` | separação, só quando há responsável |
| `subjects` | `tb_disciplina` | renomeação |
| `classes` | `tb_turma` | `2024/1` vira `year` e `term` |
| `enrollments` | `tb_matricula` | data `AAAAMMDD` vira `date`, `85%` vira `85.00`, status vira número |
| `holidays` | `holidays` | nenhuma; está em `compatible_entities()` e vai para o `02_copy_compatible_entities.sql` |

O id de cada pessoa sai da V1, porque a geração escreve SQL sem ler o destino:

- aluno: `people.id` = `cod_aluno`;
- professor que não é aluno: `people.id` = `100000 + cod_prof`;
- professor que também é aluno, com o mesmo CPF: reaproveita a pessoa do aluno.

O agrupamento é feito em Python (`TeacherPeople`): o script lê o código, o CPF e o telefone dos alunos e casa pelos dígitos do CPF. Quando dois alunos têm o mesmo CPF, vale o de menor código.

Quatro professores da V1 têm o CPF e o celular de um aluno, em outro formato, para exercitar esse caso.

As regras próprias do cliente (nome, CPF, telefone, e-mail, titulação, semestre, frequência) são funções puras no início do `AcmeEdu.py`, testadas em `tests/test_acmeedu.py`.

## Conferência

O `conferir.py` lê as duas bases pelos adapters, com as mesmas conexões do `.env`. Ele calcula o esperado a partir da V1 com as mesmas funções de limpeza e compara com a V2:

- contagem de linhas por tabela;
- nome, CPF, e-mail e telefones de cada pessoa;
- professores que também são alunos apontando para a pessoa do aluno;
- observações, inclusive as com barra invertida, iguais às da V1;
- textos com `\r` (observações e o feriado 12) iguais aos da V1;
- CPF sem repetição e nomes sem espaço sobrando;
- chaves estrangeiras sem órfãos, já que a carga roda com as triggers desligadas;
- sequences maiores ou iguais ao maior `id`, só com destino PostgreSQL;
- `bt_index_check` com `heapallindexed` do `amcheck` em todos os índices, só com destino PostgreSQL.

Mostra o esperado e o encontrado de cada verificação e sai com código 1 se alguma falhar. Numa carga completa com destino PostgreSQL, as 59 verificações passam. Com destino MongoDB são 29, sem as de sequence e índice.

## Matriz de prova

O profile `matriz` do compose sobe as outras bases: V1 e V2 em PostgreSQL 17, um MongoDB 7 em replica set de um nó e Firebird 3 e 5. O `preparar_matriz.py` copia a V1 em PostgreSQL para o MongoDB e para os dois Firebird. Ele também leva a `student_statuses` da V2 para o MongoDB. O `matriz.py` roda cada caminho com o mesmo `AcmeEdu.py`: troca o `.env`, roda dry run, apply e `conferir.py`. No fim, o `.env` original volta.

```bash
docker compose -f AcmeEdu/docker-compose.yml --profile matriz up -d

# imagem com os três drivers
docker compose build
docker run --rm --network hermes-net -v "$PWD":/home/project-hermes project-hermes-app python3 AcmeEdu/preparar_matriz.py
docker run --rm --network hermes-net -v "$PWD":/home/project-hermes project-hermes-app python3 AcmeEdu/matriz.py
```

O nome da imagem é o que o `docker compose build` der ao serviço `app` (`docker compose images`). O `matriz.py` aceita nomes de caminho para rodar só alguns, como `python3 AcmeEdu/matriz.py pg-mongo mongo-pg`. Cada caminho com destino PostgreSQL tem uma variante `-copy`, com `TARGET_LOAD=copy`.

| Caminho | V1 | V2 | Dry run | Apply | Conferência |
|---|---|---|---|---|---|
| `pg96-pg16` | PostgreSQL 9.6.24 | PostgreSQL 16.15 | ROLLBACK | COMMIT | 59 de 59 |
| `pg17-pg17` | PostgreSQL 17.12 | PostgreSQL 17.12 | ROLLBACK | COMMIT | 59 de 59 |
| `pg-mongo` | PostgreSQL 9.6.24 | MongoDB 7.0.48 | ROLLBACK | COMMIT | 29 de 29 |
| `mongo-pg` | MongoDB 7.0.48 | PostgreSQL 16.15 | ROLLBACK | COMMIT | 59 de 59 |
| `fb3-pg` | Firebird 3.0.14 | PostgreSQL 16.15 | ROLLBACK | COMMIT | 59 de 59 |
| `fb5-pg` | Firebird 5.0.4 | PostgreSQL 16.15 | ROLLBACK | COMMIT | 59 de 59 |
| `pg96-pg16-copy` | PostgreSQL 9.6.24 | PostgreSQL 16.15 | ROLLBACK | COMMIT | 59 de 59 |
| `pg17-pg17-copy` | PostgreSQL 17.12 | PostgreSQL 17.12 | ROLLBACK | COMMIT | 59 de 59 |
| `mongo-pg-copy` | MongoDB 7.0.48 | PostgreSQL 16.15 | ROLLBACK | COMMIT | 59 de 59 |
| `fb3-pg-copy` | Firebird 3.0.14 | PostgreSQL 16.15 | ROLLBACK | COMMIT | 59 de 59 |
| `fb5-pg-copy` | Firebird 5.0.4 | PostgreSQL 16.15 | ROLLBACK | COMMIT | 59 de 59 |

A tabela registra a última rodada completa da matriz, com os 11 caminhos. Os caminhos `-copy` geraram 9 blocos `COPY` e 4.657 `INSERT` na fase `03`, de qualquer origem, sem nenhum valor recusado pela conferência de tipos do `COPY`.

## Prova da retomada

O `provar_retomada.py` prova o checkpoint da geração contra a V1 e a V2 reais. Ele roda dentro de um container na rede `hermes-net`, com as conexões do `.env`. Não precisa de acesso ao Docker:

```bash
docker run --rm --network hermes-net -v "$PWD":/home/project-hermes project-hermes-app python3 AcmeEdu/provar_retomada.py --aplicar
```

O script gera a AcmeEdu do zero, como referência. Depois, em sequência e com 4 threads, começa outra geração e mata o processo com `SIGKILL` assim que o `checkpoint.json` confirma a primeira tarefa da carga, como numa queda do servidor de geração. Em seguida, retoma com `--resume` e confere:

- a retomada termina com sucesso;
- as tarefas confirmadas não rodam de novo;
- os arquivos de `comandos/` saem iguais, byte a byte, aos da referência;
- o relatório registra as duas tentativas;
- não sobra a pasta `tarefas/`.

Ele também confere as recusas. Uma execução que já terminou não é retomada. Uma retomada com outro limite de debug é recusada sem mudar a pasta. A retomada seguinte, sem o limite, ainda pula as tarefas confirmadas. Com `--aplicar`, a última retomada aplica no destino e o `conferir.py` roda no fim. As pastas criadas saem quando tudo passa; com `--manter`, ficam. Numa falha, ficam para conferência.

Na última rodada, as 16 verificações passaram, e de novo com `TARGET_LOAD=copy` acrescentado ao `.env`.


## Prova da aplicação por trechos

O `provar_aplicacao.py` prova o commit por trecho e a retomada da aplicação contra a V2 real. Ele roda dentro de um container na rede `hermes-net`, com as conexões do `.env`:

```bash
docker exec project-hermes python3 AcmeEdu/provar_aplicacao.py
```

O script apaga o schema `hermes` da V2, gera a AcmeEdu e aplica com o commit `single`, como referência. Depois de cada aplicação, ele tira uma foto da V2: contagem e md5 de cada tabela, sequences e triggers desligadas. Colunas com `DEFAULT now()`, como `people.created_at`, ficam fora da foto, porque mudam a cada aplicação. Em seguida, ele confere:

- uma aplicação `--commit task` deixa a mesma foto e uma linha em `hermes.aplicacao_trechos` por trecho do plano, com cada tarefa da carga num trecho;
- uma queda entre os comandos de um trecho e o `COMMIT` dele desfaz só esse trecho. Para derrubar nesse ponto, o script segura um lock em `enrollments` até a aplicação chegar lá. Depois segura outro na tabela de controle, solta o primeiro e espera o registro do progresso parar no segundo. Aí mata o processo com `SIGKILL` e encerra a sessão órfã no servidor. Os trechos anteriores ficam, as triggers continuam desligadas e o `progresso.json` tem os mesmos trechos do destino;
- uma aplicação nova sobre a incompleta é recusada com o comando de retomada, e uma retomada com um artefato editado é recusada antes de conectar, as duas sem mudar a V2;
- o `--resume` termina em `committed` com duas tentativas, a mesma foto da referência, os mesmos contadores e o `conferir.py` passando;
- um comando que falha por uma restrição `CHECK ... NOT VALID` em `enrollments` dá resultado `partial`, código 3, o aviso de restrições suspensas e o comando de retomada. Sem a restrição, a retomada volta à foto da referência;
- uma aplicação terminada não é retomada.

A pasta criada sai quando tudo passa; com `--manter`, fica. Nas três últimas rodadas, as 18 verificações passaram. O tempo de cada aplicação, medido de fora com o arranque do Python, foi de 2,4 s, 11,9 s e 11,6 s com `single` e de 4,6 s, 10,9 s e 19,6 s com `--commit task`. A variação entre rodadas é maior que a diferença entre os modos, então a AcmeEdu não mede o custo dos trechos: a leitura a mais para o sha256 e um `COMMIT` com `fsync` por trecho precisam ser medidos num cliente grande.

## Carga com COPY

O `medir_carga.py` gera e aplica a AcmeEdu com `TARGET_LOAD=insert` e com `TARGET_LOAD=copy`, em várias rodadas, e confere que as duas chegam ao mesmo destino:

```bash
docker exec project-hermes python3 AcmeEdu/medir_carga.py --rodadas 6 --minimos 3
```

O `TARGET_LOAD` só é lido do `.env`, então o script acrescenta a chave ao `AcmeEdu/.env` durante cada geração e devolve o arquivo original no fim, mesmo numa falha. Depois de cada aplicação, ele compara a foto da V2 do `provar_aplicacao.py` com a da primeira aplicação com `insert`, lê no `relatorio.json` a duração da fase `03` e os comandos executados, e roda o `conferir.py` no fim.

Na última rodada, com a máquina carregada (load average entre 15 e 19), a fase `03` levou 5,9 s de mediana com `insert` (de 5,3 s a 6,5 s) e 3,1 s com `copy` (de 2,8 s a 3,6 s). O `03` caiu de 10.831 `INSERT` e 1,56 MB para 4.657 `INSERT` e 9 blocos `COPY`, com 0,84 MB. Destino, contadores e `conferir.py` saíram iguais nos dois modos. Quase todo o ganho vem de `enrollments`, que tem 6.000 linhas seguidas: o `MultiTargetMigration` de alunos e professores intercala tabelas linha a linha e deixa 4.645 inserts de uma linha só. Com mínimo de 3 ou de 5 linhas por bloco o arquivo sai igual.

## Medição em escala

O `escalar.py` cria uma AcmeEdu maior em bancos separados (`acmeedu_v1_grande` e `acmeedu_v2_grande`), multiplicando alunos e matrículas e mantendo o resto. O `medir_escala.py` gera com `insert` e com `copy` e aplica cada geração numa transação só, por trecho com 1 worker e por trecho com 4 workers, com as configurações intercaladas em várias rodadas. Ele compara a foto da V2 entre todas as aplicações, roda o `conferir.py` no fim e devolve o `.env` original.

```bash
docker exec project-hermes python3 AcmeEdu/escalar.py --fator 20
docker exec project-hermes python3 AcmeEdu/medir_escala.py --rodadas 3
```

Com fator 20 (30.000 alunos, 120.000 matrículas e 211.842 linhas na fase `03`), as 18 aplicações deixaram o mesmo destino, e o `conferir.py` passou com 59 de 59. A máquina dividia os 8 núcleos com outros trabalhos, e o mesmo modo variou até duas vezes entre rodadas, então a tabela traz mediana, mínimo e máximo da fase `03`:

| Fase 03 | transação única | por trecho, 1 worker | por trecho, 4 workers |
|---|---|---|---|
| `insert` | 171 s (96 a 200) | 134 s (46 a 138) | 63 s (44 a 88) |
| `copy` | 37 s (22 a 67) | 28 s (23 a 74) | 30 s (29 a 77) |

O que a medição mostra:

- O `copy` foi de 3 a 5 vezes mais rápido que o `insert` em todas as rodadas e em todos os modos.
- O commit por trecho não teve custo mensurável. Numa rodada à parte, na ordem inversa, a transação única e o modo por trecho deram 54 s e 62 s contra 57 s e 72 s.
- Com `insert`, 4 workers dividiram o tempo por 2. Com `copy`, não ajudaram: quase todos os 91.668 INSERT que sobram são da tarefa `students`, cujo `MultiTargetMigration` intercala tabelas linha a linha, e essa tarefa vira o caminho crítico.
- Com 4 workers em threads, o processo de aplicação usou perto de três quartos de um núcleo (47,8 s de CPU em 63 s de mediana com `insert`): o GIL é o próximo limite.
- Na geração, 4 workers em threads não ganharam nada (42,3 s contra 41,5 s em sequência). Numa rodada à parte, a geração com 4 workers levou 65,4 s em threads e 21,9 s em processos; nas outras rodadas, a geração em sequência levou de 27,6 s a 41,5 s.
