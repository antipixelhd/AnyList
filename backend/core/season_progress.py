"""Aggregate-only progress for the private mirror dashboard."""

import json
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import text


# Read membership and archive headers once per pass, never the large episode payloads.
TOTALS = text("""
WITH targets AS (
    SELECT s.external_id || ':' || (item->>'season_number') AS key, item->>'id' AS native
    FROM catalogue_metadata_snapshots s
    LEFT JOIN catalogue_metadata_snapshots i ON i.provider='tmdb'
      AND i.kind='episode_season_index' AND i.external_id=s.external_id
      AND (s.fetched_at IS NULL OR i.fetched_at >= s.fetched_at)
    CROSS JOIN LATERAL jsonb_array_elements(coalesce(i.payload->'seasons',s.payload->'seasons')) item
    WHERE s.provider='tmdb' AND s.kind='series' AND s.entity_id IS NOT NULL
      AND s.payload->>'adult'='false' AND coalesce(i.payload->>'adult','false')='false'
)
SELECT count(*), count(a.id), coalesce(sum((a.coverage->>'episodes')::int),0)
FROM targets t LEFT JOIN catalogue_metadata_snapshots a
ON a.provider='tmdb' AND a.kind='episode_season'
AND a.external_id=t.key AND a.coverage->>'id'=t.native
""")


class SeasonProgress:
    def __init__(self, path):
        self.path = Path(path)
        self.target = self.saved = self.episodes = 0
        self.last = 0
        self.samples = deque()

    async def reconcile(self, sessions):
        async with sessions() as db:
            # JSON predicates severely underestimate membership on the mirror.
            # Avoid a quadratic scan of archived seasons for each candidate.
            await db.execute(text('SET LOCAL enable_nestloop = off'))
            self.target, self.saved, self.episodes = (await db.execute(TOTALS)).one()
        self.samples.clear()
        self.samples.append((time.monotonic(), self.saved))

    def committed(self, records, failed):
        self.saved += len(records)
        self.episodes += sum(record['coverage']['episodes'] for record in records)
        self.emit('scanning', failed)

    def emit(self, phase, failed=0, *, force=False):
        if not force and time.monotonic() - self.last < 15:
            return
        pending = max(0, self.target - self.saved)
        if phase == 'complete' and pending:
            phase = 'paused'
        now = time.monotonic()
        self.samples.append((now, self.saved))
        while len(self.samples) > 2 and self.samples[1][0] <= now - 60:
            self.samples.popleft()
        start, saved = self.samples[0]
        rate = (self.saved - saved) / max(1, now - start) if phase == 'scanning' else 0
        report = dict(phase=phase, updated_at=datetime.now(timezone.utc).isoformat(),
                      target=self.target, staged=self.saved, available=self.saved, pending=pending,
                      episodes=self.episodes, deferred=failed, rate_per_sec=round(rate, 1))
        temp = self.path.with_suffix('.tmp')
        temp.write_text(json.dumps(report), encoding='utf-8')
        temp.replace(self.path)
        self.last = time.monotonic()

