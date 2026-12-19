"""Backfill explicit contributor tab availability, including verified empties."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from core import contributor_evidence as evidence
from core.contributor_availability import TAB_SNAPSHOT, STUDIO_TAB_SNAPSHOT
from core.credit_roles import work_credit
from models.catalogue import CatalogueCredit, CatalogueEntity, ContributorSearch, MetadataSnapshot


def _screen_states(kind, rows):
    roles = ("studio",) if kind == "organization" else ("actor", "staff")
    found = {role: {"movie": False, "series": False} for role in roles}
    for row in rows:
        label = (row.role_label or row.role or "").strip()
        if kind == "organization":
            selected, target = row.role == "producer", "studio"
        else:
            acting = row.role == "actor" or label.casefold() in {
                "actor", "acting", "voice actor", "voice acting", "guest star", "gueststar", "self"
            }
            selected, target = work_credit(label, row.character_label if acting else None), ("actor" if acting else "staff")
        if selected and row.kind in ("movie", "series"):
            found[target][row.kind] = True
    return {role: {domain: ("available" if present else "empty") for domain, present in domains.items()}
            for role, domains in found.items()}


def _game_states(kind, summary):
    if kind == "organization":
        return {"studio": {"game": "available" if summary.game_work_count else "empty"}}
    return {
        "actor": {"game": "available" if summary.game_actor_count else "empty"},
        "staff": {"game": "available" if summary.game_staff_count else "empty"},
    }


async def backfill(db, *, after=0, limit=500):
    """Materialize one bounded batch and return ``(last_id, written)``."""
    summaries = list((await db.scalars(select(ContributorSearch).where(
        ContributorSearch.entity_id > after,
        ContributorSearch.kind.in_(("person", "organization")),
    ).order_by(ContributorSearch.entity_id).limit(limit))).all())
    if not summaries:
        return None, 0
    ids = [row.entity_id for row in summaries]
    credits = (await db.execute(select(
        CatalogueCredit.contributor_id, CatalogueCredit.role, CatalogueCredit.role_label,
        CatalogueCredit.character_label, CatalogueEntity.kind,
    ).join(CatalogueEntity, CatalogueEntity.id == CatalogueCredit.work_id).where(
        CatalogueCredit.contributor_id.in_(ids),
        CatalogueEntity.kind.in_(("movie", "series")),
        CatalogueEntity.attributes["adult"].astext.is_distinct_from("true"),
        CatalogueCredit.attributes["source_active"].astext.is_distinct_from("false"),
    ))).all()
    by_entity = {}
    for row in credits:
        by_entity.setdefault(row.contributor_id, []).append(row)
    writes = []
    for summary in summaries:
        screen, games = _screen_states(summary.kind, by_entity.get(summary.entity_id, ())), _game_states(summary.kind, summary)
        roles = {role: {"movie": domains["movie"], "series": domains["series"], "game": games[role]["game"]}
                 for role, domains in screen.items()}
        studio = summary.kind == "organization"
        writes.append(dict(provider="anylist", kind=STUDIO_TAB_SNAPSHOT if studio else TAB_SNAPSHOT,
            external_id=f"catalogue:{summary.entity_id}" if studio else str(summary.entity_id),
            entity_id=summary.entity_id,
            payload={f"{role}.{domain}": value for role, domains in roles.items() for domain, value in domains.items()},
            coverage={"availability_backfill": 1, "screen": True, "games": True}, fetched_at=evidence.now()))
    statement = insert(MetadataSnapshot).values(writes)
    await db.execute(statement.on_conflict_do_update(constraint="uq_catalogue_snapshot", set_={
        "payload": MetadataSnapshot.payload.op("||")(statement.excluded.payload),
        "coverage": MetadataSnapshot.coverage.op("||")(statement.excluded.coverage),
        "fetched_at": statement.excluded.fetched_at,
    }))
    return ids[-1], len(writes)
