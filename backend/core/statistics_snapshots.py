"""Database leases, consistent reads and atomic publication of daily statistics."""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone

from pydantic import ValidationError
from sqlalchemy import BigInteger, cast, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from core.statistics_facts import build_overviews, load_facts
from core.tracking_access import authorize_profile_context, profile_context_query
from db import AsyncSessionLocal
from models.users import User
from models.statistics import StatsMetadataRevision, UserStatsSnapshot, UserStatsState
from schemas_statistics import Overview

CONTRACT_VERSION = 14
LEASE_TIME = timedelta(minutes=10)
REFRESH_TIME = timedelta(hours=24)
log = logging.getLogger(__name__)


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def metadata_revision(db):
    # Revisions are transactionally sharded, rather than a lock shared by every
    # metadata writer. SUM retains the same monotone, committed snapshot cutoff.
    return await db.scalar(select(cast(func.coalesce(func.sum(StatsMetadataRevision.revision), 0), BigInteger)))


async def ensure_state(db, user_id):
    await db.execute(insert(UserStatsState).values(user_id=user_id).on_conflict_do_nothing())


async def prepare_startup(factory=AsyncSessionLocal):
    """Queue deployment upgrades without resetting healthy accounts' daily clocks."""
    now = utcnow()
    outdated = select(UserStatsSnapshot.id).where(UserStatsSnapshot.contract_version != CONTRACT_VERSION)
    async with factory() as db, db.begin():
        await db.execute(update(UserStatsState).where(
            UserStatsState.active_snapshot_id.in_(outdated),
            UserStatsState.next_due_at > now,
        ).values(dirty=True, next_due_at=now))


async def claim_next(factory=AsyncSessionLocal, now=None, *, user_ids=None):
    now = now or utcnow()
    async with factory() as db, db.begin():
        state = await db.scalar(select(UserStatsState).where(
            UserStatsState.next_due_at <= now,
            True if user_ids is None else UserStatsState.user_id.in_(user_ids),
            or_(UserStatsState.lease_token.is_(None), UserStatsState.lease_until <= now),
        ).order_by(UserStatsState.next_due_at, UserStatsState.user_id).with_for_update(skip_locked=True).limit(1))
        if state is None:
            return None
        revision = await metadata_revision(db)
        snapshot = await db.get(UserStatsSnapshot, state.active_snapshot_id) if state.active_snapshot_id else None
        if snapshot and not state.dirty and snapshot.contract_version == CONTRACT_VERSION and snapshot.metadata_revision == revision:
            state.next_due_at = now + REFRESH_TIME
            return {"skipped": True}
        token = str(uuid.uuid4())
        state.lease_token, state.lease_until = token, now + LEASE_TIME
        state.last_attempt_at = now
        return {"user_id": state.user_id, "token": token, "skipped": False}


async def compute(claim, factory=AsyncSessionLocal):
    # Isolation is set before the first read. No locks on history rows or provider I/O.
    async with factory() as db:
        await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        state = await db.get(UserStatsState, claim["user_id"])
        if state is None or state.lease_token != claim["token"]:
            return None
        revision = await metadata_revision(db)
        source_revision = state.source_revision
        facts, coverage = await load_facts(db, state.user_id)
        payload = await asyncio.to_thread(build_overviews, facts, coverage)
        return {"payload": payload, "source_revision": source_revision, "metadata_revision": revision}


async def publish(claim, result, factory=AsyncSessionLocal, now=None):
    now = now or utcnow()
    async with factory() as db, db.begin():
        state = await db.scalar(select(UserStatsState).where(UserStatsState.user_id == claim["user_id"]).with_for_update())
        if state is None or state.lease_token != claim["token"] or state.lease_until <= now:
            return False
        # Record shared metadata's cutoff. Later ordinary enrichment remains due
        # through this revision; visibility purges serialize on the state row.
        revision = await metadata_revision(db)
        if state.source_revision != result["source_revision"] or revision != result["metadata_revision"]:
            state.lease_token = state.lease_until = None
            state.dirty = True
            state.next_due_at = now + timedelta(minutes=1)
            return False
        snapshot = UserStatsSnapshot(user_id=state.user_id, source_revision=result["source_revision"],
                                     metadata_revision=result["metadata_revision"], contract_version=CONTRACT_VERSION,
                                     computed_at=now, payload=result["payload"])
        db.add(snapshot)
        await db.flush()
        state.active_snapshot_id = snapshot.id
        state.dirty = False
        state.lease_token = state.lease_until = None
        state.attempts, state.error_code = 0, None
        # User-specific staggering, rather than one midnight refresh spike.
        state.next_due_at = now + REFRESH_TIME + timedelta(seconds=state.user_id % 300)
        await db.flush()
        await db.execute(delete(UserStatsSnapshot).where(UserStatsSnapshot.user_id == state.user_id, UserStatsSnapshot.id != snapshot.id))
        return True


