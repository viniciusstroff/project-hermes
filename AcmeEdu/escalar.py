"""Cria uma AcmeEdu maior, para medir a carga com volume.

Uso, dentro de um container na rede hermes-net, com a V1 e a V2 da AcmeEdu no
ar:

    python3 AcmeEdu/escalar.py [--fator 20]

O script cria os bancos acmeedu_v1_grande, no servidor da V1, e
acmeedu_v2_grande, no servidor da V2, apagando os dois se já existirem. A V1
recebe o esquema e os dados de banco/, com alunos e matrículas multiplicados
pelo fator; cursos, professores, disciplinas, turmas e feriados ficam iguais.
A V2 recebe só o esquema. As bases normais da AcmeEdu não mudam.

O fator vai até 66: os ids de pessoa dos professores começam em 100000
(TEACHER_PERSON_OFFSET do AcmeEdu.py) e não podem encontrar os dos alunos.
"""

import argparse
import os
import sys
import time

_clientdir = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.dirname(_clientdir))

BANCO = os.path.join(_clientdir, 'banco')
SERVERS = {
    'v1': {'host': os.environ.get('ESCALA_V1_HOST', 'acmeedu-v1'), 'database': 'acmeedu_v1'},
    'v2': {'host': os.environ.get('ESCALA_V2_HOST', 'acmeedu-v2'), 'database': 'acmeedu_v2'},
}
CREDENTIALS = {'user': 'acmeedu', 'password': 'acmeedu', 'port': 5432}
STUDENTS = 'generate_series(1, 1500)'
MAX_FACTOR = 66


def connect(server: str, database: str = None):
    import psycopg2

    config = SERVERS[server]
    return psycopg2.connect(host=config['host'], dbname=database or config['database'], **CREDENTIALS)


def recreate(server: str, database: str):
    admin = connect(server)
    admin.autocommit = True
    try:
        cursor = admin.cursor()
        cursor.execute(f'DROP DATABASE IF EXISTS {database}')
        cursor.execute(f'CREATE DATABASE {database}')
    finally:
        admin.close()


def run_sql(server: str, database: str, sql: str):
    connection = connect(server, database)
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql)
        connection.commit()
    finally:
        connection.close()


def read(name: str) -> str:
    with open(os.path.join(BANCO, name), encoding='utf-8') as sql_file:
        return sql_file.read()


def scaled_data(factor: int) -> str:
    sql = read('v1_dados.sql')
    if sql.count(STUDENTS) != 2:
        raise RuntimeError(f'esperava {STUDENTS} duas vezes em v1_dados.sql, para alunos e matrículas')
    return sql.replace(STUDENTS, f'generate_series(1, {1500 * factor})')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Cria a AcmeEdu escalada em acmeedu_v1_grande e acmeedu_v2_grande.')
    parser.add_argument('--fator', type=int, default=20, help=f'multiplica alunos e matrículas (1 a {MAX_FACTOR})')
    args = parser.parse_args(argv)
    if not 1 <= args.fator <= MAX_FACTOR:
        parser.error(f'--fator vai de 1 a {MAX_FACTOR}')

    started = time.monotonic()
    recreate('v1', 'acmeedu_v1_grande')
    run_sql('v1', 'acmeedu_v1_grande', read('v1_esquema.sql'))
    run_sql('v1', 'acmeedu_v1_grande', scaled_data(args.fator))
    recreate('v2', 'acmeedu_v2_grande')
    run_sql('v2', 'acmeedu_v2_grande', read('v2_esquema.sql'))

    connection = connect('v1', 'acmeedu_v1_grande')
    try:
        cursor = connection.cursor()
        counts = {}
        for table in ('tb_curso', 'tb_professor', 'tb_disciplina', 'tb_turma', 'tb_aluno', 'tb_matricula'):
            cursor.execute(f'SELECT count(*) FROM {table}')
            counts[table] = cursor.fetchone()[0]
    finally:
        connection.close()
    print(f'Fator {args.fator}: ' + ', '.join(f'{table} {count}' for table, count in counts.items())
          + f' ({time.monotonic() - started:.0f} s)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
