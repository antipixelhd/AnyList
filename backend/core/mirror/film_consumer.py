"""Apply verified movie evidence locally, preserving existing identities and viewer state."""
from datetime import datetime, timezone

from sqlalchemy import select, tuple_
from sqlalchemy.exc import IntegrityError

from core import catalogue
from core.catalogue_additive import fill_document
from core.catalogue_normalize import normalize_tmdb
from core.mirror.films import read_film
from models.catalogue import CatalogueEntity as E, CatalogueIdentity as I, MetadataSnapshot as S


async def receipts(db, records):
    keys = [native for _, native in records]
    rows = await db.execute(select(S.external_id, S.entity_id, S.fetched_at, S.lease_token,
                                   S.coverage["mirror_projection_digest"].astext.label("digest"))
                            .where(S.provider == "tmdb", S.kind.in_(("movie", "mirror_movie_import")), S.external_id.in_(keys))
                            .order_by(S.kind))
    return {r.external_id: r for r in rows}


def film_keys(doc, kinds):
    """Validate the same graph for a live import and an offline key inventory."""
    if not doc["coverage"].get("credits_complete"):
        return "incomplete_credits"
    credits = {}
    for credit in doc["credits"]:
        person = credit["contributor"]
        if len(person["identities"]) != 1:
            return "multiple_identities"
        ref, = person["identities"]
        ns = ref["namespace"]
        native = catalogue.validate_identity(ns, ref["external_id"], person["kind"])
        if ns not in {"tmdb.person", "tmdb.company"} or not person["name"] or len(person["name"]) > 500:
            return "invalid_contributor"
        kinds[ns, native] = person["kind"]
        if (len(str(credit["source_key"])) > 200 or len(credit.get("character_label") or "") > 500
                or len(credit.get("role_label") or "") > 200):
            return "invalid_credit"
        key = str(credit["source_key"])
        signature = (ns, native, credit["role"], credit.get("character_label"))
        if credits.setdefault(key, signature) != signature:
            return "conflicting_credit"
    return None


async def preflight(db, doc):
    # No lookup by title. Any existing cross-reference must be reviewed before
    # adding a missing movie. Contributor keys have one native per record.
    for ref in doc["work"]["identities"]:
        key = catalogue.validate_identity(ref["namespace"], ref["external_id"], "movie")
        if await catalogue.resolve_identity(db, ref["namespace"], key):
            return "occupied_identity"
    kinds = {}
    if reason := film_keys(doc, kinds):
        return reason
    keys = list(kinds)
    for start in range(0, len(keys), 192):
        rows = await db.execute(select(I.namespace, I.external_id, E.kind, E.canonical_person_id,
                                       E.canonical_company_id).join(E, I.entity_id == E.id).where(
            tuple_(I.namespace, I.external_id).in_(keys[start:start + 192])))
        for ns, native, kind, person_alias, company_alias in rows:
            if kind != kinds[ns, native] or person_alias or company_alias:
                return "contributor_review"
    return None


async def film(db, feed, native, body, work, receipt, apply):
    observed = datetime.fromtimestamp(body["observed"], timezone.utc).replace(tzinfo=None)
    if receipt:
        if not work or receipt.entity_id != work.id:
            return "prior_receipt"
        if receipt.lease_token:
            return "leased"
        if receipt.digest == body["source"]:
            return "unchanged"
        if receipt.fetched_at and receipt.fetched_at >= observed:
            return "newer_local"
        # A later in-place update must respect the live collector's prior
        # digest and full credit scope, which a reduced projection cannot prove.
        return "needs_refresh"
    if work:
        return "unverified_existing"
    raw = read_film(feed, native, body)
    try:
        doc = normalize_tmdb(raw, "movie")
        if not doc["coverage"].get("credits_complete"):
            return "incomplete_credits"
        reason = await preflight(db, doc)
        if reason or not apply:
            return reason or "changed"
        async with db.begin_nested():
            result = await fill_document(db, doc, "tmdb")
            # Keep the projected evidence separate from full provider snapshots.
            # The normal refresh worker may later supply additional components.
            db.add(S(provider="tmdb", kind="mirror_movie_import", external_id=native,
                     entity_id=result.id, fetched_at=observed,
                     expires_at=datetime.fromtimestamp(body["expires"], timezone.utc).replace(tzinfo=None),
                     coverage={"mirror_projection_digest": body["source"]},
                     payload={"projection_digest": body["digest"]}))
            await db.flush()
    except catalogue.IdentityConflict:
        return "identity_review"
    except IntegrityError as exc:
        if exc.orig.sqlstate != "23505":
            raise
        return "conflicting_binding"
    return "changed"
