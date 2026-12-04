"""Prova de ponta a ponta do commit por trecho e da retomada da aplicação com a AcmeEdu.

Uso, dentro de um container na rede hermes-net, com a V1 e a V2 da AcmeEdu no
ar e o AcmeEdu/.env apontando para elas:

    python3 AcmeEdu/provar_aplicacao.py [--manter]

O script:

1. apaga o schema hermes do destino, gera a AcmeEdu e aplica com o commit
   single, como referência, tirando uma foto do destino: contagem e md5 de
   cada tabela, sequences e triggers desligadas;
2. aplica de novo com --commit task e confere que a foto é a mesma e que cada
   trecho do plano tem uma linha em hermes.aplicacao_trechos;
3. derruba uma aplicação --commit task entre os comandos de um trecho e o
   COMMIT dele: segura um lock em enrollments até a aplicação chegar lá,
   segura outro na tabela de controle, solta o primeiro, espera o registro do
   progresso parar no segundo, mata o processo com SIGKILL e encerra a sessão
   órfã no servidor;
4. confere as recusas sem mudar o destino: aplicação nova sobre a incompleta
   e retomada com um artefato editado;
5. retoma com --resume e confere a foto e o conferir.py;
6. faz um comando falhar com uma restrição CHECK NOT VALID, confere o
   resultado partial e o código 3, remove a restrição, retoma e compara de novo;
7. confere que retomar uma aplicação terminada é recusado;
8. aplica com 4 workers e compara a foto, ids seriais incluídos; derruba uma
   aplicação com 4 workers segurando subjects, no meio do grupo da carga,
   depois que as tarefas seguintes confirmaram, e retoma com 4 workers.

Com --manter, as pastas criadas em runs/AcmeEdu ficam; sem ele, saem quando
todas as verificações passam.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

_clientdir = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(_clientdir)
sys.path.insert(0, ROOT)

from dotenv import dotenv_values

from core.adapters.registry import connect_adapter
from core.connections import parse_connections

CLIENT = 'AcmeEdu'
TABLES = [
    'courses', 'people', 'students', 'teachers', 'phones', 'guardians', 'subjects', 'classes', 'enrollments',
    'holidays',
]
WAIT_TIMEOUT = 120


class Check:
    def __init__(self, name, ok, detail=''):
        self.name = name
        self.ok = bool(ok)
        self.detail = detail


# ---------------------------------------------------------------------------
# Target
# ---------------------------------------------------------------------------


def client_config():
    overrides = {key: value for key, value in os.environ.items() if key.startswith(('SOURCE_', 'TARGET_'))}
    return {**dotenv_values(os.path.join(_clientdir, '.env')), **overrides}


def connect(autocommit=True):
    _, target = parse_connections(client_config())
    connection = connect_adapter(target, 'target').connection
    connection.autocommit = autocommit
    return connection


def query(sql, *params):
    connection = connect()
    try:
        cursor = connection.cursor()
        cursor.execute(sql, params or None)
        return cursor.fetchall() if cursor.description else []
    finally:
        connection.close()


def photo():
    """Contagem e md5 do conteúdo de cada tabela, sequences e triggers desligadas.

    Colunas com DEFAULT now(), como people.created_at, ficam de fora: mudam a
    cada aplicação, mesmo entre duas aplicações limpas.
    """

    tables = {}
    for table in TABLES:
        columns = [
            name for name, default in query(
                'SELECT column_name, column_default FROM information_schema.columns '
                "WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position",
                table,
            )
            if not (default and 'now()' in default)
        ]
        row = 'ROW(' + ', '.join(f't."{name}"' for name in columns) + ')::text'
        rows = query(
            f"SELECT count(*), md5(coalesce(string_agg({row}, E'\\n' ORDER BY {row}), '')) FROM public.{table} t"
        )
        tables[table] = tuple(rows[0])
    sequences = dict(query("SELECT sequencename, last_value FROM pg_catalog.pg_sequences WHERE schemaname = 'public'"))
    disabled = query("SELECT count(*) FROM pg_catalog.pg_trigger WHERE tgenabled = 'D'")[0][0]
    return {'tables': tables, 'sequences': sequences, 'disabled_triggers': disabled}


def differences(found, expected):
    changed = [table for table in TABLES if found['tables'][table] != expected['tables'][table]]
    if found['sequences'] != expected['sequences']:
        changed.append('sequences')
    if found['disabled_triggers'] != expected['disabled_triggers']:
        changed.append(f"triggers desligadas ({found['disabled_triggers']})")
    return changed


def piece_rows(application):
    return query(
        'SELECT artefato, trecho, tarefa, ultimo FROM hermes.aplicacao_trechos WHERE aplicacao = %s '
        'ORDER BY artefato, trecho',
        application,
    )


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------


def target_env():
    env = dict(os.environ)
    env.update({key: value for key, value in client_config().items() if key.startswith('TARGET_') and value})
    return env


def migrate(*args):
    process = subprocess.run([sys.executable, 'Migracao.py', CLIENT, *args], cwd=ROOT, capture_output=True, text=True)
    output = process.stdout + process.stderr
    match = re.search(r'Artefatos da execução: (\S+)', output)
    return process.returncode, output, match.group(1) if match else None


def apply(run_dir, *args):
    """Roda o Aplicar.py e devolve o código, a saída, a pasta da aplicação e a duração."""

    started = time.monotonic()
    process = subprocess.run(
        [sys.executable, 'Aplicar.py', run_dir, *args], cwd=ROOT, capture_output=True, text=True, env=target_env(),
    )
    output = process.stdout + process.stderr
    return process.returncode, output, report_folder(output), time.monotonic() - started


def report_folder(output):
    match = re.search(r'Relatório: (\S+)', output)
    return match.group(1) if match else None


def application_of(run_dir, folder):
    return f'{CLIENT}/{os.path.basename(run_dir)}/{os.path.basename(folder)}'


def last_lines(output, count=3):
    return ' | '.join(output.strip().splitlines()[-count:])


def wait_for(condition, what):
    deadline = time.monotonic() + WAIT_TIMEOUT
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.005)
    raise TimeoutError(f'esperou demais por {what}')


def newest_application(run_dir, before):
    folder = os.path.join(run_dir, 'aplicacoes')
    names = set(os.listdir(folder)) - before if os.path.isdir(folder) else set()
    return os.path.join(folder, sorted(names)[-1]) if names else None


def mirror_pieces(folder):
    try:
        with open(os.path.join(folder, 'progresso.json'), encoding='utf-8') as mirror:
            return json.load(mirror)['pieces']
    except (OSError, ValueError, KeyError):
        return []


def blocked_backend(fragment):
    rows = query(
        "SELECT pid FROM pg_catalog.pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE %s",
        f'%{fragment}%',
    )
    return rows[0][0] if rows else None


def crash_before_commit(run_dir, table='enrollments', extra=(), confirmed_first=()):
    """Mata uma aplicação --commit task com os comandos de ``table`` executados e sem COMMIT.

    ``confirmed_first`` lista as tarefas que precisam estar confirmadas antes
    da queda: com workers, as que rodam enquanto ``table`` espera o lock.
    """

    folder_before = set(os.listdir(os.path.join(run_dir, 'aplicacoes')))
    with tempfile.NamedTemporaryFile('w+', suffix='.log', delete=False) as log:
        log_path = log.name
    with open(log_path, 'w', encoding='utf-8') as log:
        process = subprocess.Popen(
            [sys.executable, 'Aplicar.py', run_dir, '--commit', 'task', *extra], cwd=ROOT, stdout=log,
            stderr=subprocess.STDOUT, env=target_env(), start_new_session=True,
        )
    data_lock = connect(autocommit=False)
    control_lock = connect(autocommit=False)
    try:
        folder = wait_for(lambda: newest_application(run_dir, folder_before), 'a pasta da aplicação')
        # The prepare phase committed: TRUNCATE no longer holds enrollments.
        wait_for(lambda: any(piece['file'].startswith('01_') for piece in mirror_pieces(folder)), 'o trecho da preparação')
        data_lock.cursor().execute(f'LOCK TABLE public.{table} IN ACCESS EXCLUSIVE MODE')
        wait_for(lambda: blocked_backend(table), f'a aplicação parar em {table}')
        wanted = set(confirmed_first)
        wait_for(lambda: wanted <= {piece['task'] for piece in mirror_pieces(folder)}, f'as tarefas {sorted(wanted)}')
        control_lock.cursor().execute('LOCK TABLE hermes.aplicacao_trechos IN SHARE MODE')
        data_lock.rollback()
        wait_for(lambda: blocked_backend('INSERT INTO hermes.aplicacao_trechos'), 'o registro do progresso')
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        for (backend,) in query(
            "SELECT pid FROM pg_catalog.pg_stat_activity WHERE wait_event_type = 'Lock' "
            "AND query LIKE 'INSERT INTO hermes.aplicacao_trechos%%'"
        ):
            query('SELECT pg_catalog.pg_terminate_backend(%s)', backend)
    finally:
        data_lock.rollback()
        control_lock.rollback()
        data_lock.close()
        control_lock.close()
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        os.remove(log_path)
    return folder


def conferir(label):
    process = subprocess.run([sys.executable, os.path.join('AcmeEdu', 'conferir.py')], cwd=ROOT,
                             capture_output=True, text=True)
    last = (process.stdout.strip().splitlines() or [''])[-1]
    return Check(f'conferir.py {label}', process.returncode == 0, last)


# ---------------------------------------------------------------------------
# Proof
# ---------------------------------------------------------------------------


def prove(run_dir):
    checks = []

    code, output, single_folder, single_seconds = apply(run_dir)
    checks.append(Check('aplicação single termina em committed', code == 0 and 'Resultado: committed' in output,
                        last_lines(output)))
    reference = photo()

    code, output, task_folder, task_seconds = apply(run_dir, '--commit', 'task')
    rows = piece_rows(application_of(run_dir, task_folder)) if task_folder else []
    report = json.load(open(os.path.join(task_folder, 'relatorio.json'), encoding='utf-8')) if task_folder else {}
    checks.append(Check('aplicação por trecho termina em committed', code == 0 and 'Resultado: committed' in output,
                        last_lines(output)))
    checks.append(Check('por trecho: destino igual ao da referência', not differences(photo(), reference),
                        differences(photo(), reference)))
    total = (report.get('pieces') or {}).get('total')
    checks.append(Check('por trecho: uma linha de controle por trecho, a última marcada',
                        rows and len(rows) == total and [row[3] for row in rows].count(True) == 1,
                        f'{len(rows)} linhas para {total} trechos'))
    tasks = {row[2] for row in rows if row[2]}
    checks.append(Check('por trecho: tarefas da carga viraram trechos',
                        {'courses', 'students', 'teachers', 'subjects', 'classes', 'enrollments'} <= tasks,
                        sorted(tasks)))

    folder = crash_before_commit(run_dir)
    application = application_of(run_dir, folder)
    after_crash = photo()
    confirmed = piece_rows(application)
    checks.append(Check('queda: enrollments voltou e os trechos anteriores ficaram',
                        after_crash['tables']['enrollments'][0] == 0 and after_crash['tables']['classes'][0] > 0,
                        f"enrollments {after_crash['tables']['enrollments'][0]}, "
                        f"classes {after_crash['tables']['classes'][0]}"))
    checks.append(Check('queda: triggers continuam desligadas', after_crash['disabled_triggers'] > 0,
                        after_crash['disabled_triggers']))
    checks.append(Check('queda: o espelho tem os trechos do destino',
                        len(mirror_pieces(folder)) == len(confirmed) > 0,
                        f'espelho {len(mirror_pieces(folder))}, destino {len(confirmed)}'))

    code, output, _, _ = apply(run_dir)
    checks.append(Check('recusa aplicação nova sobre a incompleta, com o comando de retomada',
                        code == 1 and f'--resume {os.path.basename(folder)}' in output and not differences(photo(), after_crash),
                        last_lines(output)))

    copy_dir = run_dir + '-copia'
    shutil.copytree(run_dir, copy_dir)
    with open(os.path.join(copy_dir, 'comandos', '04_finalize_target.sql'), 'a', encoding='utf-8') as artifact:
        artifact.write('-- editado\n')
    code, output, _, _ = apply(copy_dir, '--resume', os.path.basename(folder))
    shutil.rmtree(copy_dir)
    checks.append(Check('recusa retomar com um artefato editado, antes de conectar',
                        code == 1 and '04_finalize_target.sql' in output and not differences(photo(), after_crash),
                        last_lines(output)))

    code, output, _, _ = apply(run_dir, '--resume', os.path.basename(folder))
    resumed = json.load(open(os.path.join(folder, 'relatorio.json'), encoding='utf-8'))
    checks.append(Check('retomada termina em committed', code == 0 and resumed['result'] == 'committed',
                        last_lines(output)))
    # The first attempt was killed: it never recorded its end.
    attempts = [attempt['result'] for attempt in resumed['attempts']]
    checks.append(Check('retomada: duas tentativas', attempts == [None, 'committed'], attempts))
    checks.append(Check('retomada: destino igual ao da referência', not differences(photo(), reference),
                        differences(photo(), reference)))
    checks.append(Check('retomada: contadores iguais aos da aplicação limpa',
                        [entry['executed'] for entry in resumed['files']] == [entry['executed'] for entry in report['files']],
                        [entry['executed'] for entry in resumed['files']]))
    checks.append(conferir('depois da retomada'))

    query('ALTER TABLE public.enrollments ADD CONSTRAINT prova_falha CHECK (id <> 3000) NOT VALID')
    try:
        code, output, failed_folder, _ = apply(run_dir, '--commit', 'task')
    finally:
        query('ALTER TABLE public.enrollments DROP CONSTRAINT IF EXISTS prova_falha')
    checks.append(Check('falha de comando: partial, código 3, aviso de restrições e comando de retomada',
                        code == 3 and 'Resultado: partial' in output and 'restrições do destino podem estar suspensas'
                        in output and 'Para retomar:' in output,
                        last_lines(output, 5)))
    code, output, _, _ = apply(run_dir, '--resume', os.path.basename(failed_folder))
    checks.append(Check('retomada depois de corrigir a causa: destino igual ao da referência',
                        code == 0 and not differences(photo(), reference), last_lines(output)))

    code, output, _, _ = apply(run_dir, '--resume', os.path.basename(failed_folder))
    checks.append(Check('recusa retomar uma aplicação terminada', code == 1 and 'já terminou' in output,
                        last_lines(output)))

    parallel_checks, parallel_seconds = prove_parallel(run_dir, reference)
    checks += parallel_checks
    timing = f'single {single_seconds:.1f} s, task {task_seconds:.1f} s, task com 4 workers {parallel_seconds:.1f} s'
    return checks, timing


def prove_parallel(run_dir, reference):
    checks = []
    code, output, folder, seconds = apply(run_dir, '--commit', 'task', '--workers', '4')
    checks.append(Check('4 workers: termina em committed', code == 0 and 'Resultado: committed' in output,
                        last_lines(output)))
    checks.append(Check('4 workers: destino igual ao da referência, ids seriais incluídos',
                        not differences(photo(), reference), differences(photo(), reference)))
    report = json.load(open(os.path.join(folder, 'relatorio.json'), encoding='utf-8')) if folder else {}
    rows = piece_rows(application_of(run_dir, folder)) if folder else []
    checks.append(Check('4 workers: uma linha de controle por trecho', rows and len(rows) == report['pieces']['total'],
                        f"{len(rows)} linhas"))

    others = ('courses', 'students', 'teachers', 'classes', 'enrollments')
    folder = crash_before_commit(run_dir, table='subjects', extra=('--workers', '4'), confirmed_first=others)
    confirmed = {row[2] for row in piece_rows(application_of(run_dir, folder))}
    after_crash = photo()
    checks.append(Check('queda no grupo: subjects voltou e as tarefas depois dele ficaram',
                        'subjects' not in confirmed and set(others) <= confirmed
                        and after_crash['tables']['subjects'][0] == 0 and after_crash['tables']['enrollments'][0] > 0,
                        f'confirmadas {sorted(task for task in confirmed if task)}'))

    code, output, _, _ = apply(run_dir, '--resume', os.path.basename(folder), '--workers', '4')
    resumed = json.load(open(os.path.join(folder, 'relatorio.json'), encoding='utf-8'))
    checks.append(Check('queda no grupo: retomada com 4 workers termina em committed',
                        code == 0 and resumed['result'] == 'committed', last_lines(output)))
    checks.append(Check('queda no grupo: destino igual ao da referência', not differences(photo(), reference),
                        differences(photo(), reference)))
    checks.append(Check('queda no grupo: contadores iguais aos da aplicação limpa',
                        [entry['executed'] for entry in resumed['files']] == [entry['executed'] for entry in report['files']],
                        [entry['executed'] for entry in resumed['files']]))
    checks.append(conferir('depois da retomada com 4 workers'))
    return checks, seconds


def main(argv=None):
    parser = argparse.ArgumentParser(description='Prova de ponta a ponta da aplicação por trechos com a AcmeEdu.')
    parser.add_argument('--manter', action='store_true', help='mantém a pasta criada em runs/AcmeEdu')
    args = parser.parse_args(argv)

    print('Apagando o schema hermes do destino', flush=True)
    query('DROP SCHEMA IF EXISTS hermes CASCADE')
    print('Gerando a execução', flush=True)
    code, output, run_dir = migrate()
    if code != 0 or run_dir is None:
        print('[ERRO] A geração falhou:\n' + output)
        return 1

    print('Aplicando, derrubando e retomando', flush=True)
    checks, timing = prove(run_dir)

    width = max(len(check.name) for check in checks)
    print()
    for check in checks:
        status = 'ok    ' if check.ok else 'FALHOU'
        detail = f'  {check.detail}' if check.detail and not check.ok else ''
        print(f'{status} {check.name:<{width}}{detail}')
    failed = [check for check in checks if not check.ok]
    print(f'\n{len(checks) - len(failed)} de {len(checks)} verificações passaram. Tempo de aplicação: {timing}.')

    if not failed and not args.manter:
        shutil.rmtree(run_dir, ignore_errors=True)
    elif failed:
        print(f'Pasta mantida para conferência: {os.path.basename(run_dir)}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
