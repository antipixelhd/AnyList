"""Admit verified game roots and playable children under the local catalogue lock."""
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from core import catalogue
from core.catalogue_normalize import normalize_igdb
from core.game_content import erotic_game
from core.game_types import igdb_game_class, mobile_only
from models.catalogue import CatalogueRelationship as R, MetadataSnapshot as S


async def admit(db, native, body, works, apply):
    fields = body["fields"]
    parent = fields.get("parent_game")
    target = works.get(("igdb.game", str(parent)))
    kind = igdb_game_class(fields)
    if parent:
        if not target:
            return "missing_parent"
        attrs = target.attributes
        if (target.kind != "game" or str(attrs.get("igdb_id")) != str(parent)
                or attrs.get("game_class") != "game" or attrs.get("source_active") is False
                or any(attrs.get(k) for k in ("igdb_deleted", "is_erotic", "adult", "version_parent"))
                or erotic_game(attrs) or mobile_only(attrs)
                or {"relationships", "relationships." + kind} & set(target.protected_fields)):
            return "conflicting_parent"
    if await db.scalar(select(S.id).where(S.provider == "igdb", S.external_id == native,
                                          S.kind.in_(("game", "igdb_local_admission", "igdb_local_impact",
                                                      "mirror_igdb_root"))).limit(1)):
        return "prior_receipt"
    raw = {**fields, "id": int(native), "platforms": [{"id": i} for i in fields["platforms"]]}
    if parent:
        raw["parent_game"] = {"id": parent}
    if image := body["image"]:
        raw["cover"] = {"url": f"https://images.igdb.com/igdb/image/upload/t_cover_big/{image}.jpg"}
    work = normalize_igdb(raw)["work"]
    if [(x["namespace"], str(x["external_id"])) for x in work["identities"]] != [("igdb.game", native)]:
        return "unexpected_identity"
    if not apply:
        return "changed"
    try:
        async with db.begin_nested():
            entity = await catalogue.upsert_entity(db, work, "igdb")
            if entity.attributes.get("igdb_id") != native or entity.attributes.get("game_class") != kind:
                raise catalogue.IdentityConflict("Inconsistent normalized game")
            if parent:
                db.add(R(source_id=entity.id, target_id=target.id, relation=kind,
                         provider="igdb", attributes={"source_active": True}))
            db.add(S(provider="igdb", kind="igdb_local_admission", external_id=native, entity_id=entity.id,
                     payload={"revision": body["revision"], "parent": parent,
                              "observed": body["observed"]}, coverage={}))
            await db.flush()
    except (catalogue.IdentityConflict, IntegrityError) as exc:
        if isinstance(exc, IntegrityError) and exc.orig.sqlstate != "23505":
            raise
        return "conflicting_binding"
    works["igdb.game", native] = entity
    return "changed"
