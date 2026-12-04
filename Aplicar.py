"""
Aplica no banco de destino os artefatos de uma execução gerada pelo Migracao.py.

Uso:
    python3 Aplicar.py <run_dir> [--dry-run] [--on-error stop|continue]
                       [--commit single|phase|task] [--resume PASTA] [--discard-incomplete] [--workers N]

Exemplos:
    python3 Aplicar.py runs/Acme/20261124-153000 --dry-run
    python3 Aplicar.py runs/Acme/20261124-153000
    python3 Aplicar.py runs/Acme/20261124-153000 --commit task
    python3 Aplicar.py runs/Acme/20261124-153000 --resume 20261124-160000-apply
    python3 Aplicar.py runs/Acme/20261124-153000 --commit task --workers 4

O adapter de destino vem do manifest.json da execução. A conexão vem das
variáveis TARGET_*, com os mesmos nomes do .env do cliente: TARGET_HOST,
TARGET_PORT, TARGET_NAME, TARGET_USER e TARGET_PASS no PostgreSQL.

Com --commit phase ou task, cada artefato ou trecho fica no destino quando
é confirmado, com o progresso gravado no schema hermes do destino. Uma
falha deixa a carga pela metade, e --resume continua do primeiro trecho
que não foi confirmado. Com --workers maior que 1, os trechos de tarefa que
não gravam as mesmas tabelas rodam ao mesmo tempo, cada um na sua conexão.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from core.apply import APPLY, CONTINUE, DRY_RUN, STOP
from core.apply.cli import run_application
from core.apply.execution import COMMIT_UNITS, PHASE, SINGLE, TASK
from core.connections import target_connection


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog='Aplicar.py',
        description='Aplica os artefatos de comandos/ de uma execução no destino.',
    )
    parser.add_argument('run_dir', help='pasta da execução, por exemplo runs/Acme/20261124-153000')
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='executa tudo e termina em ROLLBACK, sem alterar o destino',
    )
    parser.add_argument(
        '--on-error',
        choices=(STOP, CONTINUE),
        help=f'{STOP} desfaz tudo no primeiro erro (padrão do apply); '
             f'{CONTINUE} registra o erro e segue (padrão do dry run quando o destino tem savepoint)',
    )
    parser.add_argument(
        '--commit',
        choices=COMMIT_UNITS,
        help=f'{SINGLE} faz tudo numa transação (padrão); {PHASE} confirma cada artefato; '
             f'{TASK} confirma cada trecho do checkpoint da geração',
    )
    parser.add_argument(
        '--resume',
        metavar='PASTA',
        help='retoma a aplicação de aplicacoes/PASTA do primeiro trecho que não foi confirmado',
    )
    parser.add_argument(
        '--discard-incomplete',
        action='store_true',
        help='descarta uma aplicação por trechos que não terminou no destino, em vez de recusar',
    )
    parser.add_argument(
        '--workers',
        type=int,
        default=1,
        metavar='N',
        help=f'trechos de tarefa aplicados ao mesmo tempo, cada um na sua conexão (padrão 1); exige --commit {TASK}',
    )
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error('--workers precisa ser 1 ou mais')
    if args.workers > 1 and args.dry_run:
        parser.error('--workers maior que 1 não vale no dry run, que roda numa transação')
    if args.workers > 1 and args.commit != TASK and not args.resume:
        parser.error(f'--workers maior que 1 exige --commit {TASK}')
    if args.dry_run and args.commit not in (None, SINGLE):
        parser.error(f'--dry-run termina em ROLLBACK e só aceita --commit {SINGLE}')
    if args.dry_run and args.resume:
        parser.error('--resume retoma um apply: o dry run não deixa trechos no destino')
    if args.resume and args.discard_incomplete:
        parser.error('--discard-incomplete não combina com --resume: a retomada continua a aplicação incompleta')
    return args


def main(argv=None, environ=None) -> int:
    args = parse_args(argv)
    mode = DRY_RUN if args.dry_run else APPLY
    config = target_connection(os.environ if environ is None else environ)
    return run_application(
        args.run_dir, config, mode, args.on_error,
        commit=args.commit, resume=args.resume, discard_incomplete=args.discard_incomplete, workers=args.workers,
    )


if __name__ == '__main__':
    sys.exit(main())
