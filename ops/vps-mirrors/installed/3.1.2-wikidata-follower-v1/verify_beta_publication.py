import asyncio
import ipaddress
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit


def beta_only():
    url=urlsplit(os.environ['DATABASE_URL'])
    host=url.hostname
    if not host or (host!='localhost' and not ipaddress.ip_address(host).is_loopback):
        raise ValueError('Unexpected database host')
    if not re.fullmatch(r'[A-Za-z0-9_]*beta[A-Za-z0-9_]*',url.path.lstrip('/')):
        raise ValueError('Unexpected database name')


async def run():
    beta_only()
    from core.game_browse_sources import GameBrowseSources
    from core.game_credit_sources import GameCreditSources
    from core.game_mapping_import import refresh_cached_wikidata
    from core.game_mapping_index import lookup
    from core.game_work import Priority, work_context
    from db import AsyncSessionLocal, engine
    journal=Path(__file__).with_name('observations.sqlite3')
    with sqlite3.connect(journal.as_uri()+'?mode=ro',uri=True) as db:
        ids=[row[0] for row in db.execute('SELECT qid FROM item ORDER BY qid LIMIT 51')]
    if not 1<=len(ids)<=50 or not all(re.fullmatch(r'Q[1-9][0-9]*',qid) for qid in ids):
        raise ValueError('Unexpected scoped smoke cohort')
    try:
        # The existing adapter retains the scoped observation and uses beta's provider admission.
        with work_context(Priority.RETRY,'mirror-maintenance'):
            evidence=await GameCreditSources(GameBrowseSources(AsyncSessionLocal)).entities(ids)
        if evidence['stale'] or set(evidence['data']['entities'])!=set(ids):
            raise ValueError('Incomplete scoped observation')
        fetched=datetime.fromisoformat(evidence['fetched_at'])
        if fetched.tzinfo is None:
            fetched=fetched.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc)-fetched>=timedelta(days=2):
            raise ValueError('Observation still outside the default lookup window')
        published=await refresh_cached_wikidata(AsyncSessionLocal)
        ready=await lookup(AsyncSessionLocal,'wikidata',natives=ids)
        if len(ready)!=len(ids):
            raise ValueError('Scoped references not all available through normal lookup')
        print(json.dumps(dict(observed=len(ids),lookup_verified=len(ready),publication_skipped=published.get('skipped',False))))
    finally:
        await engine.dispose()


if __name__=='__main__':
    try:asyncio.run(run())
    except Exception as failure:
        print('Scoped Wikidata validation stopped: '+type(failure).__name__)
        raise SystemExit(1) from None
