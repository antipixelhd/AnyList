"""Select stable in-scope TMDB identities from the existing typed feed and inventory."""
import json
from pathlib import Path
import sqlite3

root=Path(__file__).resolve().parent
with sqlite3.connect((root/'typed-changes.sqlite3').as_uri()+'?mode=ro',uri=True) as db:
    db.execute('ATTACH DATABASE ? AS inventory',((root/'2026-12-10/inventory.sqlite3').as_uri()+'?mode=ro',))
    db.execute('ATTACH DATABASE ? AS details',((root/'authorized-details.sqlite3').as_uri()+'?mode=ro',))
    rows=[]
    for kind in ('movie','series'):
        sample=db.execute('''SELECT DISTINCT p.kind,p.id FROM pending p
            JOIN inventory.inventory i ON CASE p.kind WHEN 'series' THEN 'tv_series' ELSE p.kind END=i.media_type AND p.id=i.native
            LEFT JOIN details.detail d ON p.kind=d.kind AND d.native=p.id
            WHERE p.kind=? AND d.native IS NULL AND (i.adult IS NULL OR i.adult=0)
            ORDER BY p.id LIMIT 12''',(kind,)).fetchall()
        if len(sample)!=12:
            raise ValueError('Missing complete typed pilot selection')
        rows.extend(sample)
    print(json.dumps(rows))
