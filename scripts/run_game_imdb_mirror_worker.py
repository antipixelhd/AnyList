"""Run a lease-safe IMDb mapper process, with optional local IGDB mirror acceleration."""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

_workers = max(1, int(os.environ.get('GAME_IMDB_WORKERS', '4')))
os.environ.setdefault('DATABASE_POOL_SIZE', str(min(6, _workers + 2)))
os.environ.setdefault('DATABASE_POOL_OVERFLOW', '2')
os.environ.setdefault('GAME_IMDB_LOCAL_INDEX_FIRST', '1')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from core.game_imdb_enrichment import GameIMDbEnrichment
from db import AsyncSessionLocal, engine


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--igdb-mirror',
        default=os.environ.get('GAME_IMDB_IGDB_MIRROR_PATH', ''),
        help='Optional path to a complete local IGDB SQLite mirror for bulk mapping pass',
    )
    parser.add_argument(
        '--direction',
        choices=('imdb', 'igdb'),
        default=os.environ.get('GAME_IMDB_DIRECTION', 'imdb'),
        help='Authoritative IMDb-first pass (default, faster & higher recall) or legacy IGDB-first pass',
    )
    parser.add_argument(
        '--reserved',
        action='store_true',
        default=os.environ.get('GAME_IMDB_RESERVED') == '1',
        help='Submissive background mode: lower OS priority, smaller batches, yields to foreground users',
    )
    parser.add_argument(
        '--corroborate-steam',
        action='store_true',
        help='Run local-IGDB + local-principals Steam Store corroboration pass and settle non-Steam unresolved on demand',
    )
    parser.add_argument(
        '--once',
        action='store_true',
        help='Exit after completing the local mirror pass instead of continuing into live queue ticks',
    )
    parser.add_argument('--reconcile-only', action='store_true',
                        help='Repair existing gaps from local evidence without queueing live work')
    parser.add_argument('--confirm-no-igdb', metavar='ttID', action='append', default=[],
                        help='Reviewed IMDb ID with no IGDB release. Requires fresh complete empty searches')
    parser.add_argument('--bind-batch-size', type=int, default=250)
    parser.add_argument('--outcome-batch-size', type=int, default=2000)
    parser.add_argument('--concurrency', type=int, default=4)
    args = parser.parse_args()

    if args.confirm_no_igdb and not args.reconcile_only:
        parser.error('--confirm-no-igdb requires --reconcile-only')
    if args.reconcile_only and (not args.igdb_mirror or args.direction != 'imdb' or args.corroborate_steam):
        parser.error('--reconcile-only requires an IMDb-first local mirror pass')

    if args.reserved and hasattr(os, 'nice'):
        try:
            os.nice(15)
        except OSError:
            pass

    try:
        if args.igdb_mirror:
            from core.game_imdb_local_mirror import (
                run_imdb_first_pass,
                run_local_mirror_pass,
                run_steam_corroboration_pass,
            )

            async def report(progress):
                print(json.dumps({'phase': 'mirror_pass', **progress}), flush=True)

            bind_size = min(100, args.bind_batch_size) if args.reserved else args.bind_batch_size
            outcome_size = min(500, args.outcome_batch_size) if args.reserved else args.outcome_batch_size
            if args.corroborate_steam:
                summary = await run_steam_corroboration_pass(
                    AsyncSessionLocal,
                    args.igdb_mirror,
                    bind_batch_size=max(25, min(50, bind_size)),
                    outcome_batch_size=max(100, outcome_size),
                    concurrency=max(1, args.concurrency),
                    on_progress=report,
                )
            elif args.direction == 'imdb':
                summary = await run_imdb_first_pass(
                    AsyncSessionLocal,
                    args.igdb_mirror,
                    bind_batch_size=max(25, bind_size),
                    outcome_batch_size=max(100, outcome_size),
                    reserved=args.reserved,
                    reconcile_only=args.reconcile_only,
                    confirmed_missing=frozenset(args.confirm_no_igdb),
                    yield_seconds=0.15 if args.reserved else 0.0,
                    on_progress=report,
                )
            else:
                summary = await run_local_mirror_pass(
                    AsyncSessionLocal,
                    args.igdb_mirror,
                    bind_batch_size=max(25, bind_size),
                    outcome_batch_size=max(100, outcome_size),
                    on_progress=report,
                )
            print(json.dumps({'phase': 'mirror_pass_complete', **summary}), flush=True)
            if args.once or args.reconcile_only:
                return

        service = GameIMDbEnrichment(
            AsyncSessionLocal,
            page_budget=max(1, int(os.environ.get('GAME_IMDB_PAGE_BUDGET', '1'))),
            mapping_only=os.environ.get('GAME_IMDB_MAPPING_ONLY', '1') == '1',
        )
        while True:
            worked = await service.tick()
            if not worked:
                await asyncio.sleep(float(os.environ.get('GAME_IMDB_IDLE_SLEEP', '2')))
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
