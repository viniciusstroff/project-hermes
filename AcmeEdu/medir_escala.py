"""Mede a geração e a aplicação da AcmeEdu escalada em cada modo de carga e de aplicação.

Uso, dentro de um container na rede hermes-net, depois do escalar.py:

    python3 AcmeEdu/medir_escala.py [--modos ...]

Durante a medição, o AcmeEdu/.env aponta para acmeedu_v1_grande e
acmeedu_v2_grande; o arquivo original volta no fim, mesmo numa falha. O
script:

1. gera a migração com TARGET_LOAD=insert e com TARGET_LOAD=copy, e de novo
   com insert e 4 workers na geração, anotando a duração e o tamanho da
   fase 03;
2. aplica a geração de cada modo de carga numa transação só, com
   --commit task e com --commit task e 4 workers, lendo no relatorio.json a
   duração de cada fase e medindo o tempo de CPU do processo de aplicação.
   Com --rodadas N, as seis configurações rodam intercaladas N vezes, e o
   resumo traz mediana, mínimo e máximo: com a máquina dividida com outros
   trabalhos, o mínimo é a estimativa menos afetada;
3. compara a foto da V2 (contagem e md5 de cada tabela, sem colunas com
   DEFAULT now(), sequences e triggers desligadas) de cada aplicação com a da
   primeira, e roda o conferir.py no fim.

Cada resultado sai numa linha JSON, à medida que fica pronto.
"""

import argparse
import contextlib
import json
import os
import re
import resource
import shutil
import statistics
import subprocess
import sys
import time

_clientdir = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(_clientdir)
sys.path.insert(0, _clientdir)
sys.path.insert(0, ROOT)

from provar_aplicacao import apply, conferir, differences, photo  # noqa: E402

ENV = os.path.join(_clientdir, '.env')
GRANDE = {'SOURCE_V1_NAME': 'acmeedu_v1_grande', 'TARGET_NAME': 'acmeedu_v2_grande'}
LOAD = '03_load_transformed_data.sql'
APPLICATIONS = (
    ('transação única', ()),
    ('commit task, 1 worker', ('--commit', 'task')),
    ('commit task, 4 workers', ('--commit', 'task', '--workers', '4')),
)


@contextlib.contextmanager
def client_env(**keys):
    """O AcmeEdu/.env com as chaves trocadas; o original volta no fim."""

    with open(ENV, encoding='utf-8') as env_file:
        original = env_file.read()
    lines = [line for line in original.splitlines() if line.split('=', 1)[0] not in keys]
    try:
        with open(ENV, 'w', encoding='utf-8') as env_file:
            env_file.write('\n'.join([*lines, *(f'{key}={value}' for key, value in keys.items())]) + '\n')
        yield
    finally:
        with open(ENV, 'w', encoding='utf-8') as env_file:
            env_file.write(original)


def emit(result: dict):
    print(json.dumps(result, ensure_ascii=False), flush=True)


def generate(load: str, workers: int = 1):
    with client_env(**GRANDE, TARGET_LOAD=load):
        started = time.monotonic()
        process = subprocess.run(
            [sys.executable, 'Migracao.py', 'AcmeEdu', '--workers', str(workers)], cwd=ROOT, capture_output=True,
            text=True,
        )
        seconds = time.monotonic() - started
    output = process.stdout + process.stderr
    match = re.search(r'Artefatos da execução: (\S+)', output)
    if process.returncode != 0 or match is None:
        raise RuntimeError(f'a geração com {load} falhou:\n{output[-3000:]}')
    run_dir = match.group(1)
    with open(os.path.join(run_dir, 'comandos', LOAD), encoding='utf-8') as artifact:
        text = artifact.read()
    emit({
        'etapa': 'geração', 'carga': load, 'workers': workers, 'segundos': round(seconds, 1),
        'fase 03': {
            'INSERT': len(re.findall(r'^INSERT INTO ', text, re.M)),
            'blocos COPY': len(re.findall(r'^COPY ', text, re.M)),
            'MB': round(len(text.encode('utf-8')) / 1e6, 1),
        },
    })
    return run_dir


def measure_application(run_dir, load, label, args, reference):
    with client_env(**GRANDE):
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        code, output, folder, seconds = apply(run_dir, *args)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        if code != 0 or folder is None:
            raise RuntimeError(f'a aplicação {label} com {load} falhou:\n{output[-3000:]}')
        with open(os.path.join(folder, 'relatorio.json'), encoding='utf-8') as report_file:
            report = json.load(report_file)
        found = photo()
    if reference[0] is None:
        reference[0] = found
    phases = {entry['file'][:2]: entry['duration_seconds'] for entry in report['files']}
    result = {
        'etapa': 'aplicação', 'carga': load, 'modo': label, 'segundos': round(seconds, 1),
        'fase 03 (s)': phases.get('03'), 'fases (s)': phases,
        'cpu do processo (s)': round((after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime), 1),
        'executados no 03': next(entry['executed'] for entry in report['files'] if entry['file'] == LOAD),
        'destino igual': not differences(found, reference[0]),
    }
    emit(result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='Mede a AcmeEdu escalada em cada modo.')
    parser.add_argument('--manter', action='store_true', help='mantém as pastas criadas em runs/AcmeEdu')
    parser.add_argument('--sem-geracao-paralela', action='store_true', help='pula a geração com 4 workers')
    parser.add_argument('--rodadas', type=int, default=1, help='vezes que cada aplicação roda, intercaladas')
    args = parser.parse_args(argv)

    created = []
    reference = [None]
    try:
        runs = {}
        for load in ('insert', 'copy'):
            runs[load] = generate(load)
            created.append(runs[load])
        if not args.sem_geracao_paralela:
            created.append(generate('insert', workers=4))
        results = {}
        for _ in range(args.rodadas):
            for load, run_dir in runs.items():
                for label, apply_args in APPLICATIONS:
                    result = measure_application(run_dir, load, label, apply_args, reference)
                    results.setdefault((load, label), []).append(result)
        for (load, label), measured in results.items():
            durations = [result['fase 03 (s)'] for result in measured]
            emit({
                'etapa': 'resumo', 'carga': load, 'modo': label, 'rodadas': len(measured),
                'fase 03 mediana (s)': round(statistics.median(durations), 1),
                'fase 03 mínimo (s)': round(min(durations), 1), 'fase 03 máximo (s)': round(max(durations), 1),
                'cpu mediana (s)': round(statistics.median(result['cpu do processo (s)'] for result in measured), 1),
                'destino igual em todas': all(result['destino igual'] for result in measured),
            })
        with client_env(**GRANDE):
            check = conferir('na base escalada')
        emit({'etapa': 'conferência', 'ok': check.ok, 'resultado': check.detail})
    finally:
        if not args.manter:
            for run_dir in created:
                shutil.rmtree(run_dir, ignore_errors=True)
    return 0 if check.ok else 1


if __name__ == '__main__':
    sys.exit(main())
