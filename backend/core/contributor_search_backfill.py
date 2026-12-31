"""Resume the initial public search projection after mt141. Run from backend."""
import argparse
import asyncio
from sqlalchemy import text


async def backfill(db, label, after=0, batch=10000, *, dry_run=False):
    if label == 'availability':
        from core.contributor_availability_backfill import backfill as availability_backfill
        async with db.begin():
            return await availability_backfill(db, after=after, limit=batch, dry_run=dry_run)
    if label == 'tabs':
        async with db.begin():
            last = await db.scalar(text('SELECT backfill_contributor_tabs(:after,:batch)'),
                                   {'after':after,'batch':batch})
            return last, None
    source = {'work': 'catalogue_entities', 'credit': 'catalogue_credits'}[label]
    key = label + '_id'
    predicate = "AND kind IN ('movie','series')" if label == 'work' else ''
    # Acquire source locks first so each insert sees the newest committed
    # version. Writers after that point maintain the projection themselves.
    async with db.begin():
        last = await db.scalar(text(f"""SELECT max(id) FROM (
            SELECT id FROM {source} WHERE id > :after {predicate}
            ORDER BY id LIMIT :batch FOR SHARE
        ) locked"""), {'after': after, 'batch': batch})
        if last is None:
            return None, 0
        inserted = await db.execute(text(f"""INSERT INTO contributor_search_{label}
            SELECT * FROM searchable_{label}_facts WHERE {key} > :after AND {key} <= :last
            ON CONFLICT ({key}) DO NOTHING"""), {'after': after, 'last': last})
        return last, inserted.rowcount


async def run(args):
    from db import AsyncSessionLocal, engine
    try:
        for label in ([args.only] if args.only else ['work', 'credit']):
            after, total, steps = args.after, 0, 0
            metric = 'examined' if label == 'availability' else 'inserted'
            batch = min(args.batch, 500) if label == 'availability' else args.batch
            async with AsyncSessionLocal() as db:
                while True:
                    last, count = await backfill(db, label, after, batch, dry_run=args.dry_run)
                    if last is None:
                        break
                    after, total, steps = last, total + (count or 0), steps + 1
                    if steps % 20 == 0:
                        print(label, 'after', after, *([metric, total] if label!='tabs' else []), flush=True)
                    await asyncio.sleep(.02)
                print(label, 'complete', after, *([metric, total] if label!='tabs' else []), flush=True)
    finally:
        await engine.dispose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--only', choices=('credit', 'work', 'tabs', 'availability'))
    parser.add_argument('--after', type=int, default=0)
    parser.add_argument('--batch', type=int, default=10000)
    parser.add_argument('--dry-run', action='store_true', help='Read availability candidates without writing')
    args = parser.parse_args()
    if args.dry_run and args.only != 'availability':
        parser.error('--dry-run requires --only availability')
    if not 1 <= args.batch <= 25000 or args.after < 0 or (args.after and not args.only):
        parser.error('Use a batch of 1–25000 and specify --only when resuming.')
    asyncio.run(run(args))
