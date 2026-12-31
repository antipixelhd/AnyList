"""Reconcile local contributor flags without certifying absent provider credits."""

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert

from core import contributor_evidence as evidence
from core.contributor_availability import TAB_FACTS, TAB_INDEX, TAB_SNAPSHOT, STUDIO_TAB_SNAPSHOT
from models.catalogue import ContributorSearch, MetadataSnapshot


async def backfill(db, *, after=0, limit=500, dry_run=False):
    """Reuse the ingestion view, including canonical members and active credits."""
    summaries = select(ContributorSearch).where(
        ContributorSearch.entity_id > after,
        ContributorSearch.kind.in_(("person", "organization")),
    ).order_by(ContributorSearch.entity_id).limit(limit)
    # Serialize with the existing ingestion projection, only for this batch.
    if not dry_run:
        summaries = summaries.with_for_update()
    rows = list(await db.scalars(summaries))
    if not rows:
        return None, 0
    ids = [row.entity_id for row in rows]
    local = {row.entity_id: row for row in (await db.execute(
        select(TAB_FACTS).where(TAB_FACTS.c.entity_id.in_(ids)))).mappings()}
    if dry_run:
        return ids[-1], len(local)
    index = insert(TAB_INDEX).values([dict(row) for row in local.values()])
    fields = [name for name in TAB_INDEX.c.keys() if name != "entity_id"]
    await db.execute(index.on_conflict_do_update(index_elements=["entity_id"], set_={
        field: index.excluded[field] for field in fields
    }, where=or_(*(TAB_INDEX.c[field] != index.excluded[field] for field in fields))))
    writes = []
    for summary in rows:
        flags = local[summary.entity_id]
        studio = summary.kind == "organization"
        states = ({"studio.movie": flags.movie, "studio.series": flags.series,
                   "studio.game": summary.game_work_count} if studio else {
            "actor.movie": flags.movie, "actor.series": flags.series,
            "staff.movie": flags.staff_movie, "staff.series": flags.staff_series,
            "actor.game": summary.game_actor_count, "staff.game": summary.game_staff_count,
        })
        # A local miss proves nothing about source completeness. Current
        # provider negatives are composed separately at read time.
        writes.append(dict(provider="anylist", kind=STUDIO_TAB_SNAPSHOT if studio else TAB_SNAPSHOT,
            external_id=f"catalogue:{summary.entity_id}" if studio else str(summary.entity_id),
            entity_id=summary.entity_id,
            payload={key: "available" if present else "unknown" for key, present in states.items()},
            coverage={"availability_backfill": 2, "screen": False, "games": False}, fetched_at=evidence.now()))
    statement = insert(MetadataSnapshot)
    await db.execute(statement.on_conflict_do_update(constraint="uq_catalogue_snapshot", set_={
        "payload": statement.excluded.payload,
        "coverage": MetadataSnapshot.coverage.op("||")(statement.excluded.coverage),
        "fetched_at": statement.excluded.fetched_at,
    }, where=or_(MetadataSnapshot.payload.is_distinct_from(statement.excluded.payload),
                 MetadataSnapshot.coverage["availability_backfill"].astext.is_distinct_from("2"))), writes)
    return ids[-1], len(writes)
