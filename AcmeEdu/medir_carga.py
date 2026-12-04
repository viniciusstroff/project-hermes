"""Mede a carga da AcmeEdu com INSERT e com COPY e confere que as duas chegam ao mesmo destino.

Uso, dentro de um container na rede hermes-net, com a V1 e a V2 da AcmeEdu no
ar e o AcmeEdu/.env apontando para elas:

    python3 AcmeEdu/medir_carga.py [--rodadas N] [--minimos 2,3,5]

Para cada modo (insert e copy com cada mínimo de linhas por bloco), o script
gera a AcmeEdu, aplica com o Aplicar.py e lê no relatorio.json a duração da
fase 03 e os comandos executados. Depois de cada aplicação ele tira a foto
da V2 do provar_aplicacao.py (contagem e md5 de cada tabela, sequences e
triggers desligadas) e compara com a da primeira aplicação com insert. No
fim, o conferir.py roda sobre a última carga com copy.

O modo de carga vem do TARGET_LOAD, que só é lido do AcmeEdu/.env: o script
acrescenta a chave numa cópia do arquivo durante cada geração e devolve o
original no fim, mesmo numa falha. O mínimo de linhas vai para a geração
pela constante COPY_MIN_ROWS do core.adapters.postgres_copy.
"""

import argparse
import json
import os
import re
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
LOAD = '03_load_transformed_data.sql'
GENERATE = (
    'import sys\n'
    'import core.adapters.postgres_copy as copy\n'
    'copy.COPY_MIN_ROWS = int(sys.argv[1])\n'
    'import Migracao\n'
    "sys.exit(Migracao.main(['AcmeEdu']))\n"
)


def generate(load, min_rows):
    """Gera a AcmeEdu com o TARGET_LOAD e o mínimo pedidos; devolve a pasta e a duração."""

    with open(ENV, encoding='utf-8') as env_file:
        original = env_file.read()
    lines = [line for line in original.splitlines() if not line.startswith('TARGET_LOAD=')]
    try:
        with open(ENV, 'w', encoding='utf-8') as env_file:
            env_file.write('\n'.join([*lines, f'TARGET_LOAD={load}']) + '\n')
        started = time.monotonic()
        process = subprocess.run(
            [sys.executable, '-c', GENERATE, str(min_rows)], cwd=ROOT, capture_output=True, text=True,
        )
        seconds = time.monotonic() - started
    finally:
        with open(ENV, 'w', encoding='utf-8') as env_file:
            env_file.write(original)
    output = process.stdout + process.stderr
    match = re.search(r'Artefatos da execução: (\S+)', output)
    if process.returncode != 0 or match is None:
        raise RuntimeError(f'a geração com {load} falhou:\n{output}')
    return match.group(1), seconds


def commands_of(run_dir):
    with open(os.path.join(run_dir, 'comandos', LOAD), encoding='utf-8') as artifact:
        text = artifact.read()
    return {
        'insert': len(re.findall(r'^INSERT INTO ', text, re.M)),
        'copy': len(re.findall(r'^COPY ', text, re.M)),
        'bytes': len(text.encode('utf-8')),
    }


def measure(label, load, min_rows, rounds, reference, created, apply_args=()):
    durations, generations, executed, same = [], [], set(), True
    commands = None
    for _ in range(rounds):
        run_dir, generation = generate(load, min_rows)
        created.append(run_dir)
        code, output, folder, _ = apply(run_dir, *apply_args)
        if code != 0 or folder is None:
            raise RuntimeError(f'a aplicação de {label} falhou:\n{output}')
        with open(os.path.join(folder, 'relatorio.json'), encoding='utf-8') as report_file:
            report = json.load(report_file)
        phase = next(entry for entry in report['files'] if entry['file'] == LOAD)
        durations.append(phase['duration_seconds'])
        generations.append(generation)
        executed.add(phase['executed'])
        found = photo()
        if reference[0] is None:
            reference[0] = found
        same = same and not differences(found, reference[0])
        commands = commands_of(run_dir)
    return {
        'modo': label, 'fase 03 (mediana, s)': statistics.median(durations), 'fase 03 (todas, s)': durations,
        'geração (mediana, s)': round(statistics.median(generations), 2), 'executados': sorted(executed),
        'comandos no 03': commands, 'destino igual ao do insert': same,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description='Mede a carga da AcmeEdu com INSERT e com COPY.')
    parser.add_argument('--rodadas', type=int, default=3)
    parser.add_argument('--minimos', default='2,3,5', help='mínimos de linhas por bloco COPY, separados por vírgula')
    parser.add_argument('--manter', action='store_true', help='mantém as pastas criadas em runs/AcmeEdu')
    parser.add_argument('--workers', type=int, default=0,
                        help='aplica com --commit task e N workers; sem a opção, numa transação só')
    args = parser.parse_args(argv)
    apply_args = ('--commit', 'task', '--workers', str(args.workers)) if args.workers else ()

    reference = [None]
    created = []
    results = []
    try:
        print('Medindo insert', flush=True)
        results.append(measure('insert', 'insert', 3, args.rodadas, reference, created, apply_args))
        for min_rows in (int(value) for value in args.minimos.split(',')):
            print(f'Medindo copy com mínimo {min_rows}', flush=True)
            results.append(measure(f'copy, mínimo {min_rows}', 'copy', min_rows, args.rodadas, reference, created,
                                   apply_args))
        check = conferir('depois da carga com copy')
    finally:
        if not args.manter:
            for run_dir in created:
                shutil.rmtree(run_dir, ignore_errors=True)

    print()
    for result in results:
        print(json.dumps(result, ensure_ascii=False))
    print(f"{'ok' if check.ok else 'FALHOU'} {check.name}: {check.detail}")
    ok = check.ok and all(result['destino igual ao do insert'] for result in results)
    ok = ok and len({tuple(result['executados']) for result in results}) == 1
    print('Destinos e contadores iguais em todos os modos.' if ok else 'Os modos divergiram: veja acima.')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
