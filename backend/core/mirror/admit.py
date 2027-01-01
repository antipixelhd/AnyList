"""Admit verified game roots and playable children under the local catalogue lock."""
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from core import catalogue
from core.catalogue_normalize import normalize_igdb
from core.game_content import erotic_game
from core.game_types import igdb_game_class, mobile_only, platform_group
from models.catalogue import CatalogueIdentity as I, CatalogueRelationship as R, MetadataSnapshot as S


async def parent_matches(db, target, parent, body):
    # Older catalogue rows can have a native binding but no duplicated igdb_id.
    # Require a single provider-authored native, its self-reference and matching
    # observed slug. Never infer a parent from a title or a slug alone.
    native = target.attributes.get("igdb_id")
    if native is not None:
        return str(native) == str(parent)
    slug = body.get("parent_slug")
    if not slug or slug != target.attributes.get("igdb_slug"):
        return False
    bindings = list(await db.scalars(select(I).where(I.entity_id == target.id, I.namespace == "igdb.game")))
    if len(bindings) != 1:
        return False
    binding = bindings[0]
    ref = (binding.evidence or {}).get("cross_reference") or {}
    return (binding.source == "igdb" and binding.external_id == str(parent)
            and ref.get("namespace") == "igdb.game" and str(ref.get("external_id")) == str(parent))


def update_platforms(work, body, apply):
    """Only maintain platform facts for roots created by the provisional admission path."""
    attrs = work.attributes
    ids = body["fields"]["platforms"]
    if (body["fields"].get("parent_game") or attrs.get("admission_basis") not in ("announcement", "steam", "microsoft", "itch")
            or attrs.get("game_class") != "game" or not ids or body["observed"] < attrs.get("platform_stamp", 0)):
        return "unchanged"
    keys = {"attributes.platforms", "attributes.platform_evidence", "attributes.mobile_only", "attributes.platform_stamp"}
    if (keys.intersection(work.protected_fields) or any(work.field_sources.get(k) not in (None, "igdb") for k in keys)):
        return "protected"
    if body.get("basis") and attrs.get("platforms"):
        return "unchanged"
    raw = [{"id": n} for n in ids]
    hidden = mobile_only({"platforms": raw})
    patch = dict(platforms=[] if hidden else [{"id": str(n), "name": None, "group": platform_group(p)}
                                              for n, p in zip(ids, raw) if not mobile_only({"platforms": [p]})],
                 platform_evidence=raw, mobile_only=hidden, platform_stamp=body["observed"])
    if all(attrs.get(k) == v for k, v in patch.items()):
        return "unchanged"
    if apply:
        work.attributes = {**attrs, **patch}
        work.field_sources = {**work.field_sources, **dict.fromkeys(keys, "igdb")}
    return "changed"


async def admit(db, native, body, works, apply):
    fields = body["fields"]
    parent = fields.get("parent_game")
    target = works.get(("igdb.game", str(parent)))
    kind = igdb_game_class(fields)
    if parent:
        if not target:
            return "missing_parent"
        attrs = target.attributes
        if (target.kind != "game" or not await parent_matches(db, target, parent, body)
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
    if "basis" in body:
        work["attributes"].update(admission_basis=body["basis"], platform_stamp=body["observed"])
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
                              "observed": body["observed"], "basis": body.get("basis", "igdb")}, coverage={}))
            await db.flush()
    except (catalogue.IdentityConflict, IntegrityError) as exc:
        if isinstance(exc, IntegrityError) and exc.orig.sqlstate != "23505":
            raise
        return "conflicting_binding"
    works["igdb.game", native] = entity
    return "changed"