async def record_failure(claim, factory=AsyncSessionLocal, now=None):
    now = now or utcnow()
    async with factory() as db, db.begin():
        state = await db.scalar(select(UserStatsState).where(UserStatsState.user_id == claim["user_id"]).with_for_update())
        if state is None or state.lease_token != claim["token"]:
            return
        state.attempts += 1
        state.error_code = "calculation_failed"
        state.lease_token = state.lease_until = None
        state.next_due_at = now + timedelta(minutes=min(60, 2 ** min(state.attempts, 6)))


async def run_due(factory=AsyncSessionLocal, limit=4, *, user_ids=None):
    completed = 0
    for _ in range(limit):
        claim = await claim_next(factory) if user_ids is None else await claim_next(factory, user_ids=user_ids)
        if claim is None:
            break
        if claim["skipped"]:
            continue
        try:
            result = await compute(claim, factory)
            if result is not None and await publish(claim, result, factory):
                completed += 1
        except asyncio.CancelledError:
            # Expiring database lease allows recovery after crash/restart.
            raise
        except Exception:
            # Do not log query parameters, private history or provider credentials.
            log.warning("Statistics calculation failed; last successful generation retained")
            await record_failure(claim, factory)
    return completed


async def scheduler():
    from core.headroom import headroom_gate

    prepared = False
    while True:
        try:
            if not prepared:
                await prepare_startup()
                prepared = True
            if not headroom_gate.allows("fast_lane"):
                await asyncio.sleep(15.0)
                continue
            completed = await run_due(limit=1)
            if completed == 1:
                # Drain deployment backlogs gently while yielding between accounts
                # so CPU-bound stats work does not contend on the GIL with foreground traffic.
                await asyncio.sleep(3.0)
                continue
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Statistics scheduler could not claim work; retrying")
        await asyncio.sleep(30)


_SCREEN_TAB_KEYS = ("genres", "actors", "studios", "staff")


def _filter_overview_section(overview: dict | None, section: str | None) -> dict | None:
    """Return a shallow projection containing only the requested stats tab.

    Preserves the cached full snapshot in RAM while shrinking initial Overview
    wire payloads by 20-100x (omitting up to ~3,500 nested title objects across
    genres/actors/studios/staff until those tabs are hovered or opened).
    """
    if overview is None or not section:
        return overview
    if section == "overview":
        return {**overview, "genres": [], "actors": [], "studios": [], "staff": []}
    if section in _SCREEN_TAB_KEYS:
        projected = dict(overview)
        for key in _SCREEN_TAB_KEYS:
            if key != section:
                projected[key] = []
        return projected
    return overview


async def read_overview(db, username, viewer, media_type, *, section: str | None = None):
    from core import read_model_ram

    state, snapshot = UserStatsState, UserStatsSnapshot
    use_ram = read_model_ram.stats_enabled()
    query = profile_context_query(username, viewer, include_preferences=False).add_columns(
        state.user_id.label('stats_owner'), state.next_due_at, state.error_code,
        state.lease_token, state.lease_until, snapshot.id.label('generation'),
        snapshot.contract_version, snapshot.computed_at,
    )
    if not use_ram:
        query = query.add_columns(snapshot.payload[media_type].label('overview'))
    query = query.outerjoin(state, state.user_id == User.id).outerjoin(snapshot, (
        snapshot.id == state.active_snapshot_id) & (snapshot.user_id == state.user_id))
    row = (await db.execute(query)).one_or_none()
    header = authorize_profile_context(row, viewer)
    now = utcnow()
    due = row.next_due_at
    if row.stats_owner is None:
        await ensure_state(db, row.id)
        await db.commit()
        due = now
    outdated = row.generation is not None and row.contract_version != CONTRACT_VERSION
    if use_ram:
        if row.generation is None:
            overview = None
        else:
            hit, overview = read_model_ram.get_stats_overview(db, row.id, row.generation, media_type)
            if not hit:
                overview = await db.scalar(
                    select(snapshot.payload[media_type]).where(
                        snapshot.id == row.generation, snapshot.user_id == row.id
                    )
                )
                read_model_ram.put_stats_overview(db, row.id, row.generation, media_type, overview)
    else:
        overview = row.overview
    if outdated:
        # Calculation revisions can retain a readable shape. Keep the durable
        # pointer until atomic publication; never discard the last good result
        # merely because a deployment changed the calculation version.
        try:
            overview = Overview.model_validate(overview).model_dump()
        except ValidationError:
            overview = None
        if not row.lease_token and not row.error_code and due > now:
            result = await db.execute(update(state).where(
                state.user_id == row.id, state.active_snapshot_id == row.generation,
                state.lease_token.is_(None), state.error_code.is_(None), state.next_due_at > now,
            ).values(dirty=True, next_due_at=now))
            await db.commit()
            if result.rowcount:
                due = now
    authority = {key: header.pop(key) for key in ("owner", "following", "follows_you", "combine_lists")}
    return {**authority, "profile": header,
            "status": "ready" if overview is not None else "error" if row.error_code else "pending",
            "generation": row.generation,
            "computed_at": row.computed_at.replace(tzinfo=timezone.utc) if row.computed_at else None,
            "next_update_at": due.replace(tzinfo=timezone.utc),
            "refreshing": outdated or bool(row.lease_token and row.lease_until and row.lease_until > now),
            "overview": _filter_overview_section(overview, section)}
